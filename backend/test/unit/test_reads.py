"""Agent-facing read tools (AIR-064): get_task, search_tasks, recent_activity, the
compact / updated_since / summary additions to list_tasks and list_projects, and
summarize_work (AIR-102)."""

import datetime
import gzip
import json

import pytest

from fronyboard import log, service, store
from conftest import bootstrap


def _seed(key="DLY"):
    bootstrap(key)
    service.create_task(key, "2026Q3", title="Add login flow",
                        content="the filter module owns the session check")
    service.create_task(key, "2026Q3", title="Fix table filter",
                        content="dropdown clips when the list is short")
    service.create_task(key, "2026Q3", title="Drop legacy sync")
    service.transition_task(key, f"{key}-002", "in_progress", branch=f"fix/{key}-002/filter")
    service.transition_task(key, f"{key}-003", "cancelled", reason="not needed")
    return key


# ---------------------------------------------------------------- get_task

def test_get_task_by_id_without_key():
    _seed()
    got = service.get_task("DLY-002")
    assert got["project"] == "DLY"
    assert got["task"]["period"] == "2026Q3"
    assert got["task"]["title"] == "Fix table filter"
    assert got["task"]["branch"] == "fix/DLY-002/filter"


def test_get_task_unknown_id_and_bad_shape():
    _seed()
    with pytest.raises(service.FronyBoardError, match="not found"):
        service.get_task("DLY-099")
    with pytest.raises(service.FronyBoardError, match="full id"):
        service.get_task("2")


# ---------------------------------------------------------------- search_tasks

def test_search_matches_title_id_and_content():
    _seed()
    by_title = service.search_tasks("login")
    assert [h["id"] for h in by_title["hits"]] == ["DLY-001"]
    assert by_title["hits"][0]["match"] == "title"

    by_id = service.search_tasks("dly-002")
    assert by_id["hits"][0]["match"] == "id"

    by_content = service.search_tasks("clips")
    hit = by_content["hits"][0]
    assert hit["id"] == "DLY-002" and hit["match"] == "content"
    assert hit["content"] == "dropdown clips when the list is short"
    assert "content" not in service.search_tasks("legacy", include_cancelled=True)["hits"][0]


def test_search_orders_by_status_then_id_and_hides_cancelled():
    _seed()
    # "filter" hits DLY-001 (content), DLY-002 (title); DLY-003 is cancelled and unmatched anyway
    hits = service.search_tasks("filter")["hits"]
    assert [h["id"] for h in hits] == ["DLY-002", "DLY-001"]  # in_progress before todo
    # project-key hit includes every task; cancelled only on request
    assert [h["id"] for h in service.search_tasks("dly")["hits"]] == ["DLY-002", "DLY-001"]
    with_cancelled = service.search_tasks("dly", include_cancelled=True)["hits"]
    assert [h["id"] for h in with_cancelled] == ["DLY-002", "DLY-001", "DLY-003"]
    assert all(h["match"] == "key" for h in with_cancelled)


def test_search_across_projects_key_filter_limit_and_empty_query():
    _seed("DLY")
    _seed("AIR")
    everything = service.search_tasks("filter")
    assert everything["count"] == 4 and not everything["truncated"]
    assert [h["project"] for h in everything["hits"]] == ["AIR", "AIR", "DLY", "DLY"]

    capped = service.search_tasks("filter", limit=1)
    assert capped["count"] == 4 and capped["truncated"] and len(capped["hits"]) == 1

    only = service.search_tasks("filter", key="DLY")
    assert {h["project"] for h in only["hits"]} == {"DLY"}

    assert service.search_tasks("login", status="in_progress")["count"] == 0
    with pytest.raises(service.FronyBoardError, match="empty"):
        service.search_tasks("   ")


# ---------------------------------------------------------------- list_tasks / list_projects

def test_list_tasks_carries_content_and_filters_updated_since():
    key = _seed()
    rows = service.list_tasks(key)["tasks"]
    assert rows[0]["meta"]["created_at"] and rows[0]["title"] == "Add login flow"
    assert rows[0]["content"] == "the filter module owns the session check"

    assert service.list_tasks(key, updated_since="1h")["count"] == 2
    assert service.list_tasks(key, updated_since="2999-01-01T00:00:00")["count"] == 0
    with pytest.raises(service.FronyBoardError, match="since must be"):
        service.list_tasks(key, updated_since="yesterday")


def test_list_projects_carries_summary():
    key = _seed()
    entry = service.list_projects()["projects"][0]
    assert entry["key"] == key
    assert set(entry["summary"]) == {"task_counts", "last_activity"}
    assert entry["summary"]["task_counts"] == {"todo": 1, "in_progress": 1, "cancelled": 1}
    assert entry["summary"]["last_activity"] is not None


# ---------------------------------------------------------------- recent_activity

@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setenv("FRONYBOARD_LOG_DIR", str(tmp_path / "logs"))
    root = log.setup()
    yield root
    log.shutdown()


def _row(ts, tool, project="DLY", **extra):
    return json.dumps({"ts": ts.isoformat(timespec="milliseconds"), "req": "abc123",
                       "tool": tool, "caller": "key:frony", "project": project,
                       "args": {}, "ms": 1.0, "ok": True, **extra})


def test_recent_activity_reads_current_and_rotated_files_newest_first(logs):
    now = datetime.datetime.now(datetime.timezone.utc)
    fresh = now - datetime.timedelta(minutes=5)
    stale = now - datetime.timedelta(days=3)
    (logs / "tools.jsonl").write_text(
        _row(fresh, "create_task", task="DLY-001") + "\n"
        + _row(now - datetime.timedelta(minutes=1), "list_tasks") + "\n"
        + _row(stale, "transition_task", task="DLY-000") + "\n", encoding="utf-8")
    with gzip.open(logs / "tools.2026-01-01_00-00-00_000000.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(_row(now - datetime.timedelta(hours=2), "update_task", project="AIR", task="AIR-001") + "\n")
        fh.write("not json\n")

    got = service.recent_activity()
    assert [r["tool"] for r in got["activity"]] == ["create_task", "update_task"]  # reads dropped, stale dropped
    assert got["count"] == 2 and not got["truncated"]

    assert [r["tool"] for r in service.recent_activity(writes_only=False)["activity"]] \
        == ["list_tasks", "create_task", "update_task"]
    assert [r["project"] for r in service.recent_activity(key="AIR")["activity"]] == ["AIR"]
    assert service.recent_activity(since="7d")["count"] == 3
    capped = service.recent_activity(limit=1)
    assert capped["count"] == 2 and capped["truncated"] and len(capped["activity"]) == 1
    assert "log_dir" not in got
    row = got["activity"][0]
    assert set(row) == {"ts", "tool", "caller", "project", "task", "args"}  # no req / ms / warnings / ok


def test_recent_activity_shows_ok_only_when_false(logs):
    now = datetime.datetime.now(datetime.timezone.utc)
    (logs / "tools.jsonl").write_text(
        _row(now, "create_task", ok=False, error="rejected") + "\n", encoding="utf-8")
    row = service.recent_activity()["activity"][0]
    assert row["ok"] is False and "error" not in row


def test_recent_activity_without_logs_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("FRONYBOARD_LOG_DIR", str(tmp_path / "nowhere"))
    got = service.recent_activity()
    assert got["activity"] == [] and got["count"] == 0


# ---------------------------------------------------------------- write echoes

def test_writes_answer_without_echoing_the_task():
    key = bootstrap()
    made = service.create_task(key, "2026Q3", title="t", content="body")
    assert made == {"task_id": f"{key}-001", "period": "2026Q3", "status": "todo"}
    upd = service.update_task(key, f"{key}-001", content="new body", title="t2")
    assert upd == {"task_id": f"{key}-001", "period": "2026Q3", "updated": ["content", "title"]}
    assert service.get_task(f"{key}-001")["task"]["content"] == "new body"


def test_search_narrows_by_period_and_exact_tag():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="filter a", tags=["frontend", "ui"])
    service.create_task(key, "2026Q4", title="filter b", tags=["frontend"])
    service.create_task(key, "2026Q4", title="filter c", tags=["frontend-ish"])
    ids = lambda **kw: [h["id"] for h in service.search_tasks("filter", **kw)["hits"]]
    assert ids() == ["DLY-001", "DLY-002", "DLY-003"]
    assert ids(period="2026Q4") == ["DLY-002", "DLY-003"]
    assert ids(tag="frontend") == ["DLY-001", "DLY-002"]          # exact, not a substring
    assert ids(period="2026Q4", tag="frontend") == ["DLY-002"]
    assert ids(period="2025Q1") == []


# ---------------------------------------------------------------- summarize_work

def _stamp(task_id, **meta):
    """Rewrite a task's meta timestamps directly, so windows do not hang on the clock."""
    state = store.load_state(task_id.split("-")[0])
    period, task = service._find_task(state, task_id)
    task["meta"].update(meta)
    store.save_period(state, period)


def _finish(key, task_id, when):
    service.transition_task(key, task_id, "done", check="green")
    _stamp(task_id, created_at=when - datetime.timedelta(days=1), updated_at=when,
           completed_at=when)


@pytest.fixture
def utc(monkeypatch):
    """Windows are server-zone calendar dates; pin the zone so the runner's does not matter."""
    monkeypatch.setenv("FRONYBOARD_TZ", "UTC")


def _work():
    """DLY: two done in 2026Q3 (one backend), one done in Q2. AIR (archived): one done in
    Q3. Plus one open DLY task, which never counts as done."""
    bootstrap("DLY")
    bootstrap("AIR")
    D = datetime.datetime
    service.create_task("DLY", "2026Q3", title="login", tags=["backend"])
    service.create_task("DLY", "2026Q3", title="drawer", tags=["frontend"])
    service.create_task("DLY", "2026Q2", title="spike")
    service.create_task("DLY", "2026Q3", title="still open")
    service.create_task("AIR", "2026Q3", title="gateway", tags=["backend"])
    _finish("DLY", "DLY-001", D(2026, 7, 2, 10))     # Thursday, week of 2026-06-29
    _finish("DLY", "DLY-002", D(2026, 9, 30, 23))    # last hour of the quarter
    _finish("DLY", "DLY-003", D(2026, 6, 30, 12))    # Q2
    _finish("AIR", "AIR-001", D(2026, 8, 10, 9))     # Monday
    _stamp("DLY-004", created_at=D(2026, 7, 5), updated_at=D(2026, 7, 5))
    service.update_project("AIR", status="archived")


def test_summarize_work_counts_a_quarter_per_project_tag_and_week(utc):
    _work()
    out = service.summarize_work(titles=True)                 # the current quarter (pinned to 2026Q3)
    assert out["window"] == {"from": "2026-07-01", "to": "2026-10-01"}
    assert out["total_done"] == 3
    assert [(p["key"], p["done"]) for p in out["by_project"]] == [("DLY", 2), ("AIR", 1)]
    dly = out["by_project"][0]
    assert dly["name"] == "Dailying"
    assert dly["created"] == 3          # DLY-001, DLY-002 and the open DLY-004; DLY-003 is Q2
    assert dly["by_tag"] == {"backend": 1, "frontend": 1}
    assert [t["id"] for t in dly["tasks"]] == ["DLY-002", "DLY-001"]       # newest first
    assert dly["tasks"][0] == {"id": "DLY-002", "title": "drawer",
                               "completed": "2026-09-30T23:00:00"}
    assert "truncated" not in dly
    assert out["by_tag"] == {"backend": 2, "frontend": 1}
    assert out["by_week"] == [{"week_start": "2026-06-29", "done": 1},
                              {"week_start": "2026-08-10", "done": 1},
                              {"week_start": "2026-09-28", "done": 1}]
    assert service.summarize_work(period="2026Q3", titles=True) == out
    assert service.summarize_work(period="2026Q2")["total_done"] == 1


def test_summarize_work_since_until_and_filters(utc):
    _work()
    out = service.summarize_work(since="2026-06-30", until="2026-07-03", titles=True)
    assert out["window"] == {"from": "2026-06-30", "to": "2026-07-03"}
    assert sorted(t["id"] for p in out["by_project"] for t in p["tasks"]) == ["DLY-001", "DLY-003"]
    # until is exclusive
    assert service.summarize_work(since="2026-06-30", until="2026-07-02")["total_done"] == 1

    only_air = service.summarize_work(key="AIR")
    assert [p["key"] for p in only_air["by_project"]] == ["AIR"] and only_air["total_done"] == 1
    backend = service.summarize_work(tag="backend")
    assert [(p["key"], p["done"]) for p in backend["by_project"]] == [("AIR", 1), ("DLY", 1)]
    assert backend["by_tag"] == {"backend": 2}
    lean = service.summarize_work(titles=False)
    assert all("tasks" not in p for p in lean["by_project"]) and lean["total_done"] == 3
    # titles come by default only for one project
    assert all("tasks" not in p for p in service.summarize_work()["by_project"])
    assert [t["id"] for t in only_air["by_project"][0]["tasks"]] == ["AIR-001"]


def test_summarize_work_window_follows_the_server_zone(monkeypatch):
    """Stamps are naive UTC; a KST quarter starts at 2026-06-30 15:00 UTC."""
    monkeypatch.setenv("FRONYBOARD_TZ", "Asia/Seoul")
    bootstrap()
    service.create_task("DLY", "2026Q3", title="early")
    _finish("DLY", "DLY-001", datetime.datetime(2026, 6, 30, 16))   # 2026-07-01 01:00 KST
    out = service.summarize_work(period="2026Q3")
    assert out["total_done"] == 1
    assert out["by_week"] == [{"week_start": "2026-06-29", "done": 1}]
    assert service.summarize_work(period="2026Q2")["total_done"] == 0


def test_summarize_work_falls_back_to_updated_at(utc):
    bootstrap()
    service.create_task("DLY", "2026Q3", title="old record")
    service.transition_task("DLY", "DLY-001", "done", check="green")
    state = store.load_state("DLY")
    task = state.periods["2026Q3"].data["tasks"][0]
    task["meta"].pop("completed_at")       # a record from before completed_at existed
    task["meta"]["updated_at"] = datetime.datetime(2026, 8, 1, 12)
    store.save_period(state, "2026Q3")
    out = service.summarize_work(period="2026Q3", key="DLY")
    assert out["total_done"] == 1
    assert out["by_project"][0]["tasks"][0]["completed"] == "2026-08-01T12:00:00"


def test_summarize_work_caps_titles_per_project(utc, monkeypatch):
    monkeypatch.setattr(service, "SUMMARY_TASKS", 2)
    bootstrap()
    for n in range(1, 5):
        service.create_task("DLY", "2026Q3", title=f"t{n}")
        _finish("DLY", f"DLY-{n:03d}", datetime.datetime(2026, 7, n + 1))
    entry = service.summarize_work(titles=True)["by_project"][0]
    assert entry["done"] == 4 and [t["id"] for t in entry["tasks"]] == ["DLY-004", "DLY-003"]
    assert entry["truncated"] == 2


def test_summarize_work_refuses_bad_windows():
    bootstrap()
    with pytest.raises(service.FronyBoardError, match="either period or since/until.*drop"):
        service.summarize_work(period="2026Q3", since="2026-07-01")
    with pytest.raises(service.FronyBoardError, match="either period or since/until"):
        service.summarize_work(period="2026Q3", until="2026-08-01")
    with pytest.raises(service.FronyBoardError, match="since must be an ISO date"):
        service.summarize_work(since="last month")
    with pytest.raises(service.FronyBoardError, match="until needs since"):
        service.summarize_work(until="2026-08-01")
    with pytest.raises(service.FronyBoardError, match="must be after since"):
        service.summarize_work(since="2026-08-01", until="2026-08-01")
    with pytest.raises(service.FronyBoardError, match="must look like 2026Q3"):
        service.summarize_work(period="2026-Q3")
    with pytest.raises(service.FronyBoardError, match="list_projects"):
        service.summarize_work(key="ZZZ")
