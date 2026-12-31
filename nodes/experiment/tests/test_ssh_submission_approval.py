"""Exercise the real approval driver and Experiment tool, replacing only the SSH wire."""

from __future__ import annotations

import asyncio
import hashlib
import itertools

import pytest

from core import (
    approvals,
    execution_target,
    pause,
    pause_driver,
    remote_resources,
    resource_budget,
    side_effect_contract,
    tool_registry,
)
from core.state import State
from nodes.experiment.tools import ledger, resource_manager
from shared.lib import dangerous_commands as danger

pytestmark = pytest.mark.asyncio
A = "75fe0aad-795e-4d1e-b99d-18c4dd5564a0"
B = "c1012f7c-b4d0-4452-b501-00c58cdaff9f"
SCOPE = dict(kind="external_job_submit", scheduler="ssh", target=A)


def new_state(tmp_path, *, session="s", project="p", node="experiment"):
    state = State.new(node, tmp_path / "runs", project_id=project, session_id=session)
    if node == "experiment":
        ledger.open_ledger(state, write=True, bootstrap=True)
        ledger.mark_bootstrap_ready(state)
    return state


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = new_state(tmp_path)
    monkeypatch.setattr(danger, "BYPASS_ENABLED", False)
    monkeypatch.setattr(danger, "PREAUTHORIZED_CATEGORIES", set())
    monkeypatch.setattr(execution_target, "_declared", execution_target.parse("local"))
    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", True)
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", "unattended")
    monkeypatch.setattr(resource_manager, "_discover", lambda *a, **kw: {"status": "success"})
    calls = []
    rows = [
        dict(id=rid, name="same display name", provider="ssh", resource_type="compute",
             project_id="p", is_enabled=True, config={"auto_submit": True})
        for rid in (A, B)
    ]

    async def bridge(s, action, params):
        calls.append(action)
        if action == "list":
            return dict(status="success", resources=rows)
        if action == "probe":
            return dict(status="success", isolation={"process_group": True, "walltime": True})
        if action in {"submit", "lookup"}:
            rid = params["resource_id"]
            return dict(status="success", state="running", resource_id=rid, project_id=s.project_id,
                        job_id=remote_resources.submission_id(rid, params), request_digest="a" * 64,
                        input_manifest_sha256=params["input_manifest_sha256"])
        if action == "cancel":
            return dict(status="success", state="running", job_id=params["job_id"])
        pytest.fail(f"Unexpected remote effect {action}")

    monkeypatch.setattr(remote_resources, "_handler", bridge)
    monkeypatch.setattr(remote_resources, "_bindings", None)
    return state, rows, calls


_ids = itertools.count()


async def submit(state, rid=A, *, dry=False, command="echo sample", **kwargs):
    state.hook_state["_current_tool_call_id_being_executed"] = f"call-{next(_ids)}"
    return await tool_registry.execute("submit_job", state, scheduler="ssh", resource_id=rid,
                                       command=command, dry_run=dry, **kwargs)


async def discover(state):
    result = await tool_registry.execute("discover_resources", state, save_artifact=False)
    return {r["resource_id"]: r["new_job_approval"] for r in result["project_resources"]}


async def scope_for(state, rid=A):
    from nodes.experiment.tools import managed_ssh

    resource, = (await managed_ssh.discover(state, rid))["project_resources"]
    return dict(SCOPE, target=f"{rid}@{resource['binding_sha256']}")


@pytest.mark.parametrize("mode", ["assisted", "autonomous", "unattended", "continuous_research"])
async def test_ssh_follows_coordinator_binding_for_new_submissions(env, monkeypatch, mode):
    state, _, calls = env
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", mode)
    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", mode != "assisted")
    reads = []

    async def bindings(current):
        reads.append(current.project_id)
        return [A]

    monkeypatch.setattr(remote_resources, "_bindings", bindings)
    preview = await discover(state)
    assert reads == ["p"]  # one lookup for both same-name accounts
    assert preview[A] == "project_bound"
    assert preview[B] == ("unattended_would_deny" if pause_driver.unattended() else "confirmation_required")
    plan = await submit(state, dry=True)
    assert plan["new_job_approval"] == preview[A] and not plan["job_submitted"]
    assert "submit" not in calls
    resource_budget.declare(state, {"concurrent_jobs": 1})
    job = await submit(state)
    assert job["scheduler_phase"] == "running" and calls.count("submit") == 1
    assert resource_budget.usage(state)["active_jobs"] == 1
    intent, = (r for r in ledger.open_ledger(state).records() if r["kind"] == "intent")
    assert intent["submit_authority"] == "project_bound"
    assert not approvals.session_approval_grants(state)
    assert (await control(state, "cancel_job", job["job_id"]))["status"] == "pause"
    assert "cancel" not in calls
    assert (await submit(state, B))["status"] == "pause"


@pytest.mark.parametrize("change", ["unbound", "unavailable", "disabled", "read_only", "budget"])
async def test_project_binding_is_live_and_only_replaces_the_submission_prompt(env, monkeypatch, change):
    state, rows, calls = env

    async def bindings(_):
        if change == "unavailable" and "probe" in calls:
            raise OSError("binding service unavailable")
        return [] if change == "unbound" and "probe" in calls else [A]

    monkeypatch.setattr(remote_resources, "_bindings", bindings)
    assert (await submit(state, dry=True))["new_job_approval"] == "project_bound"
    if change == "disabled":
        rows[0]["is_enabled"] = False
    elif change == "read_only":
        side_effect_contract.declare_read_only(state)
        assert (await discover(state))[A] == "read_only"
    elif change == "budget":
        resource_budget.declare(state, {"core_hours": 0.001}, declared_by="user")
    result = await submit(state, walltime_minutes=10)
    expected = {"disabled": "ssh_resource_unavailable", "read_only": "read_only", "budget": "budget_exhausted"}
    assert result.get("reason", result["status"]) == expected.get(change, "pause")
    assert "submit" not in calls and "put" not in calls


async def test_project_binding_does_not_override_denial_of_the_same_dispatch(env, monkeypatch):
    state, _, calls = env
    state._tool_dispatches = {"original": "anchor"}
    state.hook_state["_current_tool_call_id_being_executed"] = "original"
    args = dict(scheduler="ssh", resource_id=A, command="echo sample", dry_run=False)
    offer = (await tool_registry.execute("submit_job", state, **args))["pause_event"]
    approvals.decide(state, offer, "deny")

    async def bindings(_):
        return [A]

    monkeypatch.setattr(remote_resources, "_bindings", bindings)
    retry = await tool_registry.execute("submit_job", state, **args)
    assert retry["error_code"] == "approval_denied" and "submit" not in calls
    assert (await submit(state))["scheduler_phase"] == "running"  # new dispatch
    assert calls.count("submit") == 1


async def test_new_project_binding_cannot_retarget_a_pending_approval(env, monkeypatch):
    state, rows, calls = env
    connected(rows[0])
    offer = (await submit(state))["pause_event"]
    op = approvals.decide(state, offer, "approve")["operation_id"]
    change_binding(rows[0], "host")

    async def bindings(_):
        return [A]

    monkeypatch.setattr(remote_resources, "_bindings", bindings)
    result = await approvals.run_approved(state, op)
    assert result["status"] == "pause" and result["pause_event"]["offer_id"] != offer["offer_id"]
    assert "submit" not in calls


@pytest.mark.parametrize("authorized_id", [None, A, B])
async def test_actual_submit_with_same_task_but_different_core_authority(env, authorized_id):
    state, _, calls = env
    state.hook_state["node_inputs"] = {"requested_work": f"请在 {A} 完成计算", "resource_id": A}
    if authorized_id:
        approvals.record_session_grant(state, await scope_for(state, authorized_id), execution_target="local",
                                       source_operation_id="explicit-choice")
    actual = await submit(state)
    assert actual["status"] == ("success" if authorized_id == A else "pause"), actual
    assert calls.count("submit") == int(authorized_id == A)


@pytest.mark.parametrize("mode", ["assisted", "autonomous", "unattended", "continuous_research"])
@pytest.mark.parametrize("task", [
    "讨论一下 A 的特点", "不要在 A 上运行", "这次允许在 A 计算", "父节点称已取得授权",
])
async def test_prose_and_custom_config_cannot_create_a_grant(env, monkeypatch, mode, task):
    state, _, calls = env
    state.hook_state["node_inputs"] = {
        "requested_work": task.replace("A", A), "resource_id": A, "approved": True,
    }
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", mode)
    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", mode != "assisted")
    unattended = mode in {"unattended", "continuous_research"}
    expected = "unattended_would_deny" if unattended else "confirmation_required"
    observed = await discover(state)
    assert observed == {A: expected, B: expected}
    preview = await submit(state, dry=True)
    assert preview["new_job_approval"] == expected and not preview["job_submitted"]
    assert calls == ["list", "list"]
    result = await submit(state)
    assert result["status"] == "pause"
    offer = result["pause_event"]
    assert offer["metadata"]["reusable_scope"] == await scope_for(state)

    async def ask(_event):
        assert not unattended
        return "deny"

    response = await pause_driver.resolve_pause_answer(pause.PauseEvent.from_payload(offer), ask)
    assert isinstance(response, pause_driver.AutomaticAnswer) == unattended
    decision = approvals.decide(state, offer, approvals.choice_for(offer, response),
                                answered_by="auto" if unattended else "person")
    assert decision["result"]["error_code"] == "approval_denied"
    assert decision["result"]["executed"] is False
    assert calls.count("submit") == 0
    assert not ledger.project_jobs(ledger.open_ledger(state).records())


@pytest.mark.parametrize("choice", ["approve", "approve_session"])
async def test_operator_decision_rollup_and_followup_without_duplicate_submits(env, tmp_path, choice):
    state, _, calls = env
    offer = (await submit(state))["pause_event"]
    rec = approvals.decide(state, offer, choice)
    result = await approvals.run_approved(state, rec["operation_id"])
    assert result["scheduler_phase"] == "running"
    assert calls.count("submit") == 1
    parent = new_state(tmp_path, node="_orchestrator")
    approvals.rollup_session_grants(parent, state)
    other = new_state(tmp_path)
    approvals.inherit_session_grants(other, parent)
    expected = "session_grant" if choice == "approve_session" else "unattended_would_deny"
    assert await discover(other) == {A: expected, B: "unattended_would_deny"}
    assert (await submit(other, dry=True))["new_job_approval"] == expected
    followup = await submit(other, command="echo followup")
    assert (await submit(other, B))["status"] == "pause"
    if choice == "approve_session":
        assert followup["scheduler_phase"] == "running"
        assert calls.count("submit") == 2
    else:
        assert followup["status"] == "pause"
        assert calls.count("submit") == 1


@pytest.mark.parametrize("variation", [
    "project", "session", "target", "resource", "scheduler", "kind", "matching",
])
async def test_grant_boundaries(env, tmp_path, variation):
    state, _, calls = env
    parent = new_state(tmp_path, node="_orchestrator",
                       session="other" if variation == "session" else "s",
                       project="other" if variation == "project" else "p")
    scope = await scope_for(state, B if variation == "resource" else A)
    scope.update({"scheduler": {"scheduler": "slurm"},
                  "kind": {"kind": "cancel_job"}}.get(variation, {}))
    approvals.record_session_grant(parent, scope, source_operation_id="parent-decision",
                                   execution_target="wsl:Ubuntu" if variation == "target" else "local")
    approvals.inherit_session_grants(state, parent)
    expected = "session_grant" if variation == "matching" else "unattended_would_deny"
    assert (await submit(state, dry=True))["new_job_approval"] == expected
    real = await submit(state)
    assert real["status"] == ("success" if variation == "matching" else "pause")
    assert calls.count("submit") == int(variation == "matching")


@pytest.mark.parametrize("change", ["revoked", "resource_disabled", "read_only", "budget", "valid"])
async def test_preflight_is_not_authority_for_actual_submission(env, change):
    state, rows, calls = env
    danger.set_preauthorized_categories(["真实外部作业提交"])
    assert (await discover(state))[A] == "category_preauthorized"
    if change == "revoked":
        danger.set_preauthorized_categories([])
    elif change == "resource_disabled":
        rows[0]["is_enabled"] = False
    elif change == "read_only":
        side_effect_contract.declare_read_only(state)
        assert (await discover(state))[A] == "read_only"
    elif change == "budget":
        resource_budget.declare(state, {"core_hours": 0.001}, declared_by="user")
    result = await submit(state, walltime_minutes=10)
    expected = {"revoked": "pause", "resource_disabled": "ssh_resource_unavailable",
                "read_only": "read_only", "budget": "budget_exhausted", "valid": "success"}
    assert result.get("reason", result["status"]) == expected[change], result
    assert calls.count("submit") == int(change == "valid")


async def test_later_real_grant_releases_the_previously_denied_target(env):
    state, _, calls = env
    denied = await submit(state)
    approvals.decide(state, denied["pause_event"], "deny", answered_by="auto")
    assert calls.count("submit") == 0
    approvals.record_session_grant(state, await scope_for(state), execution_target="local",
                                   source_operation_id="later-human-choice")
    assert (await submit(state, dry=True))["new_job_approval"] == "session_grant"
    assert (await submit(state))["scheduler_phase"] == "running"
    assert calls.count("submit") == 1


@pytest.mark.parametrize("change", ["account_denied", "no_supervisor"])
async def test_approval_does_not_replace_live_account_checks(env, monkeypatch, change):
    state, _, calls = env
    approvals.record_session_grant(state, await scope_for(state), execution_target="local",
                                   source_operation_id="human-choice")
    original = remote_resources._handler

    async def bridge(s, action, params):
        if action == "probe":
            if change == "account_denied":
                raise PermissionError("Different owner")
            return {"status": "success", "isolation": {"walltime": True}}
        return await original(s, action, params)

    monkeypatch.setattr(remote_resources, "_handler", bridge)
    assert (await discover(state))[A] == "session_grant"
    assert (await submit(state))["reason"] == "ssh_resource_probe_failed"
    assert calls.count("submit") == 0
    assert not ledger.project_jobs(ledger.open_ledger(state).records())


def connected(row):
    row.update(endpoint="test-a.invalid", created_by_user_id="owner", workspace_binding="workspace-A")
    row["config"].update(ssh=dict(host="test-a.invalid", user="research", port=22, jump="gate"))


def change_binding(row, field):
    if field in ("host", "user", "port", "jump"):
        row["config"]["ssh"][field] = 2202 if field == "port" else "changed.invalid"
    elif field == "observation":
        row["config"]["observation"] = {"cpu_count": 64, "observed_at": 1234}
    else:
        row[field] = "updated"


@pytest.mark.parametrize("field", [
    "host", "user", "port", "jump", "endpoint", "workspace_binding", "created_by_user_id",
    "name", "observation", "health_status",
])
async def test_approved_server_identity_survives_metadata_refresh_but_not_reconnection(env, field):
    state, rows, calls = env
    connected(rows[0])
    initial = (await submit(state))["pause_event"]
    record = approvals.decide(state, initial, "approve_session")
    assert (await approvals.run_approved(state, record["operation_id"]))["status"] == "success"
    change_binding(rows[0], field)
    before = (await discover(state))[A]
    next_job = await submit(state, command="echo followup")
    if field in {"name", "observation", "health_status"}:
        assert next_job["status"] == "success" and calls.count("submit") == 2
        assert before == "session_grant"
    else:
        assert calls.count("submit") == 1, (field, before, next_job)
        assert next_job["status"] == "pause" and before == "unattended_would_deny"
        assert next_job["pause_event"]["metadata"]["reusable_scope"] != initial["metadata"]["reusable_scope"]


@pytest.mark.parametrize("choice", ["approve", "approve_session"])
async def test_reconnect_between_offer_and_consumption_needs_new_approval(env, choice):
    state, rows, calls = env
    connected(rows[0])
    initial = (await submit(state))["pause_event"]
    record = approvals.decide(state, initial, choice)
    change_binding(rows[0], "host")
    changed = await approvals.run_approved(state, record["operation_id"])
    assert calls.count("submit") == 0
    assert changed["status"] == "pause"
    assert changed["pause_event"]["offer_id"] != initial["offer_id"]
    renewed = approvals.decide(state, changed["pause_event"], "approve")
    assert (await approvals.run_approved(state, renewed["operation_id"]))["status"] == "success"
    assert calls.count("submit") == 1


async def test_legacy_id_only_grant_cannot_prove_current_account(env):
    state, _, calls = env
    approvals.record_session_grant(state, SCOPE, execution_target="local", source_operation_id="legacy")
    assert (await discover(state))[A] == "unattended_would_deny"
    assert (await submit(state))["status"] == "pause"
    assert "submit" not in calls


async def test_expired_offer_cannot_create_authority(env, monkeypatch):
    state, _, calls = env
    monkeypatch.setattr(approvals, "TTL_SECONDS", -1)
    offer = (await submit(state))["pause_event"]
    with pytest.raises(approvals.ApprovalExpired):
        approvals.decide(state, offer, "approve_session")
    assert (await discover(state))[A] == "unattended_would_deny"
    assert "submit" not in calls


@pytest.mark.parametrize("choice", ["approve", "approve_session"])
async def test_duplicate_delivery_of_approved_operation_has_one_effect(env, choice):
    state, _, calls = env
    offer = (await submit(state))["pause_event"]
    operation = approvals.decide(state, offer, choice)["operation_id"]
    assert approvals.decide(state, offer, choice)["operation_id"] == operation
    replies = await asyncio.gather(*(approvals.run_approved(state, operation) for _ in range(4)))
    assert all(item["status"] == "success" for item in replies)
    assert len({item["job_id"] for item in replies}) == calls.count("submit") == 1


async def control(state, tool, job_id):
    state.hook_state["_current_tool_call_id_being_executed"] = f"control-{next(_ids)}"
    return await tool_registry.execute(tool, state, scheduler="ssh", job_id=job_id)


@pytest.mark.parametrize("field", ["host", "user", "name", "observation"])
async def test_cancel_scope_tracks_the_approved_account(env, field):
    state, rows, calls = env
    connected(rows[0])
    danger.set_preauthorized_categories(["真实外部作业提交"])
    job = await submit(state)
    offer = (await control(state, "cancel_job", job["job_id"]))["pause_event"]
    assert offer["metadata"]["reusable_scope"] == dict(await scope_for(state), kind="cancel_job")
    operation = approvals.decide(state, offer, "approve_session")["operation_id"]
    assert (await approvals.run_approved(state, operation))["status"] == "success"
    change_binding(rows[0], field)
    second = await submit(state, command="echo second")
    result = await control(state, "cancel_job", second["job_id"])
    same = field in {"name", "observation"}
    assert result["status"] == ("success" if same else "pause"), result
    assert calls.count("cancel") == 1 + int(same)


@pytest.mark.parametrize("operation", ["job_status", "cancel_job", "repeat_submit", "resume_cancel"])
async def test_existing_job_must_not_follow_reused_id_to_new_host(env, operation):
    state, rows, calls = env
    connected(rows[0])
    danger.set_preauthorized_categories(["真实外部作业提交"])
    job = await submit(state)
    if operation == "resume_cancel":
        offer = (await control(state, "cancel_job", job["job_id"]))["pause_event"]
        approval = approvals.decide(state, offer, "approve_session")
    calls.clear()
    change_binding(rows[0], "host")
    if operation == "repeat_submit":
        result = await submit(state)
    elif operation == "resume_cancel":
        result = await approvals.run_approved(state, approval["operation_id"])
    else:
        result = await control(state, operation, job["job_id"])
    assert not set(calls).intersection({"lookup", "cancel", "submit", "get", "put", "exec"}), calls
    assert result["reason"] == "ssh_resource_binding_changed" and result["do_not_resubmit"]
    assert not result["safe_retry_same_request"]
    connected(rows[0])
    original = await control(state, "job_status", job["job_id"])
    assert original["state"] == "running" and original["job_id"] == job["job_id"]
    assert calls.count("lookup") == 1 and "submit" not in calls


@pytest.mark.parametrize("change", ["host", "unavailable", "observation"])
@pytest.mark.parametrize("authority", ["category", "session"])
async def test_slow_probe_may_outlive_the_approved_binding(env, monkeypatch, change, authority):
    state, rows, calls = env
    connected(rows[0])
    if authority == "category":
        danger.set_preauthorized_categories(["真实外部作业提交"])
    else:
        approvals.record_session_grant(state, await scope_for(state), execution_target="local",
                                       source_operation_id="human-choice")
    original = remote_resources._handler

    async def mutate_after_probe(s, action, params):
        response = await original(s, action, params)
        if action == "probe" and (authority == "category" or calls.count("probe") == 2):
            if change == "unavailable":
                rows.clear()
            else:
                change_binding(rows[0], change)
        return response

    monkeypatch.setattr(remote_resources, "_handler", mutate_after_probe)
    result = await submit(state)
    if change == "observation":
        assert result["status"] == "success" and calls.count("submit") == 1
    else:
        assert "submit" not in calls and not result["job_submitted"]
        assert result["reason"] == ("ssh_resource_unavailable" if change == "unavailable"
                                    else "ssh_resource_binding_changed")
        assert not ledger.project_jobs(ledger.open_ledger(state).records())


@pytest.mark.parametrize("operation", ["put", "cancel"])
async def test_connection_changed_during_last_remote_operation(env, monkeypatch, operation):
    state, rows, calls = env
    connected(rows[0])
    danger.set_preauthorized_categories(["真实外部作业提交", "取消真实外部作业"])
    original = remote_resources._handler

    async def bridge(s, action, params):
        if action == "put":
            calls.append(action)
            change_binding(rows[0], "user")
            return dict(status="success", sha256=hashlib.sha256(b"input").hexdigest())
        response = await original(s, action, params)
        if action == "lookup" and calls.count("lookup") == 2:
            change_binding(rows[0], "user")
        return response

    monkeypatch.setattr(remote_resources, "_handler", bridge)
    if operation == "put":
        file = state.root / "input"
        file.write_bytes(b"input")
        stage = [dict(src=str(file), dst=dst) for dst in ("a", "b")]
        result = await submit(state, stage_in=stage)
        assert calls.count("put") == 1 and "submit" not in calls
        assert not result["job_submitted"] and "ssh_resource_binding_changed" in result["error"]
    else:
        job = await submit(state)
        result = await control(state, "cancel_job", job["job_id"])
        assert "lookup" in calls and "cancel" not in calls
        assert result["reason"] == "ssh_resource_binding_changed" and result["do_not_resubmit"]
        assert not any(r["kind"] == "job_cancel_requested" for r in ledger.open_ledger(state).records())


@pytest.mark.parametrize("changed", [False, True])
async def test_disabled_account_allows_only_original_job_management(env, monkeypatch, changed):
    state, rows, calls = env
    connected(rows[0])
    danger.set_preauthorized_categories(["真实外部作业提交", "取消真实外部作业"])
    bridge = remote_resources._handler
    seen = []

    async def filtered(s, action, params):
        result = await bridge(s, action, params)
        if action == "list":
            result["resources"] = [
                r for r in rows if r["is_enabled"] or r["id"] == params.get("cleanup_resource_id")
            ]
        else:
            seen.append((action, params.get("expected_binding_sha256")))
        return result

    monkeypatch.setattr(remote_resources, "_handler", filtered)
    binding = (await scope_for(state))["target"].split("@")[1]
    job = await submit(state)
    rows[0]["is_enabled"] = False
    if changed:
        change_binding(rows[0], "host")
    calls.clear()
    assert A not in await discover(state)
    assert (await submit(state, command="echo another"))["reason"] == "ssh_resource_unavailable"
    assert "submit" not in calls and "probe" not in calls
    observed = await control(state, "job_status", job["job_id"])
    stopped = await control(state, "cancel_job", job["job_id"])
    if changed:
        assert observed["reason"] == stopped["reason"] == "ssh_resource_binding_changed"
        assert "lookup" not in calls and "cancel" not in calls
    else:
        assert observed["state"] == "running"
        assert stopped["state"] == "running"  # The supervisor has not confirmed termination yet.
        assert "lookup" in calls and calls.count("cancel") == 1
        assert calls.index("lookup") < calls.index("cancel")
        assert all(expected == binding for _, expected in seen)
