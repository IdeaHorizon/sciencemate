"""Child recovery at an interrupted model call must preserve completed work."""
import json
import subprocess

import httpx
import pytest

from core import tool_registry
from core.bootstrap import bootstrap
from core.cancellation import current_state
from core.harness import NodeHarness
from core.llm import LLMResponse
from core.state import State
from shared.tools import run_node


@pytest.mark.asyncio
@pytest.mark.parametrize(("node", "error", "repeated"), [
    ("analysis", httpx.RemoteProtocolError, False),
    ("analysis", httpx.ReadTimeout, True),
    ("experiment", httpx.ReadError, False),
])
async def test_child_continues_after_partial_stream_without_repeating_work(tmp_path, monkeypatch, node, error, repeated):
    bootstrap()
    monkeypatch.setattr(run_node, "_INFRA_RETRY_MAX", 2)
    project = tmp_path / "work"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(["git", "-C", str(project), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                    "commit", "-qm", "Initial", "--allow-empty"], check=True)
    parent = State.new("_orchestrator", tmp_path / "runs", project_id="weather",
                       session_id="forecast", project_worktree=project)
    seen, jobs = [], []
    if node == "experiment":
        async def submit(state, **kwargs):
            jobs.append(kwargs["command"])
            return {"state": "succeeded", "exit_code": 0, "job_id": "existing-job"}

        monkeypatch.setitem(tool_registry._REGISTRY.executors, "submit_job", submit)
        name, args = "submit_job", {"command": "echo measurement", "job_name": "sample"}
    else:
        name, args = "write_file", {"path": "plan/lag.csv", "content": "lag,value\n90,12\n"}

    class Provider:
        model = "scripted-local"

        async def chat(self, messages, **kwargs):
            seen.append(current_state().run_id)
            if len(seen) == 1:
                return LLMResponse("", [{"id": "save", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(args)}}],
                    "tool_calls", {"total_tokens": 17})
            if len(seen) == 2:
                if node == "analysis":
                    assert (project / "plan/lag.csv").read_text() == args["content"]
                else:
                    assert jobs == ["echo measurement"]
                raise error("stream ended mid-response")
            assert len(seen) == 3
            assert any(m.role == "tool" and m.tool_call_id == "save" for m in messages)
            if repeated:
                raise error("second disconnect")
            return LLMResponse("Saved the lag estimate.", [], "stop", {"total_tokens": 13})

    result = await run_node._execute_with_infra_retry(parent, node, dict(
        node_type=node, state_dir=parent.root.parent, parent_state=parent, project_id=parent.project_id,
        parent_dispatch_id="original", depth=1, llm=Provider(), node_inputs={"task": "Save one lag estimate."},
        harness_override=NodeHarness(node_type=node, system_prompt="Test", tools=[name],
                                     max_turns=5, kb_query="_disable", required_outputs=[])))
    assert len(seen) == 3, result.get("failure_category")
    assert set(seen) == {result["run_id"]}
    assert parent.tool_calls_made == 1
    assert parent.tokens_used == (17 if repeated else 30)
    if repeated:
        assert result["failure_category"] == "provider_unavailable"
    else:
        assert result.get("failure_category") != "provider_unavailable"
    log = parent.root.parent / seen[0] / "transcript.jsonl"
    calls = [row for row in map(json.loads, log.read_text().splitlines()) if row["event"] == "tool_call"]
    assert [c["name"] for c in calls] == [name]
    if node == "experiment":
        assert jobs == ["echo measurement"]


def test_generation_recovery_checks_dispatch_and_scope(tmp_path):
    parent = State.new("_orchestrator", tmp_path, project_id="weather", session_id="forecast")
    child = tmp_path / "original-child"
    child.mkdir()
    summary = {"run_id": child.name, "failure_category": "provider_unavailable",
               "error_type": "RemoteProtocolError", "has_checkpoint": True,
               "interrupted_model_request": {"run_id": child.name, "turn": 25}}
    saved = {"run_id": child.name, "node_type": "analysis", "project_id": parent.project_id,
             "session_id": parent.session_id, "settled_parent_dispatch_id": "first",
             "turn": 24, "messages": [{"role": "tool", "content": "saved"}]}
    execution = {"resume_run_id": child.name, "parent_dispatch_id": "first"}
    path = child / "messages_checkpoint.json"

    def eligible(**changes):
        return run_node._resumable_generation(parent, "analysis", execution, {**summary, **changes})

    for change in ({"settled_parent_dispatch_id": "second"}, {"settled_parent_dispatch_id": None}, {"project_id": "other"},
                   {"session_id": "other"}, {"node_type": "experiment"}, {"turn": 22},
                   {"child_dispatches": {"job": "inflight"}}, {"tool_dispatch": "unfinished"},
                   {"tool_dispatches": {"call": 1}}, {"messages": []}):
        path.write_text(json.dumps({**saved, **change}))
        assert not eligible()
    path.write_text(json.dumps(saved))
    assert eligible()
    assert not eligible(interrupted_model_request=None)
    assert not eligible(interrupted_model_request={"run_id": "elsewhere", "turn": 25})
    assert not eligible(error_type="ValueError")


def test_interrupted_generation_without_dispatch_receipt_cannot_repeat_a_job(tmp_path):
    from core.agent_loop import _persist_messages_checkpoint
    from core.llm import LLMMessage

    state = State.new("experiment", tmp_path, parent_dispatch_id="original")
    messages = [LLMMessage(role="assistant", content="", tool_calls=[{
        "id": "unfinished-job", "type": "function",
        "function": {"name": "submit_job", "arguments": "{}"},
    }])]
    _persist_messages_checkpoint(state, messages, turn=24)
    path = state.root / "messages_checkpoint.json"
    assert "settled_parent_dispatch_id" not in json.loads(path.read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize(("limits", "partial"), [((3, 9, 10), ""), ((9, 11, 17), ""), ((3, 9, 10), "part of a proof")])
async def test_delegated_truncation_survives_actual_interleaved_tool_turns(tmp_path, monkeypatch, limits, partial):
    """Two derivation runs hit the limit with other calls in between. Neither delivered a proof."""
    import core.agent_loop as loop

    bootstrap()
    monkeypatch.setattr(loop, "_TRUNCATION_RETRIES", 2)
    monkeypatch.setattr(run_node, "_INFRA_RETRY_MAX", 2)
    parent = State.new("_orchestrator", tmp_path / "runs", project_id="gap", session_id="paper")
    seen, effects = [], []

    async def observe(state, **kwargs):
        effects.append(kwargs["path"])
        return {"status": "success"}

    monkeypatch.setitem(tool_registry._REGISTRY.executors, "list_files", observe)

    class Provider:
        model = "recorded-boundaries"

        async def chat(self, messages, **kwargs):
            seen.append(current_state().run_id)
            turn = len(seen)
            if turn in limits or turn > limits[-1]:
                return LLMResponse(partial, [], "length", {"completion_tokens": 16384 if turn == limits[0] else 32768})
            return LLMResponse("", [{"id": f"t{turn}", "type": "function", "function": {
                "name": "list_files", "arguments": json.dumps({"path": f"sample-{turn}"})}}],
                "tool_calls", {"total_tokens": 17})

    node = "derivation"
    result = await run_node._execute_with_infra_retry(parent, node, dict(
        node_type=node, state_dir=parent.root.parent, parent_state=parent, project_id=parent.project_id,
        parent_dispatch_id="original", depth=1, llm=Provider(), node_inputs={"task": "Prove or refute the claim."},
        harness_override=NodeHarness(node_type=node, system_prompt="Test", tools=["list_files"],
                                     max_turns=20, kb_query="_disable", required_outputs=[])))
    assert result["status"] == "incomplete"
    assert result["loop_terminal"] == {"kind": "failure", "cause": "output_limit"}
    assert result["failure_category"] == "output_limit"
    assert result["failure_subcategory"] == ("partial_output_truncation" if partial else "zero_output_truncation")
    assert seen == [result["run_id"]] * limits[-1]
    assert effects == [f"sample-{turn}" for turn in range(1, limits[-1]) if turn not in limits]
