"""Restart a continuous experiment between its last tool receipt and parent handback."""

import json

import pytest

import chat
from core import cancellation, child_dispatch, research_isolation, tool_registry
from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint
from core.bootstrap import bootstrap
from core.conversation_store import reconcile_reentrant_calls
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.state import State
from tests.test_continuous_research import call, done, reset_policy  # noqa: F401
from tests.test_platform_runtime import _FakeLLM


def checkpoint_pair(root, *, held=False):
    parent = State.new("_orchestrator", root)
    parent.hook_state.update(
        continuous_loop=True,
        autonomy_mode="continuous_research",
        _current_tool_call_id_being_executed="parent-call",
    )
    assignment = call("run_node", "parent-call", node_type="experiment", task="Check the queue")
    messages = [LLMMessage(role="assistant", tool_calls=assignment.tool_calls)]
    _persist_messages_checkpoint(parent, messages, turn=4)
    child = State.new("experiment", root, parent_dispatch_id="original")
    child_dispatch.prepare(
        parent,
        dict(
            dispatch_id="original",
            node_type="experiment",
            owner_tool="run_node",
            background=False,
            slot=None,
            execution=dict(node_type="experiment", depth=1, parent_dispatch_id="original"),
        ),
    )
    child_dispatch.bind(parent, "original", child)
    child.append_transcript(
        "run_start",
        node_type="experiment",
        parent_run_id=parent.run_id,
        parent_dispatch_id="original",
    )
    # The external queue already accepted this work. A second restart can also
    # find the parent's isolation notice persisted after the first recovery.
    poll = call("safe_run_bash", "accepted", cmd="submit once")
    _persist_messages_checkpoint(
        child,
        [
            LLMMessage(role="assistant", tool_calls=poll.tool_calls),
            LLMMessage(
                role="tool",
                name="safe_run_bash",
                tool_call_id="accepted",
                content=json.dumps(dict(status="success", job="existing")),
            ),
        ],
        turn=96,
    )
    if held:
        research_isolation.remember(parent, assignment.tool_calls[0])
        _persist_messages_checkpoint(parent, messages, turn=4)
    return parent, child


async def replay(parent, child, monkeypatch):
    harness = NodeHarness(
        node_type="experiment",
        system_prompt="measure",
        max_turns=5,
        tools=["safe_run_bash", "safe_execute_python"],
        required_outputs=[],
    )
    monkeypatch.setattr("core.loader.load_harness", lambda _: harness)
    monkeypatch.setattr("core.executor.load_harness", lambda _: harness)
    llm = _FakeLLM(
        [
            call("safe_run_bash", "poll", cmd="inspect queue"),
            call("safe_execute_python", "analyze", code="read_results()"),
            done("Queue checked."),
        ]
    )
    monkeypatch.setattr("core.llm.LLMClient", lambda: llm)
    ran = []

    async def command(state, **args):
        assert research_isolation.blocked(parent, "safe_run_bash", {"cmd": "competing write"})
        ran.append((state.run_id, args))
        return {"status": "success"}

    for name in harness.tools:
        monkeypatch.setitem(tool_registry._REGISTRY.executors, name, command)

    messages, _ = load_messages_checkpoint(parent)
    chat._repair_message_tool_protocol(messages)
    cancellation.begin(parent)
    await child_dispatch.resume_background(parent)
    await reconcile_reentrant_calls(parent, messages, turn=1)
    if llm.seen:
        assert any(m.role == "tool" and m.name == "safe_run_bash" for m in llm.seen[0][0])
    results = [
        json.loads(row["content"])
        for row in map(json.loads, child.transcript_path.read_text().splitlines())
        if row["event"] == "tool_result"
    ]
    return ran, results, messages


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True], ids=["first-restart", "persisted-hold"])
async def test_experiment_can_work_before_its_parent_receives_the_result(
    tmp_path, monkeypatch, held
):
    bootstrap()
    root = tmp_path / "runs"
    before, child = checkpoint_pair(root, held=held)
    parent = State.reopen("_orchestrator", root, before.run_id)
    ran, results, messages = await replay(parent, child, monkeypatch)
    assert [r["status"] for r in results] == ["success", "success"], results
    assert ran == [
        (child.run_id, {"cmd": "inspect queue"}),
        (child.run_id, {"code": "read_results()"}),
    ]
    receipt = json.loads(messages[-1].content)
    assert receipt["child_run_id"] == child.run_id and receipt["child_status"] == "completed"
    assert not research_isolation.held_names(parent)
    assert not parent.hook_state["_unconfirmed_tool_calls"]
    assert len(list(root.iterdir())) == 2


@pytest.mark.asyncio
async def test_lost_submission_receipt_keeps_original_dispatch_without_replay(
    tmp_path, monkeypatch
):
    bootstrap()
    before, child = checkpoint_pair(tmp_path)
    messages, turn = load_messages_checkpoint(child)
    child.hook_state["_current_tool_call_id_being_executed"] = "accepted"
    _persist_messages_checkpoint(child, messages[:-1], turn=turn)
    parent = State.reopen("_orchestrator", tmp_path, before.run_id)
    ran, results, messages = await replay(parent, child, monkeypatch)
    assert not ran and not results and not child.summary_path.exists()
    receipt = json.loads(messages[-1].content)
    assert receipt["outcome"] == "unknown" and receipt["do_not_resubmit"]
    assert research_isolation.held_names(parent) == {"parent-call": "run_node"}
    record = child_dispatch.checkpoint(parent)["child_dispatches"]["original"]
    assert record["child_run_id"] == child.run_id and record["unconfirmed"]


@pytest.mark.parametrize(
    "change",
    [
        {"settled_parent_dispatch_id": None},
        {"settled_parent_dispatch_id": "another-dispatch"},
        {"session_id": "elsewhere"},
        {"project_id": "elsewhere"},
        {"tenant_id": "elsewhere"},
        {"run_id": "another-run"},
        {"node_type": "analysis"},
        {"tool_dispatch": "queued"},
        {"child_dispatches": {"other": {}}},
        {"tool_dispatches": {"waiting": 1}},
    ],
)
def test_only_matching_settled_checkpoint_can_identify_the_continuation(tmp_path, change):
    _, child = checkpoint_pair(tmp_path)
    messages, _ = load_messages_checkpoint(child)
    saved = child_dispatch.checkpoint(child)
    assert research_isolation.restored_dispatch(child, saved, messages) == "original"
    assert research_isolation.restored_dispatch(child, {**saved, **change}, messages) is None


def test_a_missing_tool_receipt_invalidates_even_a_settled_marker(tmp_path):
    _, child = checkpoint_pair(tmp_path)
    messages, _ = load_messages_checkpoint(child)
    assert (
        research_isolation.restored_dispatch(child, child_dispatch.checkpoint(child), messages[:-1])
        is None
    )


def test_only_the_bound_child_can_work_and_other_effects_stay_isolated(tmp_path, monkeypatch):
    bootstrap()
    parent, child = checkpoint_pair(tmp_path, held=True)
    sibling = State.new("experiment", tmp_path)
    cancellation.begin(parent)
    for worker in (child, sibling):
        cancellation.begin(worker).attach(parent.execution)
        worker.parent_run_id = parent.run_id
    load_messages_checkpoint(child)
    parent._recovering_child_call = "parent-call"

    def blocked(worker):
        return research_isolation.blocked(worker, "safe_run_bash", {"cmd": "check queue"})

    assert not blocked(child)
    assert blocked(parent) and blocked(sibling)
    assert research_isolation.blocked(child, "run_node", {"node_type": "experiment"})
    record = parent._child_dispatches["original"]
    for field, value in (
        ("slot", 0),
        ("child_run_id", sibling.run_id),
        ("unconfirmed", True),
        ("background", True),
        ("call_id", "different"),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(record, field, value)
            assert blocked(child)
    for worker in (parent, child, sibling):
        research_isolation.remember(
            worker, call("safe_run_bash", "lost", cmd="unknown").tool_calls[0]
        )
        assert blocked(child)
        research_isolation.release(worker, "lost")
        assert not blocked(child)
    parent._recovering_child_call = None
    assert blocked(child)
