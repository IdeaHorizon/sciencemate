"""Native delegation mechanics only; production node acceptance is separate."""
import json
import subprocess

import pytest

from core.bootstrap import bootstrap
from core.state import State
from core.delegation_inputs import resolve

bootstrap()


def parent(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(["git", "-C", str(project), "-c", "user.name=Native QA", "-c",
                    "user.email=qa@example.invalid", "commit", "--allow-empty", "-qm", "initial"], check=True)
    state = State.new("_orchestrator", tmp_path / "runs", project_id="short-inputs",
                      session_id="actual-session", project_worktree=project)
    state.hook_state["_callable_nodes"] = ["*"]
    return state


@pytest.fixture
def execution(monkeypatch, tmp_path):
    calls = []

    async def execute(**kwargs):
        calls.append(kwargs)
        owner = kwargs["parent_state"]
        child = State.new(kwargs["node_type"], kwargs["state_dir"], project_id=owner.project_id,
                          session_id=owner.session_id, project_worktree=owner.project_worktree)
        if kwargs.get("on_state_ready"):
            kwargs["on_state_ready"](child)
        child.append_transcript("run_start", node_type=child.node_type, session_id=owner.session_id,
            parent_run_id=owner.run_id, parent_dispatch_id=kwargs.get("parent_dispatch_id"))
        result = {"run_id": child.run_id, "node_type": kwargs["node_type"], "status": "completed",
                  "turns": 1, "tokens_used": 0, "artifacts": [], "state_dir": str(child.root),
                  "final_text_preview": "Native test executor returned; no scientific claim"}
        child.write_summary(result)
        child.append_transcript("run_end", status="completed")
        return result

    monkeypatch.setattr("core.executor.execute_node", execute)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("node", ["literature", "analysis", "data", "derivation",
                                 "observation", "experiment", "postprocess", "writing"])
async def test_each_research_node_accepts_plain_task_without_registration_or_parameter_copy(tmp_path, execution, node):
    from shared.tools.run_node import _run_node_tool
    state = parent(tmp_path)
    result = await _run_node_tool(state, node_type=node,
        task="Inspect the existing project input and return the requested factual result.")
    assert result["status"] == "success", result
    assert len(execution) == 1
    assert execution[0]["node_inputs"]["task"].startswith("Inspect the existing")
    assert execution[0]["task_instance_uuid"] is None


@pytest.mark.parametrize("suffix,raw", [
    ("json", '{"configuration":{"rows":[1,2,3],"note":"原始数据"},"precision":12}'),
    ("yaml", 'configuration:\n  rows: [1, 2, 3]\n  note: 原始数据\nprecision: 12\n'),
])
def test_existing_structured_file_is_read_by_host_without_reencoding(tmp_path, suffix, raw):
    state = parent(tmp_path)
    path = state.project_worktree / ("supplied." + suffix)
    path.write_text(raw)
    values, observed, error = resolve(state, {"extra": "preserved"}, task="Use the supplied settings",
                                       inputs_file=path.name)
    assert error is None and values["configuration"]["rows"] == [1, 2, 3]
    assert values["configuration"]["note"] == "原始数据" and values["precision"] == 12
    assert values["extra"] == "preserved" and values["task"] == "Use the supplied settings"
    assert observed["bytes"] == len(raw.encode()) and path.read_text() == raw


@pytest.mark.parametrize("raw", ['{"incomplete":', '[1,2]', 'broken: [ yaml'])
def test_unreadable_inputs_never_become_an_empty_success(tmp_path, raw):
    state = parent(tmp_path)
    path = state.project_worktree / "supplied.yaml"
    path.write_text(raw)
    values, _, error = resolve(state, None, inputs_file=path.name)
    assert values is None and error["status"] == "error" and not error["child_started"]


def test_explicit_conflict_and_sensitive_file_are_not_silently_selected(tmp_path):
    state = parent(tmp_path)
    (state.project_worktree / "inputs.json").write_text('{"value":1}')
    values, _, error = resolve(state, {"value": 2}, inputs_file="inputs.json")
    assert values is None and error["conflicting_fields"] == ["value"]
    (state.project_worktree / ".env").write_text('SECRET=never-delegate')
    values, _, error = resolve(state, None, inputs_file=".env")
    assert values is None and error["status"] == "error"
    assert "never-delegate" not in json.dumps(error)


@pytest.mark.asyncio
async def test_shared_project_background_hint_executes_once_without_a_resend(tmp_path, execution):
    from shared.tools.run_node import _run_node_tool
    state = parent(tmp_path)
    result = await _run_node_tool(state, node_type="data", task="Read the existing data only", background=True)
    assert result["status"] == "success", result
    assert len(execution) == 1 and execution[0]["node_inputs"]["task"] == "Read the existing data only"
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    assert any(row["event"] == "run_node_scheduling_normalized" for row in events)


@pytest.mark.asyncio
async def test_recorded_dispatch_is_collected_before_rereading_later_changed_file(tmp_path, monkeypatch):
    from shared.tools import run_node
    state = parent(tmp_path)
    state._recovering_child_call = "original-provider-call"
    record = {"call_id": "original-provider-call", "node_type": "data", "slot": None,
              "requested_input_source": {"node_inputs": None, "task": "Use original inputs",
                                         "node_inputs_file": "deleted.json"},
              "execution": {"node_inputs": {"task": "Use original inputs", "actual": [1, 2]}}}
    monkeypatch.setattr("core.child_dispatch.checkpoint", lambda _: {"child_dispatches": {"original": record}})

    async def collect(owner, saved):
        assert owner is state and saved is record
        return {"status": "success", "original_actual_inputs": saved["execution"]["node_inputs"]}

    monkeypatch.setattr(run_node, "_resume_child_dispatch", collect)
    result = await run_node._run_node_tool(state, node_type="data", task="Use original inputs",
                                           node_inputs_file="deleted.json")
    assert result["status"] == "success" and result["original_actual_inputs"]["actual"] == [1, 2]


@pytest.mark.asyncio
async def test_public_continuation_reaches_original_checkpoint_with_only_a_small_delta(tmp_path, monkeypatch):
    from core.agent_loop import _persist_messages_checkpoint
    from core.llm import LLMMessage
    from shared.tools.run_node import _run_node_tool
    state = parent(tmp_path)
    child = State.new("data", state.root.parent, project_id=state.project_id,
                      session_id=state.session_id, project_worktree=state.project_worktree)
    original = {"spec": "Inspect the supplied original data", "settings": {"rows": list(range(1000))}}
    child.hook_state["node_inputs"] = original
    child.append_transcript("run_start", node_type="data")
    _persist_messages_checkpoint(child, [LLMMessage(role="user", content="Original actual task")], turn=2)
    seen = {}

    async def capture(harness, resumed, messages, llm):
        seen.update(inputs=resumed.hook_state["node_inputs"], run_id=resumed.run_id)
        raise RuntimeError("Native continuation captured before model")

    monkeypatch.setattr("core.executor.run_loop", capture)
    try:
        await _run_node_tool(state, node_type="data", resume_run_id=child.run_id,
            node_inputs={"revision_note": "Include the input size"})
    except RuntimeError as exc:
        assert "continuation captured" in str(exc)
    assert seen["run_id"] == child.run_id
    assert seen["inputs"] == {**original, "revision_note": "Include the input size"}


@pytest.mark.asyncio
async def test_file_inputs_survive_lost_return_and_source_deletion_through_actual_dispatch_checkpoint(tmp_path, execution):
    from core.agent_loop import _persist_messages_checkpoint
    from core.llm import LLMMessage
    from shared.tools.run_node import _run_node_tool
    state = parent(tmp_path)
    payload = {"settings": {"rows": list(range(3000)), "note": "Actual supplied input bytes"}}
    path = state.project_worktree / "supplied.json"
    path.write_text(json.dumps(payload))
    arguments = {"node_type": "data", "task": "Inspect the supplied settings", "node_inputs_file": path.name}
    call_id = "actual-file-delegation-call"
    state.hook_state["_current_tool_call_id_being_executed"] = call_id
    _persist_messages_checkpoint(state, [LLMMessage(role="assistant", content="", tool_calls=[{
        "id": call_id, "type": "function", "function": {"name": "run_node", "arguments": json.dumps(arguments)}}])], turn=1)
    original = await _run_node_tool(state, **arguments)
    assert original["status"] == "success" and len(execution) == 1
    assert execution[0]["node_inputs"]["settings"] == payload["settings"]
    path.unlink()
    reopened = State.reopen("_orchestrator", state.root.parent, state.run_id,
        project_id=state.project_id, session_id=state.session_id, project_worktree=state.project_worktree)
    reopened._recovering_child_call = call_id
    recovered = await _run_node_tool(reopened, **arguments)
    assert recovered["status"] == "success" and len(execution) == 1
    assert recovered["child_run_id"] == original["child_run_id"]


@pytest.mark.asyncio
async def test_batch_delivers_each_verification_brief_to_its_own_child(tmp_path, execution):
    from shared.tools.run_node import _run_nodes_parallel
    jobs = [
        {"node_type": "literature", "task": "Read the paper", "verification_depth": "Check primary sources"},
        {"node_type": "derivation", "task": "Prove the implication", "verification_depth": "Check the limit"},
        {"node_type": "experiment", "task": "Calibrate", "verification_depth": "Compare against the reference"},
        {"node_type": "analysis", "task": "Interpret the evidence"},
    ]
    before = json.dumps(jobs)
    result = await _run_nodes_parallel(parent(tmp_path), jobs=jobs)
    assert result["successes"] == len(jobs), result
    assert json.dumps(jobs) == before
    assert len(execution) == len(jobs)
    for request, actual in zip(jobs, execution):
        assert actual["node_type"] == request["node_type"]
        assert actual["node_inputs"]["task"] == request["task"]
        assert actual["node_inputs"].get("verification_depth") == request.get("verification_depth")


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.asyncio
async def test_conflicting_verification_does_not_silently_overwrite_the_child(tmp_path, execution, batch):
    from shared.tools.run_node import _run_node_tool, _run_nodes_parallel
    state = parent(tmp_path)
    args = dict(node_type="analysis", task="Compare", verification_depth="inspect a sample",
                node_inputs={"verification_depth": "full reproduction"})
    if batch:
        result = (await _run_nodes_parallel(state, jobs=[args]))["results"][0]
    else:
        result = await _run_node_tool(state, **args)
    assert result["error_code"] == "node_inputs_conflict"
    assert result["conflicting_fields"] == ["verification_depth"]
    assert not execution


def test_same_work_and_verification_fields_in_both_dispatch_schemas():
    from core.tool_registry import get_tool, to_openai_schema
    def props(name):
        return to_openai_schema(get_tool(name))["function"]["parameters"]["properties"]
    single = props("run_node")
    batch = props("run_nodes_parallel")["jobs"]["items"]["properties"]
    for key in ("node_type", "task", "verification_depth"):
        assert single[key] == batch[key]
    assert (single["node_inputs"]["properties"]["revision_items"]
            == batch["node_inputs"]["properties"]["revision_items"])
