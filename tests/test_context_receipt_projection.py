import json

import pytest

from core import context_lifecycle as lifecycle
from core import summarizer as sm
from core.context_view import ContextView
from core.harness import NodeHarness, SummarizerConfig
from core.llm import LLMMessage, framework_notice
from core.state import State


def exchange(identifier, name, arguments, receipt):
    fn = {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}
    return [LLMMessage(role="assistant", tool_calls=[{"id": identifier, "type": "function", "function": fn}]),
            LLMMessage(role="tool", name=name, tool_call_id=identifier, content=json.dumps(receipt, ensure_ascii=False))]


def test_echo_projection_is_reversible_and_preserves_science_and_unconfirmed_actions():
    prior = LLMMessage(role="user", origin="delegation", content="Plan the original study")
    active = LLMMessage(role="user", origin="delegation", content="Challenge the earlier decision")
    answer = "The finding may depend on the sampling assumption. " * 15
    decision = {"action": "reconsider", "argument": answer}
    scratch = exchange("a", "write_scratchpad", {"content": " " + answer},
                       {"status": "success", "board": answer.strip(), "revision": 3})
    registration = exchange("b", "report_scientific_assessment", {"direction_choice": decision}, {
        "status": "success", "direction_choice": decision, "evidence_observations": [answer]})
    failures = exchange("c", "write_scratchpad", {"content": answer}, {"status": "error", "board": answer})
    mismatched = exchange("d", "report_scientific_assessment", {"direction_choice": decision},
                          {"status": "success", "direction_choice": {**decision, "flag": True}})
    source = exchange("e", "read_file", {"content": answer}, {"status": "success", "board": answer})
    pending = exchange("f", "submit_job", {"content": answer}, {})[0]
    active_write = exchange("g", "write_scratchpad", {"content": answer},
                            {"status": "success", "board": answer.strip()})
    messages = [prior, *scratch, *registration, *failures, *mismatched, *source, active, *active_write, pending]
    candidate = lifecycle._project_duplicate_work_receipts(messages)
    for i, message in enumerate(messages):
        if i not in (2, 4):
            assert candidate[i] is message
    assert json.loads(candidate[2].content) == {
        "status": "success", "board": {"exact_copy_of_preceding_call_argument": "content.strip()"}, "revision": 3}
    assert json.loads(candidate[4].content) == {
        "status": "success", "direction_choice": {"exact_copy_of_preceding_call_argument": "direction_choice"},
        "evidence_observations": [answer]}
    # All prior scientific claims remain verbatim in the same adjacent tool call.
    assert json.loads(candidate[1].tool_calls[0]["function"]["arguments"])["content"].strip() == answer.strip()
    assert json.loads(candidate[3].tool_calls[0]["function"]["arguments"])["direction_choice"] == decision
    assert lifecycle._project_duplicate_work_receipts([prior, *scratch]) is None
    orphan = exchange("h", "write_scratchpad", {"content": answer}, {"status": "success", "board": answer.strip()})
    orphan[1].tool_call_id = "missing"
    assert lifecycle._project_duplicate_work_receipts([prior, *orphan, active]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("room", [True, False])
async def test_real_compactor_requires_complete_request_headroom_and_durable_history(tmp_path, monkeypatch, room):
    state = State.new(node_type="analysis", base_dir=tmp_path)
    harness = NodeHarness(node_type="analysis", max_context_tokens=90000,
                          summarizer=SummarizerConfig(strategy="llm", target_tokens=550))
    original = LLMMessage(role="user", origin="delegation", content="Do not resample.")
    followup = LLMMessage(role="user", origin="delegation", content="Check the source data.")
    note = "This early scientific decision was later rejected. " * 550
    board = exchange("board", "write_scratchpad", {"content": note}, {"status": "success", "board": note.strip()})
    science = exchange("reader", "read_file", {"path": "evidence.dat"}, {})
    science[-1].content = "Critical counterexample: " + "original first and last values " * 210
    snapshot = framework_notice("Current scientific state and its original checksum")
    snapshot.context_slot = "current_analysis_inputs"
    pending = exchange("unconfirmed", "submit_job", {}, {})[0]
    messages = [LLMMessage(role="system", content="Research charter"), original, *board, followup, *science,
                snapshot, pending]
    estimate = sm.estimate_tokens(lifecycle._project_duplicate_work_receipts(messages))
    target = estimate + (1400 if room else 550)
    monkeypatch.setattr(lifecycle, "target_tokens", lambda *a, **kw: target)

    calls = []
    async def summary(ctx):
        calls.append(ctx)
        return ctx.messages
    monkeypatch.setattr(sm, "get_summarizer_for", lambda harness: summary)
    candidate = await lifecycle.compact(harness, state, messages, object(), 8, sm.estimate_tokens(messages))
    result = state.hook_state["_context_compaction"]
    if not room:
        assert calls and result["strategy"] != "receipt_echoes"
        return
    assert not calls and result["strategy"] == "receipt_echoes" and result["target_met"]
    assert sm.estimate_tokens(candidate) + 550 <= target
    for message in (original, followup, *science, snapshot, pending, board[0]):
        assert message in candidate
    reader = ContextView(state)
    text, offset = "", 0
    while True:
        page = reader.read_result(result["history_ref"], offset=offset)
        text += page["content"]
        if not page["truncated"]:
            break
        offset = page["next_offset"]
    restored = json.loads(text)
    receipt = next(row for row in restored if row.get("tool_call_id") == "board")
    assert json.loads(receipt["content"])["board"] == note.strip()
