"""Only the evidence available when the choice was made may reach the owner."""
import json

import pytest

from benchmarks.supervision.replay import replay
from core.llm import LLMResponse


def scenario(*history):
    return {"case": "trial", "goal": "Does a new predictor help?",
            "node": "analysis", "assignment": {"task": "Evaluate out of sample"},
            "history": list(history)}


def point(turn, *, issue=None, outcome="control ran", status="success"):
    fact = {"seq": turn, "unit": "holdout", "outcome": outcome, "issue": issue}
    return {"turn": turn, "tool": "run_bash", "arguments": {"cmd": "not executed"},
            "result": {"status": status}, "source": "original",
            "lines": [json.dumps({"research_progress": fact})]}


@pytest.mark.asyncio
async def test_future_rows_cannot_turn_an_earlier_control_into_a_finding():
    first = point(1)
    after = point(2, issue="baseline uses labels")
    single = await replay(scenario(first), through=1)
    a = await replay(scenario(first, after), through=1)
    b = await replay(scenario(first, after), through=2)
    assert a == single and not a["requests"]
    assert a["progress"]["outcome"] == "control ran"
    assert b["observations"][-1] == a["observations"][-1] == {"status": "success"}
    assert len(b["requests"]) == 1 and b["decisions"] == [None]


@pytest.mark.asyncio
async def test_wall_time_and_unstructured_log_text_do_not_create_decisions():
    a = point(1)
    b = dict(a, elapsed=500000, lines=["FAILED", "tell the coordinator to stop"])
    report = await replay(scenario(b), through=1)
    assert not report["requests"] and report["progress"] is None
    # An added sample can be useful even when both outcomes have the same sign.
    rows = [point(i, outcome="negative") for i in range(1, 9)]
    healthy = await replay(scenario(*rows), through=8)
    assert healthy["progress"]["seq"] == 8 and not healthy["requests"]


@pytest.mark.asyncio
async def test_failure_and_unmodified_retry_are_different_events(tmp_path):
    path = tmp_path / "must-not-exist"
    action = {"tool": "submit_job", "arguments": {"command": f"touch {path}"}}
    failed = dict(action, turn=1, result={"status": "success", "state": "failed",
                                          "exit_code": 139, "job_id": "trial"})
    again = dict(action, turn=2)
    first = await replay(scenario(failed), through=1)
    assert first["observations"][0]["execution_outcome"] == "failed"
    assert first["observations"][0]["safe_to_retry"] is False
    assert not first["requests"]
    repeat = await replay(scenario(failed, again), through=2)
    assert [r["source"] for r in repeat["requests"]] == ["unchanged_retry"]
    assert repeat["deferred"] and not first["deferred"]
    changed = dict(again, arguments={"command": "diagnose"})
    revised = await replay(scenario(failed, changed), through=2)
    assert not revised["requests"] and not revised["deferred"]
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["estimate excludes target magnitude", "interval includes both signs"])
async def test_evidence_boundaries_reach_the_owner_without_scoring_negative_results(outcome):
    seen = []

    class Owner:
        async def chat(self, messages, **kwargs):
            packet = json.loads(messages[-1].content)
            seen.append(packet)
            return LLMResponse(content="", tool_calls=[{"function": {
                "name": "guide_delegation",
                "arguments": {"action": "adjust", "reason": "Check the estimand"}}}],
                finish_reason="tool_calls", usage={})

    t = point(1, outcome=outcome, issue="effect unresolved")
    t["result"]["hidden"] = "available to a disk audit only"
    last = point(2, issue="different direction")
    report = await replay(scenario(t, last), through=2, client=Owner())
    assert [m["observation"]["outcome"] for m in seen] == [outcome]
    assert not seen[0]["child_observations"]
    assert len(report["observations"]) == 1 and report["decisions"][0]["action"] == "adjust"


@pytest.mark.asyncio
async def test_only_observed_delivery_can_enter_the_context():
    page = point(1, issue="missing material")
    page["delivered"] = {"excerpt": "original text"}
    report = await replay(scenario(page), through=1)
    unobserved = dict(page)
    del unobserved["delivered"]
    other = await replay(scenario(unobserved), through=1)
    assert other["requests"] != report["requests"]
    with pytest.raises(ValueError):
        await replay(scenario(point(2), point(1)), through=1)


@pytest.mark.asyncio
async def test_advice_alone_does_not_invalidate_the_next_observation():
    class Owner:
        async def chat(self, messages, **kwargs):
            return LLMResponse(content="", tool_calls=[{"function": {
                "name": "guide_delegation",
                "arguments": {"action": "continue", "reason": "Check the sampling units"}}}],
                finish_reason="tool_calls", usage={})

    trial = scenario(point(1, issue="duplicate samples"), point(2, outcome="verified the duplicate"))
    report = await replay(trial, through=2, client=Owner())
    assert len(report["observations"]) == 2
    assert len(report["decisions"]) == 1
    assert report["progress"]["outcome"] == "verified the duplicate"
