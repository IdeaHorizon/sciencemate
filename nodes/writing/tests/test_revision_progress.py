"""Controlled provider with actual writing tools, on a separate manuscript copy."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse, framework_notice
from core.loader import load_harness
from core.loop_hooks import HookContext
from core.state import State
from nodes.writing import revision_progress

bootstrap()
SLOT = "writing_revision_progress"
BEFORE = "在拓扑6归一化后的可比 RoCE 标签子集下"
AFTER = "在拓扑6归一化后的可比 RoCE 标签子集内"
SECTION = "sections/results.tex"


def _copy(tmp_path):
    root = tmp_path / "project"
    shutil.copytree(Path(__file__).parent / "fixtures" / "rebuild", root)
    file = root / "paper/manuscript" / SECTION
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    state = State.new(
        "writing", tmp_path / "runs", project_id="paper", session_id="repair", project_worktree=root
    )
    state.hook_state["node_inputs"] = {
        "writing_work": {"scope": "focused_edit"},
        "revision_items": [
            {
                "location": "results",
                "path": SECTION,
                "source": "triage.md:28",
                "check": "verify scope",
                "before": BEFORE,
                "after": AFTER,
            }
        ],
    }
    assert file.read_text().count(BEFORE) == 1
    return state, file


def _call(name, turn, **args):
    return LLMResponse(
        "",
        [
            {
                "id": f"call-{turn}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
        "tool_calls",
        {},
    )


def _events(state, name):
    return [
        r
        for line in state.transcript_path.read_text().splitlines()
        if (r := json.loads(line))["event"] == name
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["mixed", "fresh", "corrected", "readonly"])
async def test_reading_a_large_triage_list(tmp_path, mode):
    state, file = _copy(tmp_path)
    source = state.project_worktree / "triage.md"
    source.write_text(
        "".join(f"Revision {i:05d}. Evaluate the stated evidence.\n" for i in range(3800))
    )
    if mode == "readonly":
        state.hook_state["node_inputs"]["writing_work"]["scope"] = "read_only"
    harness = NodeHarness(
        node_type="writing", tools=["read_file", "edit_file"], max_turns=30, loop_hooks=[SLOT]
    )

    class Author:
        turn = 0

        async def chat(self, messages, **kwargs):
            self.turn += 1
            t = self.turn
            current = [m for m in messages if m.context_slot == SLOT]
            assert len(current) == (0 if mode == "readonly" else 1)
            if t == 4 and mode == "mixed":
                assert "聚焦一项" in current[0].content
            if t == 10 and mode == "corrected":
                assert "聚焦一项" in current[0].content
                return _call("edit_file", t, path=str(file), old_string=BEFORE, new_string=AFTER)
            if mode == "corrected" and t == 11:
                assert state.hook_state[SLOT]["matched"] == [1]
                assert "聚焦一项" not in current[0].content
            if t > 18:
                return LLMResponse("done", [], "stop", {})
            start, size = ((t - 1) // 3 * 100, 100) if t % 3 == 1 else ((t - 1) // 3 * 100 + t, 4)
            if mode == "fresh":
                start, size = t * 20, 20
            return _call("read_file", t, path=str(source), offset=start, limit=size)

    result = await run_loop(
        harness, state, [LLMMessage(role="user", content="Check the assigned passage")], Author()
    )
    reviews = _events(state, "revision_progress_review")
    if mode == "mixed":
        assert result.terminal_cause == "hook_terminal_failed"
        assert result.status == "failed" and result.turns == 18
        assert [r["turn"] for r in reviews] == [9, 18]
        assert all(r["mostly_repeated_rounds"] == 6 for r in reviews)
        assert reviews[-1]["unverified_indices"] == [1] and "[1]" in result.final_text
    else:
        assert result.status == "completed"
    if mode == "readonly":
        assert not reviews and SLOT not in state.hook_state
    if mode == "fresh":
        assert [r["turn"] for r in reviews] == [12]
        assert not _events(state, "context_compaction")
    if mode == "corrected":
        assert [r["turn"] for r in reviews] == [9]
        assert AFTER in file.read_text() and BEFORE not in file.read_text()
        assert _events(state, "revision_source_observed")[-1]["advanced"]


@pytest.mark.asyncio
async def test_no_reward_for_churn_and_revalidate_when_restored(tmp_path):
    state, file = _copy(tmp_path)
    orig = file.read_text()
    ctx = HookContext(load_harness("writing"), state, [], 1)
    revision_progress.begin(ctx)
    state.hook_state[SLOT]["rounds"] = 8
    for i, text in enumerate(
        [
            orig,
            orig + "\n% comment",
            orig + "\nunrelated",
            orig.replace(BEFORE, AFTER),
            orig,
            orig.replace(BEFORE, AFTER),
        ]
    ):
        ctx.turn = i + 1
        file.write_text(text)
        ctx.tool_call_records = [
            {
                "name": "edit_file",
                "args": {},
                "result": {"path": str(file), "status": "success", "replacements_made": 1},
            }
        ]
        await revision_progress.observe(ctx)
        assert state.hook_state[SLOT]["matched"] == ([1] if i in {3, 5} else [])
        if i < 3:
            assert state.hook_state[SLOT]["rounds"] == 8
    observed = _events(state, "revision_source_observed")
    assert [e["turn"] for e in observed if e["advanced"]] == [4]
    file.write_text(orig)
    state.hook_state[SLOT] = json.loads(json.dumps(state.hook_state[SLOT]))
    revision_progress.begin(ctx)
    assert state.hook_state[SLOT]["matched"] == []
    state.hook_state["node_inputs"]["writing_revision_delta"] = {
        "revision_action": {"concern_ids": ["R2"]}
    }
    assert "R2" in revision_progress.begin(ctx).content
    assert state.hook_state[SLOT]["best_matches"] == 0


@pytest.mark.asyncio
async def test_empty_length_reduces_history_but_keeps_the_assignment(tmp_path):
    state, file = _copy(tmp_path)
    harness = NodeHarness(
        node_type="writing",
        tools=["read_file"],
        max_turns=8,
        max_output_tokens=12000,
        loop_hooks=[SLOT],
    )
    history = [
        LLMMessage(role="user", content="Preserve this specific human request.", origin="caller")
    ]
    for i in range(8):
        history.append(LLMMessage(role="assistant", origin="model", content="old exchange " * 700))
    note = framework_notice("Pending obligation: keep the counterexample.")
    note.context_slot = "author_status"
    history.append(note)
    sizes, budgets = [], []

    class Empty:
        async def chat(self, messages, **kwargs):
            budgets.append(kwargs["max_tokens"])
            assert any(m.content == "Preserve this specific human request." for m in messages)
            assert any(m.context_slot == "author_status" for m in messages)
            assert any(m.context_slot == SLOT and "verify scope" in m.content for m in messages)
            sizes.append(sum(len(m.content or "") for m in messages))
            return LLMResponse("", [], "length", {"completion_tokens": kwargs["max_tokens"]})

    result = await run_loop(harness, state, history, Empty())
    assert result.terminal_cause == "output_limit" and result.status == "incomplete"
    assert budgets == [12000, 24000, 24000]
    assert sizes[1] < sizes[0]
    assert _events(state, "llm_truncation_recovery_injected")[0]["history_reduced"]
    assert BEFORE in file.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "focused_edit"])
async def test_dispatch_tracks_each_passage_in_the_same_author(tmp_path, monkeypatch, scope):
    from core.cancellation import current_state
    from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs
    from shared.tools.run_node import _run_node_tool

    parent, inputs, _ = parent_and_inputs(tmp_path, scope=scope)
    if scope is None:
        inputs.pop("writing_work")
    file = parent.project_worktree / "paper/manuscript" / SECTION
    marker = "Second independent claim with old wording"
    replacement = "Second independent claim with updated wording"
    file.write_text(file.read_text() + "\n" + "Separate passage. " * 3 + marker + "\n")
    inputs["revision_items"] = [
        {
            "location": "results",
            "check": "verify scope",
            "path": SECTION,
            "before": BEFORE,
            "after": AFTER,
        },
        {
            "location": "end",
            "check": "verify wording",
            "path": SECTION,
            "before": marker,
            "after": replacement,
        },
    ]
    seen = []

    class Author:
        model = "scripted-author-revision"

        async def chat(self, messages, **kwargs):
            state = current_state()
            (focus,) = [m.content for m in messages if m.context_slot == SLOT]
            seen.append((state.run_id, state.hook_state[SLOT]["matched"][:]))
            if len(seen) == 1:
                assert "verify scope" in focus
                return _call("read_file", 1, path=str(file))
            if len(seen) == 2:
                return _call("edit_file", 2, path=str(file), old_string=BEFORE, new_string=AFTER)
            if len(seen) == 3:
                assert "verify wording" in focus and "verify scope" not in focus
                return _call(
                    "edit_file", 3, path=str(file), old_string=marker, new_string=replacement
                )
            return LLMResponse("Updated the two passages in the working copy.", [], "stop", {})

    author = Author()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: author)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    assert seen == [(result["child_run_id"], matched) for matched in [[], [], [1], [1, 2]]]
    assert AFTER in file.read_text() and replacement in file.read_text()


def test_no_history_loss_when_archive_unavailable(tmp_path, monkeypatch):
    from core import summarizer
    from core.context_lifecycle import refocus_history

    state, _ = _copy(tmp_path)
    messages = [
        LLMMessage(role="user", origin="caller", content="Keep this request"),
        LLMMessage(role="assistant", origin="model", content="long history " * 5000),
    ]
    original = messages[:]
    monkeypatch.setattr(
        type(summarizer._context_view_of(state)), "archive_history", lambda *a, **kw: None
    )
    assert not refocus_history(
        load_harness("writing"), state, messages, turn=2, reason="stalled_revision"
    )
    assert messages == original
    assert _events(state, "context_refocus_skipped")[0]["reason"] == "history_storage_unavailable"


@pytest.mark.asyncio
async def test_evidenced_rebuttal_can_advance_without_changing_the_manuscript(tmp_path):
    state, file = _copy(tmp_path)
    ctx = HookContext(load_harness("writing"), state, [], 1)
    revision_progress.begin(ctx)
    ledger = state.hook_state[SLOT]
    ledger.update(rounds=9, intervened=True)
    assessment = {"disposition": "withdrawn", "prior_concern_hash": "issue-1", "references": []}
    report = {
        "status": "success",
        "critique_artifact_id": "C1",
        "source_revision": "s1",
        "revision_review": {"assessments": [assessment]},
    }
    ctx.tool_call_records = [{"name": "referee_review", "result": report}]
    await revision_progress.observe(ctx)
    assert ledger["rounds"] == 9
    assessment["references"].append({"path": "sources/table.csv"})
    report["reused_existing_observation"] = True
    await revision_progress.observe(ctx)
    assert ledger["rounds"] == 9
    report.pop("reused_existing_observation")
    await revision_progress.observe(ctx)
    assert not ledger["intervened"] and ledger["rounds"] == 0
    assert BEFORE in file.read_text() and ledger["matched"] == []
    ledger["rounds"] = 3
    report["critique_artifact_id"] = "C2"
    await revision_progress.observe(ctx)
    assert ledger["rounds"] == 3
    assert [e["kinds"] for e in _events(state, "revision_milestone_observed")] == [
        ["reviewed_resolution"]
    ]


@pytest.mark.asyncio
async def test_notes_and_export_replays_cannot_reset_the_observation_window(tmp_path):
    state, _ = _copy(tmp_path)
    ctx = HookContext(load_harness("writing"), state, [], 1)
    revision_progress.begin(ctx)
    ledger = state.hook_state[SLOT]
    ledger.update(rounds=7, window=[True] * 7)
    ctx.tool_call_records = [{"name": "write_scratchpad", "result": {"status": "success"}}]
    await revision_progress.observe(ctx)
    assert ledger["rounds"] == 7
    receipt = {"status": "success", "artifact": {"id": "M1"}, "content_revision": "v1"}
    ctx.tool_call_records = [{"name": "submit_manuscript", "result": receipt}]
    await revision_progress.observe(ctx)
    assert ledger["rounds"] == 0 and ledger["window"] == []
    ledger["rounds"] = 4
    receipt["artifact"]["id"] = "M2"
    await revision_progress.observe(ctx)
    assert ledger["rounds"] == 4
    receipt["rebuild_verified"] = True
    await revision_progress.observe(ctx)
    assert ledger["rounds"] == 0
    assert [e["kinds"] for e in _events(state, "revision_milestone_observed")] == [
        ["registered_export"],
        ["verified_rebuild"],
    ]


def test_targets_cannot_escape_the_working_manuscript(tmp_path):
    state, file = _copy(tmp_path)
    outside = file.parents[2] / "unrelated.tex"
    outside.write_text(BEFORE)
    link = file.with_name("other.tex")
    link.symlink_to(outside)
    spec = revision_progress.project_spec(state)
    assert revision_progress._target(state, spec, SECTION) == file
    for path in ("../unrelated.tex", "sections/other.tex", str(outside)):
        assert revision_progress._target(state, spec, path) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("revisit", ["offset", "cache", "new_page", "new_revision"])
async def test_revision_progress_across_context_evictions(tmp_path, revisit):
    """Only previously delivered material counts across compaction, even after a refocus."""
    from core import read_progress, work_progress

    state, target = _copy(tmp_path)
    original = target.read_bytes()
    ctx = HookContext(load_harness("writing"), state, [], 1)
    revision_progress.begin(ctx)

    def page(start, ref="v1"):
        return dict(status="success", historical=True, result_ref=ref, field="content",
                    offset=start, content="x" * 100)

    for turn in range(1, 51):
        ctx.turn = turn
        prior = page(100 * (turn - 1))
        message = LLMMessage(role="tool", name="read_tool_result", tool_call_id=str(turn),
                             content=json.dumps(prior))
        read_progress.acknowledge(state, [message])
        # This page has since left the prompt. Recovering it once must be allowed.
        ctx.delivered_reads = ()
        if revisit == "cache":
            record = {"name": "read_file", "result": {
                "result_ref": "v1", "repeat_count": 2, "already_in_context": False,
                "first_page_visible": False, "status": "success"}}
        else:
            offset = turn * 100 if revisit == "new_page" else (turn - 1) * 100
            ref = "v2" if revisit == "new_revision" else "v1"
            record = {"name": "read_tool_result", "result": page(offset, ref)}
        ctx.tool_call_records = [record]
        assert read_progress.read_counts(state, [record], ()) == (1, 0)
        await revision_progress.observe(ctx)
        if turn == 12:
            assert not work_progress.revision_report(state)["refocused"]
        if "_loop_terminal" in state.hook_state:
            break
    report = work_progress.revision_report(state)
    assert target.read_bytes() == original
    if revisit.startswith("new_"):
        assert not report["refocused"] and "_loop_terminal" not in state.hook_state
        assert report["read_rounds_since_change"] == 50
    else:
        assert report["refocused"] and report["mostly_repeated_rounds"] >= 6
        assert state.hook_state["_loop_terminal"]["status"] == "failed"
        reviews = _events(state, "revision_progress_review")
        assert reviews[-1]["turn"] - reviews[-2]["turn"] > 12
