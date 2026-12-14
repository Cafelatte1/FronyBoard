"""Direct validation-gate tests — rules and warnings the service layer cannot produce.

The service gate blocks invalid mutations, so broken states are built in memory
(or written straight to disk) and fed to validate_state.
"""

import datetime

from fronyboard import service, store, validation
from conftest import bootstrap


def _report(key):
    return validation.validate_state(store.load_state(key))


def test_planned_milestone_without_period_file_is_a_warning():
    key = bootstrap()
    service.upsert_milestone(key, "2026", "Q4", goal="v2", status="planned")
    report = _report(key)
    assert not report.errors
    assert any("planned period not opened yet: 2026Q4" in w for w in report.warnings)


def test_period_without_a_milestone_is_valid_and_its_tasks_are_checked():
    key = bootstrap()
    state = store.load_state(key)
    state.periods["2025Q1"] = store.PeriodState(data={"tasks": []})
    store.save_period(state, "2025Q1")
    report = _report(key)
    assert not report.errors and not report.warnings

    state.periods["2025Q1"].data["tasks"].append({"id": "DLY-900", "status": "todo"})
    report = validation.validate_state(state)
    assert any("2025Q1 tasks[DLY-900]: missing title" in e for e in report.errors)


def test_done_milestone_requires_result():
    key = bootstrap()
    state = store.load_state(key)
    state.roadmap["years"]["2026"]["milestones"]["Q3"]["status"] = "done"
    report = validation.validate_state(state)
    assert any("retrospective closes a period" in e for e in report.errors)


def test_active_milestone_without_period_file_is_an_error():
    key = bootstrap()
    state = store.load_state(key)
    state.roadmap["years"]["2026"]["milestones"]["Q4"] = {
        "goal": "v2", "status": "active", "meta": store.new_meta()}
    report = validation.validate_state(state)
    assert any("2026Q4 is active but its period record is missing" in e
               for e in report.errors)


def test_meta_timestamps_must_be_ordered_naive_utc():
    key = bootstrap()
    state = store.load_state(key)
    meta = state.roadmap["years"]["2026"]["overview"]["meta"]
    meta["updated_at"] = meta["created_at"] - datetime.timedelta(seconds=1)
    report = validation.validate_state(state)
    assert any("updated_at < meta.created_at" in e for e in report.errors)

    state = store.load_state(key)
    meta = state.roadmap["years"]["2026"]["overview"]["meta"]
    meta["created_at"] = datetime.datetime.now(datetime.timezone.utc)
    report = validation.validate_state(state)
    assert any("carries a timezone" in e for e in report.errors)


def test_task_status_field_invariants():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="x")

    state = store.load_state(key)
    state.periods["2026Q3"].data["tasks"][0]["cancel_reason"] = "leftover"
    report = validation.validate_state(state)
    assert any("only valid on a cancelled task" in e for e in report.errors)

    state = store.load_state(key)
    state.periods["2026Q3"].data["tasks"][0]["meta"]["completed_at"] = store.now()
    report = validation.validate_state(state)
    assert any("only valid on a done task" in e for e in report.errors)


def test_content_must_be_one_short_line():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="x")
    state = store.load_state(key)
    task = state.periods["2026Q3"].data["tasks"][0]

    def errors(content):
        task["content"] = content
        return " ".join(validation.validate_state(state).errors)

    assert "content must be a single line" in errors("one\ntwo")
    assert ("content is 301 characters, over the 300 limit — shorten it by 1 and call again"
            in errors("x" * 301))

    assert not errors("x" * 300)
    assert "content must be a string" in errors(3)


def test_duplicate_task_ids_are_an_error():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="x")
    state = store.load_state(key)
    tasks = state.periods["2026Q3"].data["tasks"]
    tasks.append(dict(tasks[0]))
    report = validation.validate_state(state)
    assert any("duplicate id" in e for e in report.errors)


def test_tag_rules_are_enforced():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="x")
    state = store.load_state(key)
    task = state.periods["2026Q3"].data["tasks"][0]

    def errors(tags):
        task["tags"] = tags
        return " ".join(validation.validate_state(state).errors)

    assert "list of strings" in errors("frontend")
    assert "non-empty string" in errors([""])
    assert "longer than 24" in errors(["x" * 25])
    assert "must not contain a comma" in errors(["a,b"])
    assert "leading/trailing whitespace" in errors([" ui"])
    assert "duplicate tag" in errors(["ui", "ui"])
    assert "at most 8 tags" in errors([f"t{n}" for n in range(9)])
    assert not errors(["ui", "backend"])


def test_depends_on_rules_are_enforced():
    key = bootstrap()
    service.create_task(key, "2026Q3", title="first")
    service.create_task(key, "2026Q3", title="second")
    state = store.load_state(key)
    task = state.periods["2026Q3"].data["tasks"][1]

    def errors(depends_on):
        task["depends_on"] = depends_on
        return " ".join(validation.validate_state(state).errors)

    assert "list of task ids" in errors("DLY-001")
    assert "full task ids" in errors(["x"])
    assert "itself" in errors(["DLY-002"])
    assert "duplicate depends_on" in errors(["DLY-001", "DLY-001"])
    assert "unknown task" in errors(["DLY-099"])
    assert not errors(["DLY-001"])
