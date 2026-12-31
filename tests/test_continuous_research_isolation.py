"""Exercise the real dispatcher, restart and outer continuation loop."""

import pytest

import chat
from core import cancellation
from core import research_isolation as isolation
from core import tool_registry as tools
from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint, run_loop
from core.conversation_store import unresolved_tool_calls
from core.llm import LLMMessage
from core.state import State
from tests.test_continuous_research import _FakeLLM, call, done, execute, reset_policy  # noqa: F401
from tests.test_harness_owns_job_wait import ScriptedLLM, bootstrap, harness, reply, state_at

UNKNOWN = dict(status="unknown", outcome="unknown", do_not_resubmit=True, safe_to_retry=False)


@pytest.fixture
def study(tmp_path):
    bootstrap()
    state = state_at(tmp_path)
    state.hook_state.update(
        autonomy_mode="continuous_research", continuous_loop=True, continuous_phase="running"
    )
    cancellation.begin(state)
    return state


def request(resource="gpu", key="first"):
    return call("remote_exec", key, resource_id=resource, command="run_sweep").tool_calls[0]


def script(*calls):
    response = reply(content="执行研究")
    response.tool_calls = list(calls)
    response.finish_reason = "tool_calls"
    return response


def coordinator():
    result = harness()
    result.tools += ["remote_exec", "write_scratchpad", "write_file", "web_search"]
    return result


@pytest.mark.asyncio
async def test_isolation_applies_within_one_response_and_survives_compaction(study, monkeypatch):
    writes, probes = [], []

    async def emit(state, resource_id, command):
        writes.append(resource_id)
        return dict(UNKNOWN) if resource_id == "gpu" else dict(status="success")

    async def reconcile(args, *, state, tool_call_id):
        probes.append((args, tool_call_id))
        if len(probes) == 2:
            return {"result": {"status": "success", "original_confirmed": True}}

    monkeypatch.setitem(tools._REGISTRY.executors, "remote_exec", emit)
    monkeypatch.setattr(tools.get_tool("remote_exec"), "interrupted_recovery", reconcile)
    messages = [LLMMessage(role="user", content="先推导，再检验")]
    llm = ScriptedLLM(
        script(
            request(),
            request(key="dup"),
            call("write_scratchpad", "proof", content="局部展开至三阶").tool_calls[0],
        ),
        reply(content="已记录独立推导"),
    )
    first = await run_loop(coordinator(), study, messages, llm)
    assert writes == ["gpu"]
    assert first.tool_calls[1]["result"]["executed"] is False
    assert study.scratchpad == "局部展开至三阶"
    assert isolation.held_names(study) == {"first": "remote_exec"}
    original = study._tool_dispatches["first"]

    # Even an entire exchange evicted by the summarizer cannot clear the fence.
    messages[:] = [LLMMessage(role="user", content="继续")]
    _persist_messages_checkpoint(study, messages, turn=2)
    study._research_holds = {}
    study._tool_dispatches = {}
    messages, _ = load_messages_checkpoint(study)
    llm = ScriptedLLM(script(request(key="first")), reply(content="继续查证"))
    retry = await run_loop(coordinator(), study, messages, llm)
    assert writes == ["gpu"] and retry.tool_calls[0]["result"]["executed"] is False
    assert unresolved_tool_calls(messages) == {"first": "remote_exec"}
    assert study._tool_dispatches["first"] == original
    await run_loop(coordinator(), study, messages, ScriptedLLM(reply(content="已恢复")))
    assert not unresolved_tool_calls(messages) and not isolation.held_names(study)
    assert (
        writes == ["gpu"]
        and probes == [({"command": "run_sweep", "resource_id": "gpu"}, "first")] * 2
    )
    assert not isolation.blocked(study, "remote_exec", {"resource_id": "gpu"})


@pytest.mark.asyncio
async def test_live_platform_can_publish_an_independent_result_while_ssh_is_unknown(
    tmp_path, monkeypatch
):
    writes, checks = [], []
    bootstrap()

    async def original(state, resource_id, command):
        writes.append(resource_id)
        return dict(UNKNOWN)

    async def no_receipt(args, *, state, tool_call_id):
        checks.append(tool_call_id)

    monkeypatch.setitem(tools._REGISTRY.executors, "remote_exec", original)
    monkeypatch.setattr(tools.get_tool("remote_exec"), "interrupted_recovery", no_receipt)
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    llm = _FakeLLM(
        [
            script(request()),
            done("等待作业。"),
            script(request(key="duplicate")),
            call(
                "write_file", "independent", path="notes/asymptote.md", content="独立推导的边界条件"
            ),
            done("已记录推导。"),
            done("继续查证。"),
        ]
    )
    result = await execute(tmp_path, llm, max_turns=3)
    assert writes == ["gpu"] and checks == ["first", "first"]
    assert result["unattended_turns"] == 3 and result["stop_reason"] == "turn_limit"
    assert any("已隔离" in str(m.content) for m in llm.seen[2][0])
    assert any(p.read_text() == "独立推导的边界条件" for p in tmp_path.rglob("asymptote.md"))


def test_only_intersecting_effects_are_blocked_across_child_and_grandchild(study):
    isolation.remember(study, request())
    child = State.new("analysis", study.root.parent, project_id=study.project_id)
    grandchild = State.new("literature", study.root.parent, project_id=study.project_id)
    cancellation.begin(child).attach(study.execution)
    cancellation.begin(grandchild).attach(child.execution)
    for state in (study, child, grandchild):
        assert isolation.blocked(
            state, "remote_job", dict(action="submit", resource_id="gpu", idempotency_key="other")
        )
        assert isolation.blocked(state, "remote_file", dict(action="upload", resource_id="gpu"))
        assert not isolation.blocked(state, "remote_job", dict(action="status", resource_id="gpu"))
        assert not isolation.blocked(state, "web_search", dict(query="new hypothesis"))
        assert not isolation.blocked(state, "save_artifact", dict(name="derivation"))
        assert not isolation.blocked(state, "run_node", dict(node_type="analysis"))
        assert isolation.blocked(state, "run_node", dict(node_type="analysis", resume_run_id="old"))
        assert isolation.blocked(state, "runtime_control", dict(action="cancel"))
    isolation.remember(child, request("gpu2", "second"))
    isolation.release(study, "first")
    assert isolation.blocked(study, "remote_exec", {"resource_id": "gpu2"})
    assert not isolation.blocked(study, "remote_exec", {"resource_id": "gpu"})


def test_unknown_scope_still_allows_derived_work_and_no_shell_bypass(study):
    isolation.remember(study, call("unknown_owner", "lost").tool_calls[0])
    assert isolation.blocked(study, "remote_exec", {"resource_id": "new"})
    assert isolation.blocked(study, "write_file", {"path": "outputs/unknown.csv"})
    study.hook_state["_shell_probe_only"] = True
    assert not isolation.blocked(study, "run_bash", {"cmd": "echo 1"})
    assert isolation.blocked(study, "run_bash", {"cmd": "echo 1", "workspace": {}})
    assert not isolation.blocked(study, "write_scratchpad", {"content": "推导"})
    assert not isolation.blocked(study, "web_search", {"query": "result"})


@pytest.mark.asyncio
async def test_remote_aliases_and_absent_identity_do_not_allow_resubmission(study, monkeypatch):
    from core import remote_resources

    isolation.remember(study, request())
    writes = []

    async def emit(state, resource_id, command):
        writes.append(resource_id)
        return {"status": "success"}

    async def bridge(state, action, params):
        assert action == "list"
        return dict(
            status="success",
            resources=[
                dict(
                    id=key,
                    project_id=state.project_id,
                    provider="ssh",
                    config=dict(ssh={"host": address}, observation={"hostname": observed}),
                )
                for key, address, observed in (
                    ("gpu", "nodeA", "hosta"),
                    ("alias", "10.0.0.1", "hostA."),
                    ("other", "nodeB", "hostB"),
                    ("unverified", "nodeC", None),
                )
            ],
        )

    monkeypatch.setitem(tools._REGISTRY.executors, "remote_exec", emit)
    monkeypatch.setattr(remote_resources, "_handler", bridge)
    for identifier in ("gpu", "alias", "unverified", "other"):
        result = await tools.execute(
            "remote_exec", study, resource_id=identifier, command="run_sweep"
        )
        if identifier != "other":
            assert not result["executed"]
    assert writes == ["other"]


@pytest.mark.asyncio
async def test_path_fences_use_resolved_paths_and_survive_separate_release(study):
    isolation.remember(
        study, call("write_file", "a", path="results/a.csv", content="a").tool_calls[0]
    )
    isolation.remember(study, call("edit_file", "b", path="results/b.csv").tool_calls[0])
    assert isolation.blocked(study, "edit_file", dict(path="results/./A.csv"))
    assert isolation.blocked(study, "write_file", dict(path="results/b.csv"))
    assert not isolation.blocked(study, "write_file", dict(path="results/new.csv"))
    isolation.release(study, "a")
    assert not isolation.blocked(study, "write_file", dict(path="results/a.csv"))
    assert isolation.blocked(study, "edit_file", dict(path="results/b.csv"))
    assert not isolation.blocked(study, "remote_exec", dict(resource_id="server"))


def test_approval_checkpoint_keeps_the_original_dispatch_anchor(study):
    messages = [LLMMessage(role="assistant", tool_calls=[request()])]
    study.hook_state["_current_tool_call_id_being_executed"] = "first"
    _persist_messages_checkpoint(study, messages, turn=1)
    anchor = study._tool_dispatches["first"]
    study.hook_state.pop("_current_tool_call_id_being_executed")
    messages.append(
        LLMMessage(
            role="tool", tool_call_id="first", name="remote_exec", content='{"status":"pause"}'
        )
    )
    _persist_messages_checkpoint(study, messages, turn=1)
    assert study._tool_dispatches["first"] == anchor


@pytest.mark.asyncio
async def test_tool_raising_unknown_does_not_end_the_coordinator(study, monkeypatch):
    from core.conversation_store import UnconfirmedToolOutcome

    async def lose_receipt(state, resource_id, command):
        raise UnconfirmedToolOutcome("original invocation has no receipt")

    monkeypatch.setitem(tools._REGISTRY.executors, "remote_exec", lose_receipt)
    llm = ScriptedLLM(script(request()), reply(content="继续计算"))
    turn = await run_loop(coordinator(), study, [LLMMessage(role="user", content="计算")], llm)
    assert turn.final_text == "继续计算"
    assert isolation.held_names(study) == {"first": "remote_exec"}


def test_local_process_locks_its_actual_writable_roots_not_just_cwd(study, monkeypatch, tmp_path):
    from core import sandbox

    paths = [tmp_path / "linked", tmp_path / "root"]
    monkeypatch.setattr(sandbox, "model_tool_wall", lambda state: sandbox.ModelToolWall(paths, []))
    isolation.remember(study, call("run_bash", "local", cmd="calc", cwd="tmp").tool_calls[0])
    paths[:] = [tmp_path / "root" / "nested"]
    assert isolation.blocked(study, "run_bash", {"cmd": "replace results"})
    paths[:] = [tmp_path / "linked"]
    assert isolation.blocked(study, "execute_python", {"code": "print(1)"})
    paths[:] = [tmp_path / "independent"]
    assert not isolation.blocked(study, "run_bash", {"cmd": "derive"})


def sibling(parent, node):
    state = State.new(node, parent.root.parent, project_id=parent.project_id)
    cancellation.begin(state).attach(parent.execution)
    return state


@pytest.mark.asyncio
async def test_refusal_identifies_the_conflicting_sibling_and_allows_reporting(study):
    old, new = sibling(study, "data"), sibling(study, "analysis")
    isolation.remember(study, request())  # remote-only, unrelated to a local write
    isolation.remember(
        old, call("data_web_download", "download", url="https://example.org/private").tool_calls[0]
    )
    new.hook_state["_unconfirmed_tool_calls"] = {}
    args = dict(path="outputs/report.txt", content="result")
    refusal = await tools.execute("write_file", new, **args)
    assert refusal["error_code"] == "unconfirmed_tool_outcome" and not refusal["executed"]
    assert refusal["unconfirmed_calls"] == {"download": "data_web_download"}
    assert refusal["blocking_operations"] == [
        {
            "run_id": old.run_id,
            "node_type": "data",
            "tool_call_id": "download",
            "tool_name": "data_web_download",
            "recovery": "receipt_only",
        }
    ]
    assert "private" not in str(refusal) and "report_blocker" in refusal["error"]
    from core.agent_loop import _brief

    preview = _brief(refusal)
    assert "download" in preview["recovery"] and old.run_id in preview["recovery"]
    report = await tools.execute("report_blocker", new, summary="download has no receipt")
    assert report["status"] == "success" and new.hook_state["blockers"]
    assert isolation.blocked(new, "write_file", args)
    # Reconcile on the actual owner. Only the original receipt restores access.
    from core.conversation_store import reconcile_reentrant_calls

    old.append_transcript(
        "tool_result",
        tool_call_id="download",
        name="data_web_download",
        content='{"status":"error","error":"download failed"}',
    )
    await reconcile_reentrant_calls(old, [], turn=2)
    assert not isolation.blocked(new, "write_file", args)
    assert refusal["unconfirmed_calls"] == {"download": "data_web_download"}


@pytest.mark.asyncio
async def test_same_provider_call_id_across_owners_is_not_one_operation(study):
    old, new = sibling(study, "data"), sibling(study, "analysis")
    isolation.remember(study, request(key="same"))
    isolation.remember(old, request(key="same"))
    result = await tools.execute("remote_exec", new, resource_id="gpu", command="start")
    operations = result["blocking_operations"]
    assert {op["run_id"] for op in operations} == {study.run_id, old.run_id}
    assert all(op["recovery"] == "adapter" and op["tool_call_id"] == "same" for op in operations)


@pytest.mark.asyncio
async def test_background_dispatch_reports_original_call_and_owner(study):
    new = sibling(study, "analysis")
    study._child_dispatches = {
        "dispatch": dict(
            owner_tool="run_node",
            call_id="original",
            node_type="data",
            dispatch_id="dispatch",
            unconfirmed=True,
            background=True,
        )
    }
    study.hook_state["_unconfirmed_tool_calls"] = {"background:dispatch": "data"}
    isolation.remember(study, request())  # no overlap with the write or duplicate dispatch
    result = await tools.execute("write_file", new, path="notes/x", content="test")
    assert result["unconfirmed_calls"] == {"original": "run_node"}
    assert result["blocking_operations"] == [
        {
            "run_id": study.run_id,
            "node_type": study.node_type,
            "tool_call_id": "original",
            "tool_name": "run_node",
            "dispatch_id": "dispatch",
            "recovery": "adapter",
        }
    ]
    duplicate = await tools.execute("run_node", new, node_type="data", node_inputs={})
    assert duplicate["blocking_operations"] == result["blocking_operations"]


@pytest.mark.asyncio
async def test_remote_alias_decision_uses_live_owners_after_lookup(study, monkeypatch):
    from core import remote_resources

    old, new = sibling(study, "data"), sibling(study, "analysis")
    isolation.remember(study, request())
    writes = []

    async def emit(**kwargs):
        writes.append(kwargs["resource_id"])
        return {"status": "success"}

    async def bridge(state, action, params):
        assert action == "list"
        isolation.release(study, "first")
        if not isolation.held_names(old):
            isolation.remember(old, request("other", "second"))
        else:
            isolation.release(old, "second")
        return dict(
            status="success",
            resources=[
                dict(
                    id=key,
                    project_id=state.project_id,
                    provider="ssh",
                    config=dict(ssh={"host": host}, observation={"hostname": host}),
                )
                for key, host in (("gpu", "A"), ("other", "B"), ("alias", "B"))
            ],
        )

    monkeypatch.setitem(tools._REGISTRY.executors, "remote_exec", emit)
    monkeypatch.setattr(remote_resources, "_handler", bridge)
    first = await tools.execute("remote_exec", new, resource_id="alias", command="start")
    assert first.get("unconfirmed_calls") == {"second": "remote_exec"} and not writes
    second = await tools.execute("remote_exec", new, resource_id="alias", command="start")
    assert second["status"] == "success" and writes == ["alias"]
