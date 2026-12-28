"""Task creation and task execution can happen in different sessions of one study."""

import json
from types import SimpleNamespace

import pytest

from core.context_engine import _render_task_injection
from core.tasks import TaskList, task_directory
from shared.tools.library.tasks import _task


@pytest.fixture
def session(tmp_path):
    study = tmp_path / "study"
    (study / ".research").mkdir(parents=True)
    (study / ".research/workspace.json").write_text(
        json.dumps({"workspace_id": "study", "project_id": "p"})
    )

    def build(sid, node="experiment"):
        return SimpleNamespace(
            node_type=node,
            session_id=sid,
            run_id=f"run-{sid}",
            project_id="p",
            project_root=tmp_path / "project",
            project_worktree=study,
        )

    return build


def prompt(state):
    return _render_task_injection(state, state.node_type)


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_start_in_another_session_transfers_execution_but_not_creation(session, started):
    creator, peer = session("A"), session("B")
    result = await _task(creator, action="create", title="Repeat analysis", description="check cc")
    key = result["task_instance_uuid"]
    if started:
        await _task(creator, action="start", task_id=key)
        assert "你正在做" in prompt(creator)
    else:
        assert "历史待办" in prompt(peer)
    result = await _task(peer, action="start", task_id=key, session_id="forged")
    task = result["task"]
    assert task["started_in_session_id"] == "B"
    assert task["created_in_session_id"] == "A"
    assert task["task_instance_uuid"] == key
    assert "你正在做" in prompt(peer) and "check cc" in prompt(peer)
    assert "你正在做" not in prompt(creator) and "Repeat analysis" in prompt(creator)
    ledger = TaskList(task_directory(peer))
    before = ledger.jsonl_path.read_bytes()
    await _task(peer, action="start", task_id=key)
    assert ledger.jsonl_path.read_bytes() == before


@pytest.mark.asyncio
async def test_parallel_starts_use_actual_node_and_do_not_impose_a_limit(session):
    creator, peer = session("A", "_orchestrator"), session("B")
    for title in ("First test", "Second test"):
        created = await _task(creator, action="create", title=title)
        active = await _task(peer, action="start", task_id=created["task_instance_uuid"])
        assert active["task"]["owner_node"] == creator.node_type
        assert active["task"]["started_by_node"] == peer.node_type
    text = prompt(peer)
    assert "你正在做" in text and "First test" in text and "Second test" in text
    assert "hard limit" not in text and "不能 start" not in text
    assert "你正在做" not in prompt(creator)
    assert "你正在做" not in prompt(session("B", "_orchestrator"))


def test_legacy_execution_has_unknown_session_until_explicitly_claimed(session):
    creator, peer = session("A"), session("B")
    ledger = TaskList(task_directory(creator))
    old = {
        "id": "T01",
        "status": "in_progress",
        "owner_node": "experiment",
        "title": "Legacy task",
        "created_in_session_id": "A",
    }
    ledger.jsonl_path.write_text(json.dumps(old) + "\n")
    for reader in (creator, peer):
        assert "你正在做" not in prompt(reader)
        assert "执行会话未记录" in prompt(reader)
    assert "你正在做" in prompt(session(""))
    ledger.start("T01", "experiment", session_id="B")
    assert "你正在做" in prompt(peer) and "你正在做" not in prompt(creator)
    assert ledger.start("T01", "experiment").started_in_session_id == "B"


def test_reopened_parent_is_unassigned_until_started(session):
    creator, peer = session("A"), session("B")
    ledger = TaskList(task_directory(creator))
    parent = ledger.create("Parent", "", "experiment", "run-A", session_id="A")
    ledger.start(parent.id, "experiment", session_id="A")
    ledger.complete(parent.id)
    ledger.create("Child", "", "experiment", "run-B", parent_id=parent.id, session_id="B")
    assert "你正在做" not in prompt(creator) and "你正在做" not in prompt(peer)
    ledger.start(parent.id, "experiment", session_id="B")
    assert "你正在做" in prompt(peer)
    ledger.block(parent.id, "waiting for input")
    ledger.start(parent.id, "experiment", session_id="A")
    assert "你正在做" in prompt(creator) and "你正在做" not in prompt(peer)


@pytest.mark.asyncio
async def test_listing_workspace_pending_includes_another_sessions_items_without_taking_over(
    session,
):
    creator, peer = session("A"), session("B")
    await _task(creator, action="create", title="NOTE1349")
    listing = await _task(peer, action="list", filter="all")
    assert listing["scope"] == "current_workspace"
    assert "其他会话" in listing["scope_note"]
    assert [(task["title"], task["status"]) for task in listing["tasks"]] == [
        ("NOTE1349", "pending")
    ]
    assert "要计入其他会话" in prompt(peer)
    assert "不要顺手去做" in prompt(peer)
