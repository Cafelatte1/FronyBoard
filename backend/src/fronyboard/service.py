"""FronyBoard operations — the layer between the MCP tool surface and the store.

Every mutation follows the same contract: load project state, apply the change
in memory, validate the whole project, and only persist when there are no
errors. Timestamps are stamped by this layer (naive UTC) — callers never
provide them.
"""

from __future__ import annotations

import datetime
import functools
import gzip
import json
import os
import re
import threading
import zoneinfo

from mcp.server.mcpserver.exceptions import ToolError

from . import log, store, validation
from .store import PeriodState, ProjectState


class FronyBoardError(ToolError, ValueError):
    """A refusal the caller can act on: the MCP library passes on the text of a ToolError only."""


_locks_guard = threading.Lock()
_project_locks: dict[str, threading.Lock] = {}

# Mutations that may run against an archived project: creating it, and update_project
# (the only way to set its status back to active).
_ARCHIVE_EXEMPT = {"create_project", "update_project"}


def _refuse_archived(key: str) -> None:
    roadmap = store.load_roadmap(key)
    if roadmap is None:
        return  # let the operation raise its own "unknown project" error
    if roadmap.get("status") == "archived":
        raise FronyBoardError(f"project '{key}' is archived — update_project(status='active') to reactivate it first")


def _locked(fn):
    """Serialize mutations per project — tools may run concurrently for multiple clients.

    Also refuses every mutation on an archived project except the exempt ones."""

    @functools.wraps(fn)
    def wrapper(key: str, *args, **kwargs):
        with _locks_guard:
            lock = _project_locks.setdefault(key, threading.Lock())
        with lock:
            if fn.__name__ not in _ARCHIVE_EXEMPT:
                _refuse_archived(key)
            return fn(key, *args, **kwargs)

    return wrapper


def _jsonable(value):
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _gate(state: ProjectState) -> list[str]:
    """Validate state; raise on errors, return warnings."""
    report = validation.validate_state(state)
    if report.errors:
        raise FronyBoardError("validation failed — nothing was written:\n" + "\n".join(report.errors))
    return report.warnings


def _ok(payload: dict, warnings: list[str]) -> dict:
    result = _jsonable(payload)
    if warnings:
        result["warnings"] = warnings
    return result


# ---------------------------------------------------------------- projects


@_locked
def create_project(key: str, name: str | None = None, description: str | None = None,
                   repo: str | None = None) -> dict:
    if not validation.PROJECT_KEY.fullmatch(key or ""):
        raise FronyBoardError(f"project key must be 2-5 uppercase letters, got {key!r}")
    if store.project_exists(key):
        raise FronyBoardError(f"project '{key}' already exists")
    roadmap: dict = {"key": key}
    if name:
        roadmap["name"] = name
    if description:
        roadmap["description"] = description
    if repo:
        roadmap["repo"] = repo
    roadmap["status"] = "active"
    roadmap["meta"] = store.new_meta()
    state = ProjectState(key=key, roadmap=roadmap)
    warnings = _gate(state)
    store.save_roadmap(state)
    return _ok({"created": key}, warnings)


@_locked
def update_project(key: str, name: str | None = None, description: str | None = None,
                   repo: str | None = None, status: str | None = None) -> dict:
    state = store.load_state(key)
    fields = {"name": name, "description": description, "repo": repo, "status": status}
    changed = {k: v for k, v in fields.items() if v is not None}
    if not changed:
        raise FronyBoardError("nothing to update — pass at least one of name, description, repo, status")
    state.roadmap.update(changed)
    store.touch_meta(state.roadmap)
    warnings = _gate(state)
    store.save_roadmap(state)
    return _ok({"key": key, "project": _project_summary(key, state.roadmap)}, warnings)


def _project_summary(key: str, roadmap: dict) -> dict:
    return {"key": key, "name": roadmap.get("name"),
            "description": roadmap.get("description"), "repo": roadmap.get("repo"),
            "status": roadmap.get("status") or "active", "meta": roadmap.get("meta")}


def _project_keys(include_archived: bool = False) -> list[str]:
    return store.project_keys(include_archived)


def _task_counts(state: ProjectState) -> dict[str, int]:
    counts: dict[str, int] = {}
    for p in state.periods.values():
        for t in p.data.get("tasks") or []:
            st = t.get("status", "?")
            counts[st] = counts.get(st, 0) + 1
    return counts


def _activity_summary(state: ProjectState) -> dict:
    """Task counts by status and the newest task update — the one-line "where is this
    project" that list_projects attaches to every entry."""
    last = None
    for p in state.periods.values():
        for t in p.data.get("tasks") or []:
            u = (t.get("meta") or {}).get("updated_at")
            if isinstance(u, datetime.datetime) and (last is None or u > last):
                last = u
    return {"task_counts": _task_counts(state), "last_activity": last}


def _project_entry(state: ProjectState, include_details: bool = True) -> dict:
    entry = _project_summary(state.key, state.roadmap)
    if not include_details:
        entry = {k: entry[k] for k in ("key", "name", "status")}
    entry["summary"] = _activity_summary(state)
    return entry


def list_projects(include_archived: bool = False, include_details: bool = True) -> dict:
    """`include_details=False` is the lean shape (AIR-101): key, name, status and the
    summary — no description, repo, meta or data_root."""
    projects = [_project_entry(store.load_state(key), include_details)
                for key in _project_keys(include_archived)]
    out: dict = {"projects": projects}
    if include_details:
        out["data_root"] = str(store.data_root())
    return _jsonable(out)


# ----------------------------------------------------------------- periods


def _zone():
    """FRONYBOARD_TZ when it names a zone, else None (the process-local zone)."""
    name = os.environ.get("FRONYBOARD_TZ")
    try:
        return zoneinfo.ZoneInfo(name) if name else None
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return None


def current_period() -> str:
    """The quarter it is now (YYYYQn) in FRONYBOARD_TZ, else the process-local zone — the
    period create_task files a task under when none is given."""
    today = datetime.datetime.now(_zone())
    return f"{today.year}Q{(today.month - 1) // 3 + 1}"


def _check_period_name(period: str) -> None:
    if not isinstance(period, str) or not validation.PERIOD_NAME.fullmatch(period):
        raise FronyBoardError(f"period must look like 2026Q3 (YYYYQn), got {period!r}")


# ------------------------------------------------------------------- tasks


def resolve_key(key: str | None, task_id: str) -> str:
    """Derive the project key from a task id (DLY-042 -> DLY); an explicit key must match."""
    m = re.fullmatch(r"([A-Z]{2,5})-\d+", str(task_id or ""))
    if not m:
        raise FronyBoardError(f"task_id must be a full id like DLY-042, got {task_id!r}")
    derived = m.group(1)
    if key and key != derived:
        raise FronyBoardError(f"key {key!r} does not match the task id prefix {derived!r}")
    return derived


def _next_task_id(state: ProjectState) -> str:
    numbers = [0]
    for p in state.periods.values():
        for t in p.data.get("tasks") or []:
            m = re.fullmatch(rf"{re.escape(state.key)}-(\d+)", str(t.get("id", "")))
            if m:
                numbers.append(int(m.group(1)))
    return f"{state.key}-{max(numbers) + 1:03d}"


def _find_task(state: ProjectState, task_id: str) -> tuple[str, dict]:
    for period, p in state.periods.items():
        for t in p.data.get("tasks") or []:
            if t.get("id") == task_id:
                return period, t
    raise FronyBoardError(f"task {task_id} not found in project {state.key}")


def _clean_tags(tags: list[str] | None) -> list[str]:
    """Trim, drop blanks and de-duplicate while keeping the order given."""
    if not tags:
        return []
    if not isinstance(tags, list):
        raise FronyBoardError("tags must be a list of strings")
    cleaned: list[str] = []
    for tag in tags:
        if not isinstance(tag, str):
            raise FronyBoardError(f"tags must be a list of strings ({tag!r})")
        tag = tag.strip()
        if tag and tag not in cleaned:
            cleaned.append(tag)
    return cleaned


def _clean_depends_on(depends_on: list[str] | None) -> list[str]:
    """Trim, drop blanks and de-duplicate while keeping the order given."""
    if not depends_on:
        return []
    if not isinstance(depends_on, list):
        raise FronyBoardError("depends_on must be a list of task ids")
    cleaned: list[str] = []
    for ref in depends_on:
        if not isinstance(ref, str):
            raise FronyBoardError(f"depends_on must be a list of task ids ({ref!r})")
        ref = ref.strip()
        if ref and ref not in cleaned:
            cleaned.append(ref)
    return cleaned


def _check_foreign_depends_on(state: ProjectState, depends_on: list[str]) -> None:
    """Ids from other projects are checked here — the gate only sees this project's state."""
    for ref in depends_on:
        other = resolve_key(None, ref)
        if other == state.key:
            continue
        if not store.project_exists(other):
            raise FronyBoardError(f"depends_on: project {other} not found for {ref}")
        _find_task(store.load_state(other), ref)


def _clean_content(value: str | None) -> str | None:
    """Fold the one-line note into a single line; None when there is nothing left. The
    200-character cap stays a validation error — a long note is rejected, not silently cut."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise FronyBoardError("content must be a string")
    return " ".join(value.split()) or None


# The statuses a task may start in: create_task can open work right away (AIR-101).
_START_STATUS = ("todo", "in_progress")


@_locked
def create_task(key: str, period: str | None = None, title: str | None = None,
                content: str | None = None, tags: list[str] | None = None,
                depends_on: list[str] | None = None, status: str = "todo",
                branch: str | None = None) -> dict:
    if not title:
        raise FronyBoardError("title is required")
    if status not in _START_STATUS:
        raise FronyBoardError(
            f"create_task starts a task as todo or in_progress, got {status!r} — "
            "transition_task handles the other statuses")
    if period is None:
        period = current_period()
    else:
        _check_period_name(period)
    state = store.load_state(key)
    if period not in state.periods:
        # a period is only a label: its record appears with its first task (AIR-102)
        state.periods[period] = PeriodState(data={"tasks": []})
    task: dict = {"id": _next_task_id(state), "title": title, "status": status}
    if branch:
        # The id is issued here, so a branch named before the call writes `{id}` for it.
        task["branch"] = branch.replace("{id}", task["id"])
    tags = _clean_tags(tags)
    if tags:
        task["tags"] = tags
    depends_on = _clean_depends_on(depends_on)
    if depends_on:
        _check_foreign_depends_on(state, depends_on)
        task["depends_on"] = depends_on
    content = _clean_content(content)
    if content:
        task["content"] = content
    task["meta"] = store.new_meta()
    if status == "in_progress":
        task["meta"]["started_at"] = task["meta"]["created_at"]

    state.periods[period].data.setdefault("tasks", []).append(task)
    warnings = _gate(state)
    store.save_period(state, period)
    return _ok({"task_id": task["id"], "period": period, "status": status}, warnings)


# Optional task fields; an "empty" value ("" / []) passed to update_task removes them.
_CLEARABLE = {"content", "branch", "tags", "depends_on", "check"}


@_locked
def update_task(key: str, task_id: str, title: str | None = None,
                content: str | None = None, branch: str | None = None,
                tags: list[str] | None = None, depends_on: list[str] | None = None,
                check: str | None = None) -> dict:
    state = store.load_state(key)
    period, task = _find_task(state, task_id)
    if tags is not None:
        tags = _clean_tags(tags)
    if depends_on is not None:
        depends_on = _clean_depends_on(depends_on)
        if depends_on:
            _check_foreign_depends_on(state, depends_on)
    if content is not None:
        content = _clean_content(content) or ""   # an empty result clears the field
    if check is not None:
        if task.get("status") != "done":
            raise FronyBoardError("check belongs to a finished task — pass it to transition_task(status='done')")
        check = _clean_content(check) or ""
    fields = {"title": title, "content": content, "branch": branch, "tags": tags,
              "depends_on": depends_on, "check": check}
    changed = {k: v for k, v in fields.items() if v is not None}
    if not changed:
        raise FronyBoardError("nothing to update — pass at least one field (status changes go through transition_task)")
    for k, v in changed.items():
        if k in _CLEARABLE and v in ("", []):
            task.pop(k, None)
        else:
            task[k] = v
    store.touch_meta(task)
    warnings = _gate(state)
    store.save_period(state, period)
    return _ok({"task_id": task_id, "period": period, "updated": sorted(changed)}, warnings)


@_locked
def transition_task(key: str, task_id: str, status: str, branch: str | None = None,
                    reason: str | None = None, check: str | None = None) -> dict:
    state = store.load_state(key)
    period, task = _find_task(state, task_id)
    previous = task.get("status")
    if status == "cancelled" and not reason:
        raise FronyBoardError("cancelling a task requires a reason — pass reason=...")
    check = _clean_content(check)
    if status == "done" and not check:
        raise FronyBoardError(
            "finishing a task requires a check — pass check=... with the command or the "
            "observable result that shows the work is really done")
    task["status"] = status
    if branch is not None:
        task["branch"] = branch
    if status == "cancelled":
        task["cancel_reason"] = reason
    elif previous == "cancelled":
        task.pop("cancel_reason", None)
    if status == "done":
        task["check"] = check
    elif previous == "done":
        task.pop("check", None)        # a reopened task has nothing proven any more
    store.touch_meta(task)
    if status == "in_progress" and "started_at" not in task["meta"]:
        task["meta"]["started_at"] = store.now()
    if status == "done":
        task["meta"]["completed_at"] = store.now()
    elif previous == "done":
        task["meta"].pop("completed_at", None)
    warnings = _gate(state)
    store.save_period(state, period)
    return _ok({"task_id": task_id, "from": previous, "to": status, "period": period}, warnings)


# ----------------------------------------------------------------- queries


def _status_lookup(state: ProjectState):
    """status by task id, loading other projects lazily; None when the id cannot be found."""
    cache = {state.key: {t.get("id"): t.get("status") for p in state.periods.values()
                         for t in p.data.get("tasks") or []}}

    def status_of(ref: str):
        key = ref.split("-", 1)[0]
        if key not in cache:
            cache[key] = ({t.get("id"): t.get("status") for p in store.load_state(key).periods.values()
                           for t in p.data.get("tasks") or []}
                          if store.project_exists(key) else {})
        return cache[key].get(ref)
    return status_of


def _waiting_on(t: dict, status_of) -> list[str]:
    if t.get("status") in ("done", "cancelled"):
        return []
    return [ref for ref in t.get("depends_on") or [] if status_of(ref) not in ("done", "cancelled")]


def list_tasks(key: str, period: str | None = None, status: str | None = None,
               include_cancelled: bool = False, tags: list[str] | None = None,
               updated_since: str | None = None, limit: int | None = None) -> dict:
    """Without `limit`, every matching row in period order with its meta. With one, the
    tool's shape (AIR-101): newest update first, capped at `limit`, meta dropped except a
    done row's `completed_at`, and `truncated` beside the total. A well-formed period with
    no tasks yet simply matches nothing."""
    if limit is not None and limit < 1:
        raise FronyBoardError("limit must be at least 1")
    if period is not None:
        _check_period_name(period)
    state = store.load_state(key)
    results = _tasks(state, period, status, include_cancelled, tags, updated_since)
    if limit is None:
        return _jsonable({"tasks": results, "count": len(results)})
    results.sort(key=_last_touched, reverse=True)
    rows = [_lean_row(r) for r in results[:limit]]
    return _jsonable({"tasks": rows, "count": len(results), "truncated": len(results) > limit})


def _last_touched(row: dict) -> tuple:
    meta = row.get("meta") or {}
    ts = meta.get("updated_at") or meta.get("created_at")
    return (ts if isinstance(ts, datetime.datetime) else _EPOCH, row.get("id") or "")


def _lean_row(row: dict) -> dict:
    """A list_tasks row without meta; a done row keeps when it finished, as recent_done does."""
    meta = row.get("meta") or {}
    lean = {k: v for k, v in row.items() if k != "meta"}
    if row.get("status") == "done" and meta.get("completed_at"):
        lean["completed_at"] = meta["completed_at"]
    return lean


def _tasks(state: ProjectState, period: str | None = None, status: str | None = None,
           include_cancelled: bool = False, tags: list[str] | None = None,
           updated_since: str | None = None) -> list:
    wanted = set(_clean_tags(tags))   # a task must carry all of them
    cutoff = _naive_utc(_since(updated_since)) if updated_since else None
    status_of = _status_lookup(state)
    results = []
    for pname, p in sorted(state.periods.items()):
        if period is not None and pname != period:
            continue
        for t in p.data.get("tasks") or []:
            if (t.get("status") == "cancelled" and not include_cancelled
                    and status != "cancelled"):
                continue
            if status is not None and t.get("status") != status:
                continue
            if wanted and not wanted <= set(t.get("tags") or []):
                continue
            if cutoff is not None:
                u = (t.get("meta") or {}).get("updated_at")
                if not isinstance(u, datetime.datetime) or u < cutoff:
                    continue
            row = {"period": pname, **t}
            waiting = _waiting_on(t, status_of)
            if waiting:
                row["waiting_on"] = waiting
            results.append(row)
    return results


# ---------------------------------------------------------------- reads

_STATUS_ORDER = ("in_progress", "blocked", "todo", "done", "cancelled")
# get_roadmap and get_retrospective were retired in AIR-102; older tools.jsonl lines still
# carry them, and they were reads.
_READ_TOOLS = frozenset({"list_projects", "list_tasks", "get_status", "validate", "get_task",
                         "search_tasks", "summarize_work", "recent_activity", "help",
                         "get_roadmap", "get_retrospective"})
_DURATION = re.compile(r"^\s*(\d+)\s*([mhd])\s*$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def _since(value: str | None, default: str = "24h") -> datetime.datetime:
    """A cutoff (aware UTC) from a duration like "24h" / "7d" / "90m" or an ISO timestamp."""
    raw = value or default
    m = _DURATION.match(raw)
    if m:
        delta = datetime.timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})
        return datetime.datetime.now(datetime.timezone.utc) - delta
    try:
        ts = datetime.datetime.fromisoformat(raw.strip())
    except ValueError:
        raise FronyBoardError("since must be a duration like 24h / 7d / 90m or an ISO timestamp, "
                        f"got {raw!r}") from None
    return ts if ts.tzinfo else ts.replace(tzinfo=datetime.timezone.utc)


def _naive_utc(ts: datetime.datetime) -> datetime.datetime:
    """Records store naive UTC (store.now); compare cutoffs in the same shape."""
    return ts.astimezone(datetime.timezone.utc).replace(tzinfo=None)


def _compact(period: str, t: dict) -> dict:
    row = {"period": period, "id": t.get("id"), "title": t.get("title"),
           "status": t.get("status"), "tags": t.get("tags") or [],
           "updated_at": (t.get("meta") or {}).get("updated_at")}
    if "content" in t:
        row["content"] = t.get("content")
    return row


def get_task(task_id: str) -> dict:
    key = resolve_key(None, task_id)
    state = store.load_state(key)
    period, task = _find_task(state, task_id)
    record = {"period": period, **task}
    waiting = _waiting_on(task, _status_lookup(state))
    if waiting:
        record["waiting_on"] = waiting
    return _jsonable({"project": key, "task": record})


def search_tasks(query: str, key: str | None = None, status: str | None = None,
                 include_cancelled: bool = False, limit: int = 20, period: str | None = None,
                 tag: str | None = None) -> dict:
    """Case-insensitive substring over project key, task id, title and content; a key hit
    includes every task of that project. `period` keeps the tasks filed under that quarter,
    `tag` the ones carrying exactly that tag. Ordered by project, then status (in_progress
    first), then id."""
    q = (query or "").strip().lower()
    if not q:
        raise FronyBoardError("query must not be empty")
    if limit < 1:
        raise FronyBoardError("limit must be at least 1")
    if period is not None:
        _check_period_name(period)
    hits = []
    for pkey in ([key] if key else _project_keys()):
        state = store.load_state(pkey)
        key_hit = q in pkey.lower()
        for pname, p in sorted(state.periods.items()):
            if period is not None and pname != period:
                continue
            for t in p.data.get("tasks") or []:
                if tag is not None and tag not in (t.get("tags") or []):
                    continue
                if (t.get("status") == "cancelled" and not include_cancelled
                        and status != "cancelled"):
                    continue
                if status is not None and t.get("status") != status:
                    continue
                tid, title = str(t.get("id") or ""), str(t.get("title") or "")
                content = str(t.get("content") or "")
                if key_hit:
                    match = "key"
                elif q in tid.lower():
                    match = "id"
                elif q in title.lower():
                    match = "title"
                elif q in content.lower():
                    match = "content"
                else:
                    continue
                hits.append({"project": pkey, **_compact(pname, t), "match": match})

    def order(h):
        st = h["status"]
        rank = _STATUS_ORDER.index(st) if st in _STATUS_ORDER else len(_STATUS_ORDER)
        return (h["project"], rank, h["id"] or "")

    hits.sort(key=order)
    return _jsonable({"hits": hits[:limit], "count": len(hits), "truncated": len(hits) > limit})


def _activity_files(root) -> list:
    """tools.jsonl first, then rotated days newest-first (tools.YYYY-MM-DD_....jsonl[.gz])."""
    files = [root / "tools.jsonl"] if (root / "tools.jsonl").exists() else []
    files += sorted(root.glob("tools.*.jsonl*"), reverse=True)
    return files


def _read_jsonl(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue


def recent_activity(key: str | None = None, since: str | None = None, limit: int = 50,
                    writes_only: bool = True) -> dict:
    """Tool calls from tools.jsonl newer than `since`, newest first. Files are read
    newest-first and reading stops at the first file entirely older than the cutoff."""
    if limit < 1:
        raise FronyBoardError("limit must be at least 1")
    cutoff = _since(since)
    root = log.log_dir()
    utc = datetime.timezone.utc
    rows: list[tuple[datetime.datetime, dict]] = []
    for path in _activity_files(root):
        newest = None
        for r in _read_jsonl(path):
            try:
                ts = datetime.datetime.fromisoformat(str(r["ts"]))
            except (KeyError, ValueError):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=utc)
            if newest is None or ts > newest:
                newest = ts
            if ts < cutoff:
                continue
            if key and r.get("project") != key:
                continue
            if writes_only and r.get("tool") in _READ_TOOLS:
                continue
            rows.append((ts, _activity_row(r)))
        if newest is not None and newest < cutoff:
            break
    rows.sort(key=lambda x: x[0], reverse=True)
    return {"activity": [r for _, r in rows[:limit]], "count": len(rows),
            "truncated": len(rows) > limit, "since": cutoff.isoformat()}


_ACTIVITY_FIELDS = ("ts", "tool", "caller", "project", "task", "args")


def _activity_row(r: dict) -> dict:
    """What an agent needs from a tools.jsonl line: who did what, where, when. Request ids,
    timings and warning counts stay in the log; `ok` is shown only when the call failed."""
    row = {k: r[k] for k in _ACTIVITY_FIELDS if k in r}
    if r.get("ok") is False:
        row["ok"] = False
    return row


def get_status(key: str, recent: int | None = None) -> dict:
    """`recent` caps `recent_done` (default RECENT_DONE)."""
    return _jsonable(_status(store.load_state(key), RECENT_DONE if recent is None else recent))


_OPEN_STATUS = ("in_progress", "blocked", "todo")
_EPOCH = datetime.datetime.min


def _open_task(t: dict, status_of) -> dict:
    """One open task as get_status carries it: the resume line, nothing an agent
    would have to fetch separately."""
    row = {"id": t.get("id"), "title": t.get("title"), "status": t.get("status")}
    for field in ("tags", "branch", "content"):
        if t.get(field):
            row[field] = t[field]
    waiting = _waiting_on(t, status_of)
    if waiting:
        row["waiting_on"] = waiting
    return row


RECENT_DONE = 5


def _done_task(t: dict) -> dict:
    """One finished task as get_status carries it — what was built and what proves it."""
    row = {"id": t.get("id"), "title": t.get("title")}
    for field in ("content", "check"):
        if t.get(field):
            row[field] = t[field]
    row["completed_at"] = (t.get("meta") or {}).get("completed_at")
    return row


def _recent_done(state: ProjectState, limit: int) -> list[dict]:
    """The last finished tasks across every period, newest first. A session starting cold
    needs what is already built more than it needs the counts, and nobody makes a second
    call to find out (AIR-090)."""
    done = [t for p in state.periods.values() for t in p.data.get("tasks") or []
            if t.get("status") == "done"]
    done.sort(key=lambda t: ((t.get("meta") or {}).get("completed_at") or _EPOCH,
                             t.get("id") or ""), reverse=True)
    return [_done_task(t) for t in done[:limit]]


def _status(state: ProjectState, recent: int = RECENT_DONE) -> dict:
    """The resume: the project's own fields, task counts across every period, every open
    task and the latest finished ones. Roadmap years and period results of older versions
    stay in the store but are not read (AIR-102)."""
    status_of = _status_lookup(state)
    tasks = [t for p in state.periods.values() for t in p.data.get("tasks") or []]
    open_tasks = sorted((t for t in tasks if t.get("status") in _OPEN_STATUS),
                        key=lambda t: (_STATUS_ORDER.index(t["status"]), t.get("id") or ""))
    roadmap = state.roadmap
    return {"key": state.key, "name": roadmap.get("name"),
            "description": roadmap.get("description"), "repo": roadmap.get("repo"),
            "status": roadmap.get("status") or "active",
            "task_counts": _task_counts(state),
            "open_tasks": [_open_task(t, status_of) for t in open_tasks],
            "recent_done": _recent_done(state, recent)}


# ---------------------------------------------------------------- summaries

SUMMARY_TASKS = 100   # titles per project in summarize_work before `truncated` takes over
_UTC = datetime.timezone.utc


def _local_midnight(day: datetime.date) -> datetime.datetime:
    """The start of `day` in the server's zone, as the naive UTC the records are stamped in."""
    zone = _zone()
    start = datetime.datetime.combine(day, datetime.time())
    start = start.replace(tzinfo=zone) if zone is not None else start.astimezone()
    return _naive_utc(start)


def _local_date(ts: datetime.datetime) -> datetime.date:
    """The server-zone calendar date of a naive UTC timestamp."""
    return ts.replace(tzinfo=_UTC).astimezone(_zone()).date()


def _quarter_dates(period: str) -> tuple[datetime.date, datetime.date]:
    year, q = int(period[:4]), int(period[5])
    start = datetime.date(year, 3 * (q - 1) + 1, 1)
    end = datetime.date(year + 1, 1, 1) if q == 4 else datetime.date(year, 3 * q + 1, 1)
    return start, end


def _iso_date(value: str, name: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(str(value).strip())
    except ValueError:
        raise FronyBoardError(f"{name} must be an ISO date like 2026-07-01, got {value!r} — "
                              "fix it and call summarize_work again") from None


def _window(period: str | None, since: str | None,
            until: str | None) -> tuple[datetime.date, datetime.date]:
    """[from, to) as server-zone calendar dates: a quarter, a since/until range, or the
    current quarter."""
    if period is not None and (since is not None or until is not None):
        raise FronyBoardError("pass either period or since/until, not both — drop period to use "
                              "the date range, or drop since/until to summarise the quarter")
    if since is None and until is None:
        period = period or current_period()
        if not validation.PERIOD_NAME.fullmatch(str(period)):
            raise FronyBoardError(f"period must look like 2026Q3 (YYYYQn), got {period!r} — "
                                  "fix it and call summarize_work again")
        return _quarter_dates(period)
    if since is None:
        raise FronyBoardError("until needs since — pass since (ISO date) as well, or pass "
                              "period for a whole quarter")
    start = _iso_date(since, "since")
    end = _iso_date(until, "until") if until is not None else \
        datetime.datetime.now(_zone()).date() + datetime.timedelta(days=1)
    if end <= start:
        raise FronyBoardError(f"until ({end}) must be after since ({start}); until is exclusive")
    return start, end


def _completed(t: dict):
    """When a done task finished: meta.completed_at, else meta.updated_at (records that
    predate completed_at)."""
    meta = t.get("meta") or {}
    ts = meta.get("completed_at") or meta.get("updated_at")
    return ts if isinstance(ts, datetime.datetime) else None


def summarize_work(period: str | None = None, since: str | None = None,
                   until: str | None = None, key: str | None = None, tag: str | None = None,
                   titles: bool | None = None) -> dict:
    """Finished work in a window, per project, tag and week. A task counts when it is done
    and its completion time falls in the window; `created` counts the window's new tasks.
    Archived projects are included when they have work there. Titles come by default only
    for one project: a quarter across every project runs past 100K characters with them."""
    if titles is None:
        titles = key is not None
    start, end = _window(period, since, until)
    lo, hi = _local_midnight(start), _local_midnight(end)
    if key is not None and not store.project_exists(key):
        raise FronyBoardError(f"unknown project {key!r} — list_projects(include_archived=True) "
                              "shows the keys")
    keys = [key] if key is not None else store.project_keys(include_archived=True)
    projects, overall_tags, weeks, total = [], {}, {}, 0
    for pkey in keys:
        state = store.load_state(pkey)
        done_rows, created, by_tag = [], 0, {}
        for p in state.periods.values():
            for t in p.data.get("tasks") or []:
                if tag is not None and tag not in (t.get("tags") or []):
                    continue
                c = (t.get("meta") or {}).get("created_at")
                if isinstance(c, datetime.datetime) and lo <= c < hi:
                    created += 1
                if t.get("status") != "done":
                    continue
                ts = _completed(t)
                if ts is None or not lo <= ts < hi:
                    continue
                done_rows.append((ts, t))
                for tg in t.get("tags") or []:
                    by_tag[tg] = by_tag.get(tg, 0) + 1
                    overall_tags[tg] = overall_tags.get(tg, 0) + 1
                day = _local_date(ts)
                monday = day - datetime.timedelta(days=day.weekday())
                weeks[monday] = weeks.get(monday, 0) + 1
        if not done_rows and not created:
            continue
        total += len(done_rows)
        entry = {"key": pkey, "name": state.roadmap.get("name"), "done": len(done_rows),
                 "created": created, "by_tag": dict(sorted(by_tag.items(), key=lambda x: (-x[1], x[0])))}
        if titles:
            done_rows.sort(key=lambda r: (r[0], r[1].get("id") or ""), reverse=True)
            entry["tasks"] = [{"id": t.get("id"), "title": t.get("title"), "completed": ts}
                              for ts, t in done_rows[:SUMMARY_TASKS]]
            if len(done_rows) > SUMMARY_TASKS:
                entry["truncated"] = len(done_rows) - SUMMARY_TASKS
        projects.append(entry)
    projects.sort(key=lambda e: (-e["done"], e["key"]))
    return _jsonable({
        "window": {"from": start.isoformat(), "to": end.isoformat()},
        "total_done": total,
        "by_project": projects,
        "by_tag": dict(sorted(overall_tags.items(), key=lambda x: (-x[1], x[0]))),
        "by_week": [{"week_start": w.isoformat(), "done": n} for w, n in sorted(weeks.items())],
    })


def validate(key: str) -> dict:
    report = validation.validate_state(store.load_state(key))
    return {"ok": not report.errors, "errors": report.errors, "warnings": report.warnings}
