"""A missing permission can surface one new question, never an answer or download."""

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest

from core import approvals, cancellation, jobs, network_review, pause_driver, tool_registry
from core import capability_grants as grants
from core.bootstrap import bootstrap
from core.pause import PauseEvent
from core.state import State
from core.tasks import TaskList, task_directory

HOST = "downloads.psl.noaa.gov"


def state_for(tmp_path, parent=None):
    state = State.new("experiment", tmp_path / "runs", session_id="s", tenant_id="t")
    state.project_id = "project"
    state.project_root = tmp_path / "project"
    state.platform_attempt_id = "fresh-attempt"
    state.hook_state["approval_principal"] = "person"
    cancellation.begin(state)
    if parent:
        state.execution.attach(parent.execution)
    return state


@pytest.fixture
def turn(tmp_path, monkeypatch):
    bootstrap()
    for name in ("AUTO_APPROVE_ENABLED", "AUTO_APPROVE_COUNTDOWN_SEC", "_APPROVAL_POLICY"):
        monkeypatch.setattr(pause_driver, name, getattr(pause_driver, name))
    pause_driver.set_auto_approve(True, policy="continuous_research")
    state = state_for(tmp_path)
    return state, dict(
        host=HOST,
        scope="run",
        node="experiment",
        target="local",
        sourceRun="old-child",
        blockerId="old-child:1",
        whatFor="olr.nc",
        redirectOf="",
        eventId="original-blocker",
    )


async def request(state, **changes):
    args = dict(host=HOST, reason="rainfall sensitivity", what_for="olr.nc", scope="run")
    return await tool_registry.execute("request_network_access", state, **{**args, **changes})


async def offer(payload, ask):
    event = PauseEvent.from_payload(payload, pending_tool_call_id="network")
    return await pause_driver.resolve_pause_answer(event, ask)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unattended", "continuous_research"])
async def test_automatic_denial_then_fresh_human_decision(turn, tmp_path, mode):
    state, item = turn
    pause_driver.set_auto_approve(True, policy=mode)
    old = state_for(tmp_path)
    old.platform_attempt_id = "old-attempt"
    old_card = (await request(old))["pause_event"]
    ask = AsyncMock(return_value="approve")
    denial = await offer(old_card, ask)
    assert isinstance(denial, pause_driver.AutomaticAnswer) and denial == "deny"
    ask.assert_not_awaited()
    frozen = approvals.decide(old, old_card, denial, answered_by="auto")
    assert not (await approvals.run_approved(old, frozen["operation_id"]))["executed"]
    assert not grants.granted_hosts(old)
    assert (await request(old, reason="again"))["blocker_id"]
    (blocker,) = old.hook_state["blockers"]
    assert blocker["what_for"] == "olr.nc" and blocker["reason"] == "rainfall sensitivity"
    assert blocker["operation_id"] == frozen["operation_id"]
    network_review.bind(state, {**item, "sourceRun": old.run_id})
    assert not grants.granted_hosts(state)
    child = state_for(tmp_path, state)
    card = (await request(child))["pause_event"]
    assert card["metadata"]["network_review_event_id"] == item["eventId"]
    assert card["metadata"]["approval_operation_id"] != frozen["operation_id"]
    assert len(card["options"]) == 2
    assert await offer(card, ask) == "approve"
    ask.assert_awaited_once()
    with pytest.raises(approvals.ApprovalError):
        approvals.decide(child, card, "approve_session")
    with pytest.raises(approvals.ApprovalError):
        approvals.decide(child, card, "approve", answered_by="auto")
    with pytest.raises(approvals.ApprovalError):
        approvals.decide(child, old_card, "approve")
    record = approvals.decide(child, card, "approve")
    assert not grants.granted_hosts(child)
    first = await approvals.run_approved(child, record["operation_id"])
    assert first["status"] == "success" and first["already_granted"]
    assert (await approvals.run_approved(child, record["operation_id"])) == first
    assert grants.granted_hosts(child) == (HOST,)
    assert not grants.granted_hosts(state)
    assert not grants.is_granted(child, f"sub.{HOST}")
    assert not grants.is_granted(child, "other.example.org")
    assert not grants.inherit_network_grants(state_for(tmp_path), child)
    child.platform_attempt_id = "another-turn"
    assert not grants.granted_hosts(child)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrong",
    [
        {"host": "sub." + HOST},
        {"scope": "descendants"},
        {"redirect_of": "origin.example.org"},
        {"node": "analysis"},
        {"project": "other"},
        {"session": "other"},
        {"actor": "other"},
        {"attempt": "other"},
        {"task": "other"},
        {"what_for": "different dataset"},
    ],
)
async def test_an_unrelated_request_still_denies_without_interrupting(turn, tmp_path, wrong):
    root, item = turn
    network_review.bind(root, item)
    child = state_for(tmp_path, root)
    params = dict(wrong)
    child.project_id = params.pop("project", root.project_id)
    child.session_id = params.pop("session", root.session_id)
    child.node_type = params.pop("node", root.node_type)
    child.hook_state["approval_principal"] = params.pop("actor", "person")
    child.platform_attempt_id = params.pop("attempt", root.platform_attempt_id)
    if params.pop("task", None):
        root.hook_state["_network_review"]["request"]["taskId"] = "original"
        child.task_instance_uuid = "wrong"
    ask = AsyncMock()
    assert await offer((await request(child, **params))["pause_event"], ask) == "deny"
    ask.assert_not_called()
    assert not grants.granted_hosts(child)


@pytest.mark.asyncio
async def test_siblings_and_restart_share_one_question_and_manual_denial_is_final(turn, tmp_path):
    root, item = turn
    network_review.bind(root, item)
    a, b = state_for(tmp_path, root), state_for(tmp_path, root)
    first, second = await asyncio.gather(request(a), request(b))
    assert second["error_code"] == "approval_denied"
    record = approvals.decide(a, first["pause_event"], "deny")
    denied = await approvals.run_approved(a, record["operation_id"])
    assert not denied["executed"] and not grants.granted_hosts(a)
    assert not a.hook_state.get("blockers")
    restored = State(
        run_id=root.run_id,
        node_type=root.node_type,
        root=root.root,
        project_id=root.project_id,
        session_id=root.session_id,
        tenant_id=root.tenant_id,
        platform_attempt_id=root.platform_attempt_id,
        hook_state=copy.deepcopy(root.hook_state),
    )
    cancellation.begin(restored)
    retry = await request(state_for(tmp_path, restored))
    assert retry["error_code"] == "approval_denied"
    assert not grants.granted_hosts(restored)


@pytest.mark.asyncio
async def test_recheck_before_dispatch_and_after_approval(turn, tmp_path):
    root, item = turn
    old = state_for(tmp_path)
    job = jobs.declare(old, purpose="fetch")
    item["sourceRun"] = old.run_id
    with pytest.raises(ValueError):
        network_review.bind(root, item)
    jobs.update(old, job.job_id, status="done")
    tasks = TaskList(task_directory(root))
    task = tasks.create("olr", "acquire observations", "experiment", old.run_id)
    item.update(taskId=task.task_instance_uuid, contract="digest")
    network_review.bind(root, item)
    root.task_instance_uuid = task.task_instance_uuid
    root.task_contract_digest = "digest"
    card = (await request(root))["pause_event"]
    tasks.complete(task.id)
    with pytest.raises(ValueError):
        network_review.bind(root, item)
    record = approvals.decide(root, card, "approve")
    assert (await approvals.run_approved(root, record["operation_id"]))[
        "error_code"
    ] == "review_superseded"
    assert not grants.granted_hosts(root)


@pytest.mark.asyncio
async def test_explicit_descendant_scope_and_existing_session_grants(turn, tmp_path):
    state, item = turn
    network_review.bind(state, {**item, "scope": "descendants"})
    card = (await request(state, scope="descendants"))["pause_event"]
    record = approvals.decide(state, card, "approve")
    assert (await approvals.run_approved(state, record["operation_id"]))["status"] == "success"
    child = state_for(tmp_path, state)
    assert grants.inherit_network_grants(child, state) == [HOST]
    assert grants.granted_hosts(child) == (HOST,)
    child.project_id = "other"
    assert not grants.granted_hosts(child)
    network_review.bind(state, None)
    normal = (await request(state, host="elsewhere.example"))["pause_event"]
    record = approvals.decide(state, normal, "approve_session")
    await approvals.run_approved(state, record["operation_id"])
    child = state_for(tmp_path, state)
    approvals.inherit_session_grants(child, state)
    network_review.bind(state, {**item, "host": "elsewhere.example"})
    assert (await request(child, host="elsewhere.example"))["status"] == "success"
    assert grants.granted_hosts(child) == ("elsewhere.example",)
