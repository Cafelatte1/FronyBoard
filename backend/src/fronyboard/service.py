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

from . import log, store, validation
from .store import PeriodState, ProjectState


class FronyBoardError(ValueError):
    pass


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
    roadmap["years"] = {}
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


def _activity_summary(state: ProjectState) -> dict:
    """Open periods, task counts by status and the newest task update — the one-line
    "where is this project" that list_projects attaches to every entry."""
    counts: dict[str, int] = {}
    last = None
    for p in state.periods.values():
        for t in p.data.get("tasks") or []:
            st = t.get("status", "?")
            counts[st] = counts.get(st, 0) + 1
            u = (t.get("meta") or {}).get("updated_at")
            if isinstance(u, datetime.datetime) and (last is None or u > last):
                last = u
    return {"open_periods": [n for n, p in sorted(state.periods.items()) if not p.has_result],
            "task_counts": counts, "last_activity": last}


def _project_entry(state: ProjectState, include_details: bool = True) -> dict:
    entry = _project_summary(state.key, state.roadmap)
    if not include_details:
        entry = {k: entry[k] for k in ("key", "name", "status")}
    entry["summary"] = _activity_summary(state)
    return entry


def list_projects(include_archived: bool = False, include_details: bool = True) -> dict:
    """`include_details=False` is the agents' shape (AIR-101): key, name, status and the
    summary — no description, repo, meta or data_root. The dashboard keeps the default."""
    projects = [_project_entry(store.load_state(key), include_details)
                for key in _project_keys(include_archived)]
    out: dict = {"projects": projects}
    if include_details:
        out["data_root"] = str(store.data_root())
    return _jsonable(out)


def board() -> dict:
    """Everything the dashboard shows, with each project loaded once (AIR-072): the
    list_projects entries plus, per project, get_status / the roadmap without meta /
    every task including cancelled ones. Loading through the per-project reads cost
    five loads and five JSON decodes per project."""
    projects, statuses, roadmaps, tasks = [], {}, {}, {}
    for key in _project_keys():
        state = store.load_state(key)
        projects.append(_project_entry(state))
        statuses[key] = _status(state)
        roadmaps[key] = _without_meta(state.roadmap)
        tasks[key] = _tasks(state, include_cancelled=True)
    return _jsonable({"projects": projects, "statuses": statuses, "roadmaps": roadmaps,
                      "tasks": tasks})


def _without_meta(value):
    """Drop every nested `meta` block — agents reading a plan never need the timestamps."""
    if isinstance(value, dict):
        return {k: _without_meta(v) for k, v in value.items() if k != "meta"}
    if isinstance(value, list):
        return [_without_meta(v) for v in value]
    return value


def get_roadmap(key: str, include_meta: bool = False) -> dict:
    state = store.load_state(key)
    roadmap = state.roadmap if include_meta else _without_meta(state.roadmap)
    return _jsonable({"roadmap": roadmap, "periods": sorted(state.periods)})


# ----------------------------------------------------------------- roadmap


def _clean_checklist(items) -> list:
    """Accept plain strings (not done yet) or {text, done} maps; anything else is passed
    through unchanged so validation reports it."""
    out = []
    for item in items:
        if isinstance(item, str):
            out.append({"text": item, "done": False})
        elif isinstance(item, dict):
            out.append({"text": item.get("text"), "done": bool(item.get("done", False))})
        else:
            out.append(item)
    return out


@_locked
def set_overview(key: str, year: str, goal: str, now: str | None = None,
                 target: str | None = None, checklist: list | None = None) -> dict:
    """Replace the year's overview wholesale. Legacy now/next/later keys are dropped
    here — there is no migration; rewriting the overview is the migration."""
    state = store.load_state(key)
    years = state.roadmap.setdefault("years", {})
    ydata = years.setdefault(str(year), {})
    old = ydata.get("overview") or {}
    overview: dict = {"goal": goal}
    if now:
        overview["now"] = now
    if target:
        overview["target"] = target
    if checklist is not None:
        overview["checklist"] = _clean_checklist(checklist)
    overview["meta"] = old.get("meta") or store.new_meta()
    ydata["overview"] = overview
    store.touch_meta(overview)
    warnings = _gate(state)
    store.save_roadmap(state)
    return _ok({"year": str(year), "overview": overview}, warnings)


@_locked
def set_check(key: str, year: str, index: int, done: bool) -> dict:
    state = store.load_state(key)
    overview = ((state.roadmap.get("years") or {}).get(str(year)) or {}).get("overview")
    items = (overview or {}).get("checklist")
    if not items:
        raise FronyBoardError(f"year {year} has no checklist — set_overview writes one")
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(items):
        raise FronyBoardError(f"index must be 0..{len(items) - 1}, got {index!r}")
    items[index]["done"] = bool(done)
    store.touch_meta(overview)
    warnings = _gate(state)
    store.save_roadmap(state)
    return _ok({"year": str(year), "index": index, "overview": overview}, warnings)


@_locked
def upsert_milestone(key: str, year: str, quarter: str,
                     goal: str | None = None, status: str | None = None) -> dict:
    state = store.load_state(key)
    ydata = state.roadmap.get("years", {}).get(str(year))
    if ydata is None:
        raise FronyBoardError(f"year {year} has no overview yet — call set_overview first")
    milestones = ydata.setdefault("milestones", {})
    m = milestones.get(quarter)
    if m is None:
        # a quarter already opened without a plan keeps its state when one is added
        m = milestones[quarter] = {"goal": None, "status": _period_status(state, f"{year}{quarter}"),
                                   "meta": store.new_meta()}
    if goal is not None:
        m["goal"] = goal
    if status is not None:
        m["status"] = status
    store.touch_meta(m)
    warnings = _gate(state)
    store.save_roadmap(state)
    return _ok({"milestone": f"{year}{quarter}", "goal": m["goal"], "status": m["status"]}, warnings)


# ----------------------------------------------------------------- periods


def current_period() -> str:
    """The quarter it is now (YYYYQn) in FRONYBOARD_TZ, else the process-local zone — the
    one period create_task opens by itself."""
    name = os.environ.get("FRONYBOARD_TZ")
    try:
        tz = zoneinfo.ZoneInfo(name) if name else None
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        tz = None
    today = datetime.datetime.now(tz)
    return f"{today.year}Q{(today.month - 1) // 3 + 1}"


def _require_period(state: ProjectState, period: str, hint: str = "") -> None:
    """Refuse an unknown period by name — closed periods are still in here, so the
    only way to miss is a period that was never opened (or a typo in its name)."""
    if period not in state.periods:
        known = ", ".join(sorted(state.periods)) or "none — open_period starts one"
        raise FronyBoardError(
            f"project {state.key} has no period {period} (it has: {known}){hint}")


def _milestone_of(state: ProjectState, period: str) -> dict | None:
    """The period's roadmap milestone, or None — a period needs none (AIR-095)."""
    year, quarter = period[:4], period[4:]
    return state.roadmap.get("years", {}).get(year, {}).get("milestones", {}).get(quarter)


def _period_status(state: ProjectState, period: str) -> str:
    """A quarter's state read from its period alone: planned before it opens, active while
    open, done once closed — what a period without a milestone reports."""
    p = state.periods.get(period)
    if p is None:
        return "planned"
    return "done" if p.has_result else "active"


def _open(state: ProjectState, period: str) -> dict | None:
    """Add the period's record and flip its milestone, if it has a planned one, to active."""
    state.periods[period] = PeriodState(data={"tasks": []})
    milestone = _milestone_of(state, period)
    if milestone is not None and milestone.get("status") == "planned":
        milestone["status"] = "active"
        store.touch_meta(milestone)
    return milestone


@_locked
def open_period(key: str, period: str) -> dict:
    state = store.load_state(key)
    if not validation.PERIOD_NAME.fullmatch(period):
        raise FronyBoardError(f"period must look like 2026Q3, got {period!r}")
    if period in state.periods:
        raise FronyBoardError(f"period {period} is already open")
    milestone = _open(state, period)
    warnings = _gate(state)
    store.save_roadmap(state)
    store.save_period(state, period)
    return _ok({"opened": period, "milestone_status": milestone["status"] if milestone else None},
               warnings)


@_locked
def close_period(key: str, period: str, result_markdown: str) -> dict:
    state = store.load_state(key)
    _require_period(state, period)
    open_tasks = [t["id"] for t in state.periods[period].data.get("tasks") or []
                  if t.get("status") not in ("done", "blocked", "cancelled")]
    if open_tasks:
        raise FronyBoardError(
            f"period {period} still has open tasks: {', '.join(open_tasks)} — "
            "finish them or recreate them in the next period (new id), then close")
    rewritten = state.periods[period].has_result
    milestone = _milestone_of(state, period)
    if milestone is not None:
        milestone["status"] = "done"
        store.touch_meta(milestone)
    state.periods[period].data["result"] = result_markdown
    warnings = _gate(state)
    store.save_roadmap(state)
    store.save_period(state, period)
    return _ok({"closed": period, "rewritten": rewritten}, warnings)


def get_retrospective(key: str, period: str) -> dict:
    state = store.load_state(key)
    _require_period(state, period)
    p = state.periods[period]
    if not p.has_result:
        raise FronyBoardError(f"period {period} is not closed yet — no retrospective")
    return {"period": period, "result": p.data["result"]}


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
    state = store.load_state(key)
    current = current_period()
    if period is None:
        period = current
    opened = period not in state.periods and period == current
    if opened:
        _open(state, period)
    else:
        _require_period(state, period, f" — create_task opens only the current quarter ({current}) "
                                       "by itself; open_period opens any other")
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
    if opened:
        store.save_roadmap(state)
    store.save_period(state, period)
    return _ok({"task_id": task["id"], "period": period, "status": status,
                **({"opened": period} if opened else {})}, warnings)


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
    """Without `limit`, every matching row in period order with its meta (the dashboard).
    With one, the agents' shape (AIR-101): newest update first, capped at `limit`, meta
    dropped except a done row's `completed_at`, and `truncated` beside the total."""
    if limit is not None and limit < 1:
        raise FronyBoardError("limit must be at least 1")
    state = store.load_state(key)
    if period is not None:
        _require_period(state, period)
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
_READ_TOOLS = frozenset({"list_projects", "get_roadmap", "get_retrospective", "list_tasks",
                         "get_status", "validate", "get_task", "search_tasks",
                         "recent_activity", "help"})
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
                 include_cancelled: bool = False, limit: int = 20) -> dict:
    """Dashboard search rules (frontend/src/search.ts): case-insensitive substring over
    project key, task id, title and content; a key hit includes every task of that project.
    Ordered by project, then status (in_progress first), then id."""
    q = (query or "").strip().lower()
    if not q:
        raise FronyBoardError("query must not be empty")
    if limit < 1:
        raise FronyBoardError("limit must be at least 1")
    hits = []
    for pkey in ([key] if key else _project_keys()):
        state = store.load_state(pkey)
        key_hit = q in pkey.lower()
        for pname, p in sorted(state.periods.items()):
            for t in p.data.get("tasks") or []:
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
    """`recent` caps `recent_done` (default RECENT_DONE, what the dashboard shows)."""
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


RECENT_DONE = 10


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
    status_of = _status_lookup(state)
    years = state.roadmap.get("years") or {}
    overview = _without_meta((years[max(years)] or {}).get("overview")) if years else None
    periods = {}
    for pname in sorted(state.periods):
        p = state.periods[pname]
        milestone = state.roadmap.get("years", {}).get(pname[:4], {}) \
            .get("milestones", {}).get(pname[4:], {})
        counts: dict[str, int] = {}
        for t in p.data.get("tasks") or []:
            status = t.get("status", "?")
            counts[status] = counts.get(status, 0) + 1
        open_tasks = sorted((t for t in p.data.get("tasks") or []
                             if t.get("status") in _OPEN_STATUS),
                            key=lambda t: (_STATUS_ORDER.index(t["status"]), t.get("id") or ""))
        periods[pname] = {
            "goal": milestone.get("goal"),
            "milestone_status": milestone.get("status") or _period_status(state, pname),
            "task_counts": counts,
            "closed": p.has_result,
            "open_tasks": [_open_task(t, status_of) for t in open_tasks],
        }
    return {"project": state.key, "name": state.roadmap.get("name"),
            "overview": overview, "periods": periods,
            "recent_done": _recent_done(state, recent)}


def validate(key: str) -> dict:
    report = validation.validate_state(store.load_state(key))
    return {"ok": not report.errors, "errors": report.errors, "warnings": report.warnings}
