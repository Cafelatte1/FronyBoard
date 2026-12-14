"""Schema and rule validation for FronyBoard project data.

Validation runs as a gate before every mutation is persisted (errors block the
write) and is also exposed as the `validate` tool. Checks: required fields,
status enums, milestone <-> period consistency,
id formats, global task-id uniqueness, meta timestamp shape (naive UTC) and
ordering (updated_at >= created_at), task content and check shape (one line, length-capped),
and the task `depends_on` list (id shape, no
self/duplicate, same-project ids exist, no cycle).
"""

from __future__ import annotations

import datetime
import re

from .store import MAX_CONTENT, ProjectState

MILESTONE_STATUS = {"planned", "active", "done"}
TASK_STATUS = {"todo", "in_progress", "done", "blocked", "cancelled"}
QUARTER_KEY = re.compile(r"^Q[1-4]$")
PERIOD_NAME = re.compile(r"^\d{4}Q[1-4]$")
PROJECT_KEY = re.compile(r"^[A-Z]{2,5}$")
PROJECT_STATUS = {"active", "paused", "archived"}
MAX_TAGS = 8
MAX_TAG_LEN = 24
TASK_ID = re.compile(r"^[A-Z]{2,5}-\d{3,}$")


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def _check_tags(tags, where: str, r: Report) -> None:
    """Tags are a free-form label list: unique, trimmed, at most MAX_TAGS of them."""
    if tags is None:
        return
    if not isinstance(tags, list):
        r.err(f"{where}: tags must be a list of strings ({tags!r})")
        return
    if len(tags) > MAX_TAGS:
        r.err(f"{where}: at most {MAX_TAGS} tags ({len(tags)} given)")
    seen = set()
    for tag in tags:
        if not isinstance(tag, str) or not tag:
            r.err(f"{where}: each tag must be a non-empty string ({tag!r})")
            continue
        if tag != tag.strip():
            r.err(f"{where}: tag must not have leading/trailing whitespace ({tag!r})")
        if len(tag) > MAX_TAG_LEN:
            r.err(f"{where}: tag is longer than {MAX_TAG_LEN} characters ({tag!r})")
        if "," in tag or any(ch.isspace() and ch != " " for ch in tag):
            r.err(f"{where}: tag must not contain a comma or a line break ({tag!r})")
        if tag in seen:
            r.err(f"{where}: duplicate tag ({tag!r})")
        seen.add(tag)


def _check_depends_on(depends_on, tid, where: str, r: Report) -> None:
    """`depends_on` points at the earlier tasks this one builds on: unique full ids, never itself."""
    if depends_on is None:
        return
    if not isinstance(depends_on, list):
        r.err(f"{where}: depends_on must be a list of task ids ({depends_on!r})")
        return
    seen = set()
    for ref in depends_on:
        if not isinstance(ref, str) or not TASK_ID.fullmatch(ref):
            r.err(f"{where}: depends_on entries must be full task ids like DLY-042 ({ref!r})")
            continue
        if ref == tid:
            r.err(f"{where}: depends_on must not reference the task itself")
        if ref in seen:
            r.err(f"{where}: duplicate depends_on entry ({ref!r})")
        seen.add(ref)


def _check_meta(record: dict, where: str, r: Report) -> None:
    meta = record.get("meta")
    if not isinstance(meta, dict):
        r.err(f"{where}: missing meta map")
        return
    for field in ("created_at", "updated_at"):
        value = meta.get(field)
        if value is None:
            r.err(f"{where}: missing meta.{field}")
            return
        if not isinstance(value, datetime.datetime):
            r.err(f"{where}: meta.{field} is not a datetime ({value!r})")
            return
        if value.tzinfo is not None:
            r.err(f"{where}: meta.{field} carries a timezone — must be naive UTC")
            return  # aware vs naive datetimes cannot be compared below
    c, u = meta.get("created_at"), meta.get("updated_at")
    if isinstance(c, datetime.datetime) and isinstance(u, datetime.datetime) and u < c:
        r.err(f"{where}: meta.updated_at < meta.created_at")


def _check_roadmap(state: ProjectState, r: Report) -> dict[str, str]:
    """Validate roadmap and return {period folder name: milestone status}."""
    roadmap = state.roadmap
    if not isinstance(roadmap, dict):
        r.err("roadmap: top-level map required")
        return {}
    key = roadmap.get("key")
    if not isinstance(key, str) or not PROJECT_KEY.fullmatch(key):
        r.err(f"roadmap: key must be 2-5 uppercase letters ({key!r})")
    elif key != state.key:
        r.err(f"roadmap: key {key!r} does not match the project row '{state.key}'")
    for field in ("name", "description", "repo"):
        if roadmap.get(field) is not None and not isinstance(roadmap[field], str):
            r.err(f"roadmap: {field} must be a string")
    if roadmap.get("status") is not None and roadmap["status"] not in PROJECT_STATUS:
        r.err(f"roadmap: status must be one of {sorted(PROJECT_STATUS)}")
    if roadmap.get("meta") is not None:  # projects created before v0.6 carry no meta
        _check_meta(roadmap, "roadmap", r)

    years = roadmap.get("years")
    if years is None:
        return {}
    if not isinstance(years, dict):
        r.err("roadmap: years must be a map")
        return {}

    expected: dict[str, str] = {}
    for year, ydata in years.items():
        where = f"roadmap years.{year}"
        if not re.fullmatch(r"\d{4}", str(year)):
            r.err(f"{where}: year key must be a 'YYYY' string")
        overview = (ydata or {}).get("overview")
        if not isinstance(overview, dict):
            r.err(f"{where}: missing overview")
        else:
            owhere = f"{where}.overview"
            if not overview.get("goal"):
                r.err(f"{owhere}: missing goal")
            for field in ("now", "target"):
                if field in overview and not isinstance(overview[field], str):
                    r.err(f"{owhere}: {field} must be a string")
            _check_checklist(overview.get("checklist"), owhere, r)
            _check_meta(overview, owhere, r)
        milestones = (ydata or {}).get("milestones")
        if milestones is None:
            continue
        if not isinstance(milestones, dict):
            r.err(f"{where}: milestones must be a map")
            continue
        for q, m in milestones.items():
            mwhere = f"{where}.milestones.{q}"
            if not QUARTER_KEY.fullmatch(str(q)):
                r.err(f"{mwhere}: quarter key must be Q1-Q4")
                continue
            if not isinstance(m, dict) or not m.get("goal"):
                r.err(f"{mwhere}: missing goal")
                continue
            if m.get("status") not in MILESTONE_STATUS:
                r.err(f"{mwhere}: status must be one of {sorted(MILESTONE_STATUS)}")
            _check_meta(m, mwhere, r)
            expected[f"{year}{q}"] = m.get("status")
    return expected


def _check_period(state: ProjectState, name: str, status: str | None, task_id_re: re.Pattern,
                  all_task_ids: set, r: Report) -> None:
    period = state.periods[name]
    data = period.data if isinstance(period.data, dict) else {}
    if status == "done" and not period.has_result:
        r.err(f"{name}: milestone is done but `result` is missing — the retrospective closes a period")
    if data.get("result") is not None and not isinstance(data["result"], str):
        r.err(f"{name}: result must be a markdown string")

    for t in data.get("tasks") or []:
        tid = t.get("id")
        where = f"{name} tasks[{tid}]"
        if not task_id_re.fullmatch(str(tid or "")):
            r.err(f"{where}: id must match '{task_id_re.pattern}'")
        if tid in all_task_ids:
            r.err(f"{where}: duplicate id — task numbers are a project-global sequence (never reused)")
        all_task_ids.add(tid)
        if not t.get("title"):
            r.err(f"{where}: missing title")
        if t.get("status") not in TASK_STATUS:
            r.err(f"{where}: status must be one of {sorted(TASK_STATUS)}")
        if t.get("status") == "cancelled":
            if not t.get("cancel_reason"):
                r.err(f"{where}: a cancelled task must record a cancel_reason")
        elif t.get("cancel_reason") is not None:
            r.err(f"{where}: cancel_reason is only valid on a cancelled task")
        if t.get("status") != "done" and t.get("check") is not None:
            r.err(f"{where}: check is only valid on a done task")
        meta = t.get("meta") if isinstance(t.get("meta"), dict) else {}
        for field in ("started_at", "completed_at"):
            value = meta.get(field)
            if value is not None and (not isinstance(value, datetime.datetime)
                                      or value.tzinfo is not None):
                r.err(f"{where}: meta.{field} must be a naive UTC datetime")
        if t.get("status") == "done":
            if not isinstance(meta.get("completed_at"), datetime.datetime):
                r.err(f"{where}: a done task must have meta.completed_at")
        elif meta.get("completed_at") is not None:
            r.err(f"{where}: meta.completed_at is only valid on a done task")
        _check_tags(t.get("tags"), where, r)
        _check_depends_on(t.get("depends_on"), tid, where, r)
        for field in ("content", "check"):
            value = t.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                r.err(f"{where}: {field} must be a string")
                continue
            if "\n" in value or "\r" in value:
                r.err(f"{where}: {field} must be a single line")
            if len(value) > MAX_CONTENT:
                r.err(f"{where}: {field} is {len(value)} characters, over the {MAX_CONTENT} limit"
                      f" — shorten it by {len(value) - MAX_CONTENT} and call again")
        _check_meta(t, where, r)


def _check_depends_on_graph(state: ProjectState, names: set, task_id_re: re.Pattern,
                            all_task_ids: set, r: Report) -> None:
    """The `depends_on` edges that stay inside this project: each reference must exist and the
    graph must stay acyclic. Ids of other projects are only shape-checked here — the
    service resolves them at write time."""
    edges: dict[str, list[str]] = {}
    wheres: dict[str, str] = {}
    for name in sorted(names):
        data = state.periods[name].data
        for t in (data.get("tasks") or []) if isinstance(data, dict) else []:
            tid, depends_on = t.get("id"), t.get("depends_on")
            if not isinstance(tid, str) or not isinstance(depends_on, list):
                continue
            where = wheres[tid] = f"{name} tasks[{tid}]"
            edges[tid] = [ref for ref in depends_on
                          if isinstance(ref, str) and task_id_re.fullmatch(ref)
                          and ref != tid]   # a self-reference is already reported
            for ref in edges[tid]:
                if ref not in all_task_ids:
                    r.err(f"{where}: depends_on references unknown task {ref}")

    mark: dict[str, int] = {}   # 1 = on the current path, 2 = finished

    def walk(tid: str, path: list[str]) -> None:
        mark[tid] = 1
        path.append(tid)
        for ref in edges.get(tid, ()):
            if mark.get(ref) == 1:
                cycle = path[path.index(ref):] + [ref]
                r.err(f"{wheres[tid]}: depends_on forms a cycle ({' -> '.join(cycle)})")
            elif ref in edges and ref not in mark:
                walk(ref, path)
        path.pop()
        mark[tid] = 2

    for tid in edges:
        if tid not in mark:
            walk(tid, [])


def validate_state(state: ProjectState) -> Report:
    r = Report()
    expected = _check_roadmap(state, r)

    key = state.roadmap.get("key") if isinstance(state.roadmap, dict) else None
    prefix = key if isinstance(key, str) and PROJECT_KEY.fullmatch(key) else state.key
    task_id_re = re.compile(rf"^{re.escape(prefix)}-\d{{3,}}$")

    actual = {name for name in state.periods if PERIOD_NAME.fullmatch(name)}
    for stray in sorted(set(state.periods) - actual):
        r.warn(f"period '{stray}' is not named YYYYQ# — ignored")
    for missing in sorted(set(expected) - actual):
        # A planned period may not be opened yet — only active/done require a record.
        if expected[missing] == "planned":
            r.warn(f"planned period not opened yet: {missing}")
        else:
            r.err(f"milestone {missing} is {expected[missing]} but its period record is missing")

    # a period needs no milestone (AIR-095), so every period's tasks are checked
    all_task_ids: set = set()
    for name in sorted(actual):
        _check_period(state, name, expected.get(name), task_id_re, all_task_ids, r)
    _check_depends_on_graph(state, actual, task_id_re, all_task_ids, r)
    return r


def _check_checklist(items, where: str, r) -> None:
    """overview.checklist: an ordered list of {text: non-empty str, done: bool}.
    Absent is fine — the dashboard hides the block; legacy now/next/later years have none."""
    if items is None:
        return
    if not isinstance(items, list):
        r.err(f"{where}: checklist must be a list")
        return
    for i, item in enumerate(items):
        iw = f"{where}.checklist[{i}]"
        if not isinstance(item, dict):
            r.err(f"{iw}: must be a map with text and done")
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            r.err(f"{iw}: text must be a non-empty string")
        if not isinstance(item.get("done"), bool):
            r.err(f"{iw}: done must be true or false")
