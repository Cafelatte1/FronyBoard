"""MCP tool-surface wiring tests — the glue between the tools and the service layer."""

import asyncio
import datetime
import json
import re

import anyio
import pytest
from mcp.client import Client

from fronyboard import server, service, store
from conftest import bootstrap


def test_task_tools_derive_key_from_task_id():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="x")

    out = server.update_task(task_id="DLY-001", title="renamed")
    assert out == {"task_id": "DLY-001", "period": "2026Q3", "updated": ["title"]}

    out = server.transition_task(task_id="DLY-001", status="in_progress",
                                 branch="feat/DLY-001/renamed")
    assert out["to"] == "in_progress"

    task = service.list_tasks(key)["tasks"][0]
    assert task["title"] == "renamed"
    assert task["status"] == "in_progress"


def test_task_tools_accept_matching_key_and_reject_mismatch():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="x")

    out = server.update_task(task_id="DLY-001", title="ok", key="DLY")
    assert out["updated"] == ["title"]
    with pytest.raises(service.FronyBoardError, match="does not match"):
        server.update_task(task_id="DLY-001", title="nope", key="AIR")
    with pytest.raises(service.FronyBoardError, match="does not match"):
        server.transition_task(task_id="DLY-001", status="done", key="AIR")


def _tools():
    return {t.name: t for t in asyncio.run(server.mcp.list_tools())}


def test_instructions_fit_what_clients_keep_and_point_to_help():
    assert len(server.mcp.instructions) <= 512
    assert "help" in server.mcp.instructions


def test_help_is_one_markdown_text_block_naming_every_tool():
    result = asyncio.run(server.mcp.call_tool("help", {}))
    assert result.structured_content is None
    assert [c.type for c in result.content] == ["text"]
    guide = result.content[0].text
    assert guide.startswith("# FronyBoard guide")
    missing = [name for name in _tools() if f"`{name}`" not in guide]
    assert missing == []


def test_help_description_names_at_most_five_working_tools_but_none_of_their_words():
    tools = _tools()
    description = tools["help"].description
    named = [name for name in tools if name != "help" and name in description]
    assert sorted(named) == ["create_task", "get_status", "list_tasks", "search_tasks", "transition_task"]
    words = description
    for name in tools:
        words = words.replace(name, "")
    words = words.lower()
    for term in ("task", "project", "quarter", "roadmap", "milestone", "retrospective",
                 "태스크", "프로젝트", "분기", "회고"):
        assert term not in words, term


def test_tool_descriptions_open_with_when_to_use_and_fit_2kb():
    for name, tool in _tools().items():
        assert tool.description.startswith("Use it "), name
        assert len(tool.description.encode()) <= 2048, name


def test_what_the_model_reads_is_english():
    tools = _tools()
    guide = asyncio.run(server.mcp.call_tool("help", {})).content[0].text
    texts = [server.mcp.instructions, guide, *(t.description for t in tools.values())]
    assert not [t for t in texts if re.search("[가-힣]", t)]


def test_serve_local_refuses_a_non_loopback_host():
    with pytest.raises(SystemExit, match="loopback"):
        server.serve("0.0.0.0", 8642, local=True)


# ------------------------------------------- lean agent tools (AIR-101), through the MCP layer

def _call(name, args):
    """One tools/call through a real client, so middleware and argument validation run."""
    async def run():
        async with Client(server.mcp) as c:
            return await c.call_tool(name, args)
    result = anyio.run(run)
    text = "".join(c.text for c in result.content)
    return result.is_error, (text if result.is_error else json.loads(text))


def test_create_task_without_period_uses_the_current_quarter():
    service.create_project("NEW")
    is_error, out = _call("create_task", {"key": "NEW", "title": "first"})
    assert not is_error
    assert out == {"task_id": "NEW-001", "period": "2026Q3", "status": "todo"}


def test_create_task_can_start_the_work_in_the_same_call():
    key = bootstrap()
    is_error, out = _call("create_task", {"key": key, "title": "x", "status": "in_progress",
                                          "branch": "feat/{id}/x"})
    assert not is_error
    assert out == {"task_id": "DLY-001", "period": "2026Q3", "status": "in_progress"}
    task = service.get_task("DLY-001")["task"]
    assert task["status"] == "in_progress" and task["branch"] == "feat/DLY-001/x"
    assert task["meta"]["started_at"]


@pytest.mark.parametrize("status", ["done", "blocked", "cancelled", "nope"])
def test_create_task_refuses_any_other_starting_status(status):
    key = bootstrap()
    is_error, msg = _call("create_task", {"key": key, "title": "x", "status": status})
    assert is_error
    assert "create_task starts a task as todo or in_progress" in msg
    assert "transition_task handles the other statuses" in msg
    assert service.list_tasks(key)["count"] == 0


def test_update_task_answers_with_the_changed_fields():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="x")
    is_error, out = _call("update_task", {"task_id": "DLY-001", "title": "y", "tags": ["ui"],
                                          "content": "why"})
    assert not is_error
    assert out == {"task_id": "DLY-001", "period": "2026Q3", "updated": ["content", "tags", "title"]}


def test_an_overlong_note_gets_the_servers_own_message_and_the_schema_hints_the_limit():
    tools = _tools()
    schemas = {name: tools[name].input_schema["properties"] for name in tools}
    for tool, field in (("create_task", "content"), ("update_task", "content"),
                        ("update_task", "check"), ("transition_task", "check")):
        assert schemas[tool][field]["maxLength"] == 300, (tool, field)
    assert "period" not in tools["create_task"].input_schema["required"]

    key = bootstrap()
    is_error, msg = _call("create_task", {"key": key, "title": "x", "content": "x" * 342})
    assert is_error
    assert "content is 342 characters, over the 300 limit — shorten it by 42 and call again" in msg
    assert service.list_tasks(key)["count"] == 0


def _stamp(task_id, **meta):
    """Rewrite a task's meta timestamps directly, so ordering does not hang on the clock."""
    state = store.load_state(task_id.split("-")[0])
    period, task = service._find_task(state, task_id)
    task["meta"].update(meta)
    store.save_period(state, period)


def test_list_tasks_returns_the_newest_five_without_meta():
    key = bootstrap()
    for n in range(1, 8):
        service.create_task(key, "2026Q3", title=f"t{n}")
        day = datetime.datetime(2026, 8, n)
        _stamp(f"DLY-{n:03d}", created_at=day, updated_at=day)

    service.transition_task(key, "DLY-002", "done", check="pytest: green")
    _stamp("DLY-002", updated_at=datetime.datetime(2026, 9, 1))

    is_error, out = _call("list_tasks", {"key": key})
    assert not is_error
    assert out["count"] == 7 and out["truncated"] is True
    assert [t["id"] for t in out["tasks"]] == ["DLY-002", "DLY-007", "DLY-006", "DLY-005", "DLY-004"]
    assert all("meta" not in t for t in out["tasks"])
    assert out["tasks"][0]["completed_at"]
    assert all("completed_at" not in t for t in out["tasks"][1:])

    is_error, out = _call("list_tasks", {"key": key, "limit": 10})
    assert out["count"] == 7 and out["truncated"] is False and len(out["tasks"]) == 7

    full = service.list_tasks(key)       # the full shape, without a limit, is unchanged
    assert [t["id"] for t in full["tasks"]] == [f"DLY-{n:03d}" for n in range(1, 8)]
    assert "truncated" not in full and all("meta" in t for t in full["tasks"])


def test_list_projects_is_lean_unless_details_are_asked_for():
    service.create_project("NEW", name="New", description="a board", repo="o/new")
    _, lean = _call("list_projects", {})
    assert "data_root" not in lean
    assert set(lean["projects"][0]) == {"key", "name", "status", "summary"}
    _, full = _call("list_projects", {"include_details": True})
    assert "data_root" in full
    entry = full["projects"][0]
    assert entry["description"] == "a board" and entry["repo"] == "o/new" and entry["meta"]


def test_get_status_shows_five_finished_tasks():
    key = bootstrap()
    for n in range(1, 13):
        service.create_task(key, "2026Q3", title=f"t{n}")
        service.transition_task(key, f"DLY-{n:03d}", "done", check="ok")
    _, out = _call("get_status", {"key": key})
    assert len(out["recent_done"]) == 5


def test_project_is_accepted_for_key(tmp_path, monkeypatch):
    from fronyboard import log
    monkeypatch.setenv("FRONYBOARD_LOG_DIR", str(tmp_path / "logs"))
    root = log.setup()
    try:
        key = bootstrap()
        is_error, out = _call("get_status", {"project": key})
        assert not is_error and out["key"] == key
        is_error, out = _call("create_task", {"project": key, "title": "x"})
        assert not is_error and out["task_id"] == "DLY-001"
        # an explicit key wins; `project` then stays an unknown argument
        is_error, _ = _call("get_status", {"key": key, "project": "ZZZ"})
        assert not is_error
        # a tool without `key` is left alone
        is_error, _ = _call("get_task", {"task_id": "DLY-001", "project": key})
        assert not is_error
    finally:
        log.shutdown()
    rows = [json.loads(line) for line in (root / "tools.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["tool"] == "get_status" and rows[0]["project"] == key
    assert "project" not in rows[0]["args"]


def test_planning_tools_are_gone_and_summarize_work_is_listed():
    tools = _tools()
    for name in ("get_roadmap", "set_overview", "set_check", "upsert_milestone",
                 "open_period", "close_period", "get_retrospective"):
        assert name not in tools, name
    assert "summarize_work" in tools
    assert set(tools["search_tasks"].input_schema["properties"]) >= {"period", "tag"}
    assert set(tools["summarize_work"].input_schema["properties"]) ==         {"period", "since", "until", "key", "tag", "titles"}


def test_summarize_work_error_says_what_to_drop():
    is_error, msg = _call("summarize_work", {"period": "2026Q3", "since": "2026-07-01"})
    assert is_error and "drop period" in msg and "drop since/until" in msg


def test_an_unknown_project_is_named_in_the_answer():
    is_error, msg = _call("get_status", {"key": "NOPE"})
    assert is_error and "Unknown project 'NOPE'" in msg
