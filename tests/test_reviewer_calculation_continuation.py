import json

import pytest

from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.context_view import get
from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse, framework_notice, framework_notice_body
from core.loop_hooks import place_background_snapshots
from core.state import State
from core.workspace_runtime import RESEARCH_VIEW_SLOT


def test_project_view_sits_before_complete_tool_exchange_and_active_reminder():
    # Preserve the whole multi-tool exchange and the genuine later caller instruction.
    calls = [{"id": x, "type": "function", "function": {"name": "execute_python", "arguments": "{}"}} for x in ("a", "b")]
    assistant = LLMMessage(role="assistant", tool_calls=calls)
    results = [LLMMessage(role="tool", tool_call_id=c["id"], name="execute_python", content="observed") for c in calls]
    background = framework_notice("earlier project assessment")
    background.context_slot = RESEARCH_VIEW_SLOT
    active = framework_notice("address the completed calculation")
    original = [assistant, *results, active, background]
    assert place_background_snapshots([], original) == [background, assistant, *results, active]
    assert original[-1] is background
    caller = LLMMessage(role="user", content="Use different input data next time.")
    assert place_background_snapshots([], [*original, caller])[-1] is caller
    assert place_background_snapshots([], [assistant, results[0], background])[-1] is background


class Recalculate:
    def __init__(self, run_count=12):
        self.run_count = run_count
        self.requests = []

    async def chat(self, messages, **kwargs):
        self.requests.append(list(messages))
        n = len(self.requests)
        if n > self.run_count:
            return LLMResponse(content="Observed the independent trials.", finish_reason="stop", tool_calls=[], usage={})
        call = {"id": f"trial-{n}", "type": "function", "function": {"name": "execute_python",
                "arguments": json.dumps({"code": "print(compute_statistics())"})}}
        return LLMResponse(content="", tool_calls=[call], finish_reason="tool_calls", usage={})


@pytest.mark.asyncio
@pytest.mark.parametrize("distinct", [True, False])
async def test_real_loop_retains_repetition_without_losing_distinct_trials(tmp_path, monkeypatch, distinct):
    from core import tool_registry
    bootstrap()
    state = State.new("_reviewer", tmp_path / "runs", project_id="project")
    state.hook_state["node_inputs"] = {"task": "Check the population denominator of the paired estimate."}
    harness = NodeHarness(node_type="_reviewer", system_prompt="Study reviewer", tools=["execute_python"], max_turns=20,
                          loop_hooks=[] if distinct else ["reviewer_critique_lands"])
    runs = []
    async def compute(name, actual, **args):
        runs.append(args)
        return {"status": "success", "returncode": 0, "stdout_tail": f"observed pairs: {len(runs) if distinct else 7}",
                "stderr_tail": "", "environment": {"runtime_ref": "python:fixture"}}
    monkeypatch.setattr(tool_registry, "execute", compute)
    provider = Recalculate()
    result = await run_loop(harness, state, [LLMMessage(role="user", content="Assess the estimate.")], provider)
    notices = [framework_notice_body(m) for request in provider.requests for m in request if m.context_slot == "progress_warning"]
    if distinct:
        assert result.status == "completed" and len(runs) == 12
        assert not notices and "interrupted_calculation_receipt" not in state.hook_state
        return
    assert result.terminal_cause == "progress_circuit_break" and 2 < len(runs) < 12
    assert "submit_scientific_review" in notices[0] and "read_tool_result" in notices[0]
    # Only the same run's completed, byte-bound tool output supports this partial record.
    critiques = state.list_artifacts("review_critique", own_only=True)
    assert len(critiques) == 1
    record = state.read_artifact(critiques[0]["id"])
    body = json.loads(record["content"])
    fact = body["interrupted_check"]["calculation"]
    assert body["verdict"] is None and not body["concerns"] and record["metadata"]["review_incomplete"]
    assert body["unverified_checks"] and "population denominator" in body["interrupted_check"]["assigned_question_excerpt"]
    assert "observed pairs: 7" in get(state).read_result(fact["result_ref"])["content"]
    assert fact["tool_call_id"] == f"trial-{result.turns}"
    assert fact["stdout_excerpt"] == "observed pairs: 7"


@pytest.mark.asyncio
async def test_reviewer_can_follow_receipt_and_submit_before_more_reruns(tmp_path, monkeypatch):
    from core import tool_registry
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject

    author = _bound_author(tmp_path)
    subject = _subject(author, "scoped_subject")
    state = _reviewer(author)
    state.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    bootstrap()
    execute = tool_registry.execute
    calls = []

    async def dispatch(name, actual, **kwargs):
        calls.append(name)
        if name == "execute_python":
            return {"status": "success", "returncode": 0, "stdout_tail": "observed pairs: 7", "stderr_tail": ""}
        return await execute(name, actual, **kwargs)

    class SubmitScope(Recalculate):
        async def chat(self, messages, **kwargs):
            if len(self.requests) == 2:
                notice = next(framework_notice_body(m) for m in messages if m.context_slot == "progress_warning")
                assert "read_tool_result" in notice and "submit_scientific_review" in notice
                self.requests.append(list(messages))
                review = {"summary": "Seven pairs were reported by this check.",
                          "review_scope": "Reported pair count.", "unverified_checks": ["Whether pairs are independent."]}
                call = {"id": "opinion", "type": "function", "function": {
                    "name": "submit_scientific_review", "arguments": json.dumps({"review": review})}}
                return LLMResponse(content="", tool_calls=[call], finish_reason="tool_calls", usage={})
            return await super().chat(messages, **kwargs)

    monkeypatch.setattr(tool_registry, "execute", dispatch)
    harness = NodeHarness(node_type="_reviewer", system_prompt="Study reviewer",
                          tools=["execute_python", "read_tool_result", "submit_scientific_review"],
                          max_turns=20, loop_hooks=["reviewer_critique_lands"])
    result = await run_loop(harness, state, [LLMMessage(role="user", content="Assess the paired estimate.")], SubmitScope(2))
    assert result.status == "completed" and calls == ["execute_python", "execute_python", "submit_scientific_review"]
    critiques = state.list_artifacts("review_critique", own_only=True)
    assert len(critiques) == 1
    body = json.loads(state.read_artifact(critiques[0]["id"])["content"])
    assert body["review_subject"]["artifact_id"] == subject["id"]
    assert body["review_scope"] == "Reported pair count." and body["verdict"] is None
    assert body["unverified_checks"] == ["Whether pairs are independent."]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["submitted", "deadline", "no_output", "different_head", "draft_only", "draft_verdict", "failed_calculation"])
async def test_budgeted_reviewer_closeout_uses_only_its_checked_subject(tmp_path, monkeypatch, outcome):
    from datetime import datetime, timedelta, timezone
    from core import tool_registry
    from core.executor import execute_node
    from core.research_deadline import ResearchTimeExpired, expired_node_result
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.tests.test_rebuttable_review import _subject

    bootstrap()
    author = _bound_author(tmp_path)
    aid = _subject(author, "original_paper")["id"]
    original = author.read_artifact(aid)
    now = datetime.now(timezone.utc)
    budget = {k: (now + timedelta(seconds=secs)).isoformat() for k, secs in
              (("accepted_at", -100), ("closeout_at", 40), ("deadline_at", 80))}
    author.research_deadline = budget
    inputs = {"source_node_type": "writing", "artifact_id": aid}
    harness = NodeHarness(node_type="_reviewer", system_prompt="Review this paper.",
                          tools=["execute_python", "compose_review_critique", "submit_scientific_review"],
                          max_turns=100, loop_hooks=["reviewer_critique_lands"])
    execute = tool_registry.execute
    actual = []
    notices = []
    async def dispatch(name, state, **kwargs):
        if name == "execute_python":
            if outcome == "failed_calculation":
                return {"status": "error", "returncode": 1, "stdout_tail": "unconfirmed result"}
            return {"status": "success", "returncode": 0, "stdout_tail": "observed pairs: 7", "stderr_tail": ""}
        return await execute(name, state, **kwargs)

    if outcome == "submitted":
        # The reviewer starts well before closeout. Its next turn has just enough time to submit.
        monkeypatch.setattr("nodes._reviewer.deadline.remaining", lambda state: 30 if notices else 200)

    class Review:
        model = "test"
        async def chat(self, messages, **kwargs):
            notices.append(any("shared wall-clock cutoff" in (m.content or "") for m in messages))
            if outcome == "no_output":
                raise ResearchTimeExpired()
            if len(notices) == 1 and outcome == "draft_only":
                call = {"id": "draft", "type": "function", "function": {"name": "compose_review_critique",
                        "arguments": json.dumps({"action": "add_concern", "severity": "major", "title": "Denominator",
                            "description": "The counts use different experimental units."})}}
            elif len(notices) == 1 and outcome == "draft_verdict":
                call = {"id": "decision", "type": "function", "function": {"name": "compose_review_critique",
                        "arguments": json.dumps({"action": "set_verdict", "verdict": "approve", "confidence": 0.7,
                            "summary": "Provisional interpretation pending the independence check."})}}
            elif len(notices) == 1:
                call = {"id": "measure", "type": "function", "function": {"name": "execute_python",
                        "arguments": json.dumps({"code": "print(7)"})}}
            elif outcome == "submitted":
                call = {"id": "review", "type": "function", "function": {"name": "submit_scientific_review",
                        "arguments": json.dumps({"review": {"summary": "Seven pairs were observed.",
                            "review_scope": "Existing reported pair count.", "unverified_checks": ["Independence."]}})}}
            else:
                if outcome == "different_head":
                    author.save_artifact("manuscript", "original_paper", "Later different data")
                raise ResearchTimeExpired()
            return LLMResponse(content="", tool_calls=[call], finish_reason="tool_calls", usage={})

    monkeypatch.setattr(tool_registry, "execute", dispatch)
    result = await execute_node("_reviewer", state_dir=author.root.parent,
        project_id=author.project_id, parent_state=author, node_inputs=inputs, research_deadline=budget,
        harness_override=harness, llm=Review(), depth=1, on_state_ready=actual.append)
    state = actual[0]
    reviews = state.list_artifacts("review_critique", own_only=True)
    if outcome == "submitted":
        assert notices == [False, True]
    else:
        assert notices and notices[0]
    if outcome in {"no_output", "failed_calculation"}:
        assert result["status"] == "incomplete" and not reviews
        return
    assert len(reviews) == 1, result
    rec = state.read_artifact(reviews[0]["id"])
    body = json.loads(rec["content"])
    if outcome == "submitted":
        assert body["summary"] == "Seven pairs were observed." and not body.get("review_incomplete")
    else:
        assert result["status"] == "incomplete" and body["review_incomplete"] and body["verdict"] is None
        assert body["review_subject"]["content_hash"] == original["content_hash"]
        assert body["review_subject"]["version"] == original["version"]
        if outcome == "draft_only":
            assert body["concerns"][0]["title"] == "Denominator" and not body.get("completed_calculations")
        elif outcome == "draft_verdict":
            assert body["unsubmitted_reviewer_position"]["verdict"] == "approve"
            assert rec["metadata"]["verdict"] is None and body["recommended_action"] is None
        else:
            assert body["completed_calculations"][0]["stdout_excerpt"] == "observed pairs: 7"
            assert body["completed_calculations"][0]["tool_call_id"] == "measure"
    await expired_node_result(state, harness, [])
    again = state.read_artifact(reviews[0]["id"])
    assert again["version"] == rec["version"] and len(state.list_artifacts("review_critique", own_only=True)) == 1
