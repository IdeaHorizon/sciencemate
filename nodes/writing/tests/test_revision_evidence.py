"""Versioned observations survive restart, independent of the model's narrative."""

import json

import pytest

from core import conversation_store, tool_catalog, tool_registry, work_progress
from core.loader import load_harness
from core.loop_hooks import HookContext
from core.state import State
from core.summarizer import estimate_text_tokens
from nodes.writing import revision_evidence, revision_progress
from nodes.writing.tests.test_revision_progress import AFTER, BEFORE, SECTION, SLOT, _copy


@pytest.mark.asyncio
async def test_review_groups_survive_a_stale_summary_and_only_changed_evidence_reopens(tmp_path):
    state, source = _copy(tmp_path)
    table = state.project_worktree / "counts.csv"
    table.write_text("participants,27\n")
    state.hook_state["node_inputs"]["revision_items"] = [
        {"location": "test", "source": "review C2/C6/C7；counts.csv", "check": "Check counts"},
        {
            "location": "results",
            "concern_ids": ["C1", "C2"],
            "path": SECTION,
            "source": "counts.csv",
            "check": "Check the revised statement",
        },
    ]
    ctx = HookContext(load_harness("writing"), state, [], 691)
    state.hook_state["_summary_coverage"] = {"accepted_turn": 465}
    revision_progress.begin(ctx)
    ledger = state.hook_state[SLOT]
    assert ledger["issues"]["C2"]["groups"] == [1, 2]
    source.write_text(source.read_text().replace(BEFORE, AFTER))
    ctx.tool_call_records = [
        {
            "name": "edit_file",
            "result": {"status": "success", "path": str(source), "replacements_made": 1},
        }
    ]
    await revision_progress.observe(ctx)
    assert ledger["issues"]["C1"]["status"] == "edited"
    assert ledger["issues"]["C6"]["status"] == "pending"
    check = revision_evidence.record_check
    assert (await check(state, "C6", "verified", "No evidence"))["status"] == "error"
    assert (
        await check(state, "C6", "verified", "Invented", [{"path": "counts.csv", "quote": "28"}])
    )["status"] == "error"
    assert (
        await check(
            state,
            "C6",
            "rebutted",
            "Original table",
            [{"path": "counts.csv", "quote": "participants,27"}],
        )
    )["status"] == "success"
    assert (
        await check(
            state, "C1", "verified", "Revised wording", [{"path": str(source), "quote": AFTER}]
        )
    )["status"] == "success"
    await check(state, "C7", "blocked", "Missing template rule")
    assert (
        await check(state, "C2", "verified", "Wrong PDF", page={"number": 9, "quote": "Conclusion"})
    )["status"] == "error"
    data = json.loads(json.dumps(conversation_store.state_snapshot(state)))
    restored = State.reopen("writing", state.root.parent, state.run_id)
    restored.project_worktree = state.project_worktree
    conversation_store.restore_snapshot(restored, data)
    ctx = HookContext(ctx.harness, restored, [], 762)
    notice = revision_progress.begin(ctx)
    assert "465" in notice.content and "691" in notice.content
    assert work_progress.revision_report(restored)["issue_counts"] == {
        "verified": 1,
        "edited": 1,
        "blocked": 1,
        "rebutted": 1,
    }
    source.write_text(source.read_text().replace(AFTER, BEFORE))
    revision_progress.begin(ctx)
    issues = restored.hook_state[SLOT]["issues"]
    assert issues["C1"]["status"] == "pending"
    assert issues["C6"]["status"] == "rebutted"
    assert issues["C7"]["status"] == "blocked"
    table.write_text("participants,28\n")
    revision_progress.begin(ctx)
    assert issues["C6"]["status"] == "pending"


@pytest.mark.asyncio
async def test_pdf_check_uses_same_version_and_reopens_on_change(tmp_path, monkeypatch):
    state, _ = _copy(tmp_path)
    ctx = HookContext(load_harness("writing"), state, [], 695)
    revision_progress.begin(ctx)
    build = {"status": "success", "source_revision": "R1", "pdf_sha256": "P1"}
    monkeypatch.setattr(revision_evidence, "_render", lambda state: build.copy())
    (state.project_worktree / "paper/pages.txt").write_text("First page\fFinal page")
    ctx.tool_call_records = [{"name": "render_manuscript", "result": build}]
    await revision_progress.observe(ctx)
    check = revision_evidence.record_check
    for number, expected in ((1, "error"), (2, "success")):
        result = await check(
            state,
            "item-1",
            "verified",
            "Located the heading",
            page={"number": number, "quote": "Final page"},
        )
        assert result["status"] == expected
    assert work_progress.revision_report(state)["last_build_turn"] == 695
    build["pdf_sha256"] = "P2"
    revision_progress.begin(ctx)
    assert work_progress.revision_report(state)["build_current"] is False
    assert state.hook_state[SLOT]["issues"]["item-1"]["status"] == "pending"


@pytest.mark.asyncio
async def test_schema_projection_cannot_grant_unavailable_tools(tmp_path):
    state, _ = _copy(tmp_path)
    harness = load_harness("writing")
    granted = tool_registry.list_tools_for_node("writing", harness.tools, state=state)
    schemas = [tool_registry.to_openai_schema(t) for t in granted if t.name != "web_search"]
    baseline = estimate_text_tokens(json.dumps(schemas, ensure_ascii=False))
    initial = tool_catalog.project(harness, state, schemas)
    tool_catalog.measure(state, initial)
    assert state.hook_state["_tool_schema_tokens"] < baseline
    names = {s["function"]["name"] for s in initial}
    assert {
        "read_file",
        "edit_file",
        "read_tool_result",
        "submit_manuscript",
        "record_revision_check",
        "load_tool_group",
    } <= names
    assert "write_bibliography" not in names
    assert (await tool_catalog.load_group(state, "shell"))["status"] == "error"
    await tool_catalog.load_group(state, "sources")
    expanded = tool_catalog.project(harness, state, schemas)
    mounted = {s["function"]["name"] for s in expanded}
    assert "write_bibliography" in mounted and "web_search" not in mounted
    assert mounted <= {t["function"]["name"] for t in schemas}
    await tool_catalog.load_group(state, "format")
    newer = tool_catalog.project(harness, state, schemas)
    assert "write_bibliography" not in {s["function"]["name"] for s in newer}
    state.hook_state["_node_work_segment"] = {"stage": "layout_revision"}
    layout = tool_catalog.project(harness, state, schemas)
    assert "copy_source_figure" in {s["function"]["name"] for s in layout}


def test_exact_source_gaps_do_not_cross_versions_or_units(tmp_path):
    from core import read_progress
    from core.context_view import get
    from core.llm import LLMMessage

    state, source = _copy(tmp_path)
    get(state)
    row = {
        "path": str(source),
        "source_sha256": "v1",
        "position_unit": "characters",
        "total_chars": 200,
    }
    for start, length, expected in [(50, 40, [0, 50]), (0, 60, [90, 200]), (80, 120, [])]:
        observation = {
            "path": str(source),
            "sha256": "v1",
            "position_unit": "characters",
            "offset": start,
            "read_chars": length,
        }
        result = LLMMessage(
            role="tool",
            name="read_writing_source",
            tool_call_id=str(start),
            content=json.dumps({"_source_observations": [observation]}),
        )
        read_progress.acknowledge(state, [result])
        assert read_progress.source_gap(state, row) == expected
    assert read_progress.source_gap(state, {**row, "source_sha256": "v2"}) == [0, 200]
    assert read_progress.source_gap(
        state, {**row, "position_unit": "numbered_lines", "total_lines": 12}
    ) == [0, 12]


def test_upgrade_preserves_observed_changes_and_followups_only_reset_read_pressure(tmp_path):
    state, _ = _copy(tmp_path)
    ctx = HookContext(load_harness("writing"), state, [], 762)
    revision_progress.begin(ctx)
    ledger = state.hook_state[SLOT]
    scope = [state.run_id, {}, state.hook_state["node_inputs"], None, None]
    ledger["identity"] = revision_progress._digest(json.dumps(scope, sort_keys=True))
    ledger.pop("direction")
    ledger.pop("issues")
    ledger.update(rounds=40, changed_at=691)
    revision_progress.begin(ctx)
    assert ledger["rounds"] == 40
    state.hook_state["_supervision_user_version"] = 2
    revision_progress.begin(ctx)
    assert state.hook_state[SLOT]["changed_at"] == 691
    assert state.hook_state[SLOT]["rounds"] == 0


@pytest.mark.asyncio
async def test_literal_hit_does_not_close_a_group_with_outstanding_concerns(tmp_path):
    state, source = _copy(tmp_path)
    item = state.hook_state["node_inputs"]["revision_items"][0]
    item["concern_ids"] = ["C1", "C2"]
    ctx = HookContext(load_harness("writing"), state, [], 4)
    revision_progress.begin(ctx)
    source.write_text(source.read_text().replace(BEFORE, AFTER))
    ctx.tool_call_records = [
        {
            "name": "edit_file",
            "result": {"status": "success", "path": str(source), "replacements_made": 1},
        }
    ]
    await revision_progress.observe(ctx)
    ledger = state.hook_state[SLOT]
    assert ledger["matched"] == [1]
    assert revision_evidence.navigation(ledger)[1] == [1]
    for key, expected in [("C1", [1]), ("C2", [])]:
        result = await revision_evidence.record_check(
            state, key, "verified", "Checked scope", [{"path": str(source), "quote": AFTER}]
        )
        assert result["status"] == "success"
        assert revision_evidence.navigation(ledger)[1] == expected
    source.write_text(source.read_text().replace(AFTER, BEFORE))
    revision_progress.begin(ctx)
    assert revision_evidence.navigation(ledger)[1] == [1]
    assert work_progress.revision_report(state)["issue_counts"] == {"pending": 2}
