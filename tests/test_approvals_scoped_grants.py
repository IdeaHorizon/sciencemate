"""Scoped session approval grants & mismatch explanation (#1498)."""

from __future__ import annotations

import json

import pytest

from core import approvals, capability_grants as grants, pause, tool_registry
from core.state import State
from shared.lib import dangerous_commands as danger


@pytest.fixture
def scoped_env(tmp_path, monkeypatch):
    monkeypatch.setattr(danger, "BYPASS_ENABLED", False)
    monkeypatch.setattr(danger, "PREAUTHORIZED_CATEGORIES", set())
    pause.clear_all()
    executed: list[tuple[str, str, str, str]] = []

    async def submit_probe(*, state, kind="external_job_submit", scheduler="slurm", target="ssh:clusterA", job="j1", **_):
        key = json.dumps({"kind": kind, "scheduler": scheduler, "target": target, "job": job}, sort_keys=True)
        if not danger.is_confirmed(state, key):
            return danger.build_pause_payload(
                state,
                tool="scoped_submit_probe",
                text=key,
                category="真实外部作业提交",
                preview=f"{scheduler} {target} {job}",
                reusable_scope={"kind": kind, "scheduler": scheduler, "target": target},
            )
        executed.append((kind, scheduler, target, job))
        return {"status": "success", "job": job}

    tool_registry.register_tool(
        tool_registry.ToolDefinition(
            name="scoped_submit_probe",
            description="Scoped approval test tool",
            parameters_schema={
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "scheduler": {"type": "string"},
                    "target": {"type": "string"},
                    "job": {"type": "string"},
                },
            },
        ),
        submit_probe,
    )
    state = State.new("experiment", tmp_path / "runs", session_id="sess-1498", project_id="proj-1")
    yield state, executed, tmp_path / "runs"
    pause.clear_all()


@pytest.mark.asyncio
async def test_one_shot_approve_stays_single_use_while_approve_session_covers_matching_scope(scoped_env):
    state, executed, runs_dir = scoped_env

    # 1. One-shot approve does NOT grant subsequent jobs in same scope
    state.hook_state["_current_tool_call_id_being_executed"] = "call-1"
    r1 = await tool_registry.execute("scoped_submit_probe", state, job="j1")
    assert r1["status"] == "pause"
    offer1 = r1["pause_event"]
    choice_ids = [c["id"] for c in offer1["option_details"]]
    assert choice_ids == ["approve", "deny", "approve_session"]
    assert "尚未授予" in offer1["context"]

    rec1 = approvals.decide(state, offer1, "approve")
    res1 = await approvals.run_approved(state, rec1["operation_id"])
    assert res1 == {"status": "success", "job": "j1"}

    state.hook_state["_current_tool_call_id_being_executed"] = "call-2"
    r2 = await tool_registry.execute("scoped_submit_probe", state, job="j2")
    assert r2["status"] == "pause"

    # 2. Choosing approve_session executes j2 and auto-authorizes j3 in same scope
    rec2 = approvals.decide(state, r2["pause_event"], "approve_session")
    res2 = await approvals.run_approved(state, rec2["operation_id"])
    assert res2 == {"status": "success", "job": "j2"}

    state.hook_state["_current_tool_call_id_being_executed"] = "call-3"
    res3 = await tool_registry.execute("scoped_submit_probe", state, job="j3")
    assert res3 == {"status": "success", "job": "j3"}

    # 3. Inherited by a second child run in the same session -> zero pause!
    child2 = State.new("experiment", runs_dir, session_id="sess-1498", project_id="proj-1")
    approvals.inherit_session_grants(child2, state)
    child2.hook_state["_current_tool_call_id_being_executed"] = "call-4"
    res4 = await tool_registry.execute("scoped_submit_probe", child2, job="j4")
    assert res4 == {"status": "success", "job": "j4"}

    # 4. Different target -> pauses AND clearly explains why prior grant did not cover it
    child2.hook_state["_current_tool_call_id_being_executed"] = "call-5"
    r5 = await tool_registry.execute("scoped_submit_probe", child2, target="ssh:clusterB", job="j5")
    assert r5["status"] == "pause"
    assert "目标不同" in r5["pause_event"]["context"]
    assert "ssh:clusterA" in r5["pause_event"]["context"]
    assert "ssh:clusterB" in r5["pause_event"]["context"]

    # 5. Different kind (cancel_job) -> pauses AND explains why
    child2.hook_state["_current_tool_call_id_being_executed"] = "call-6"
    r6 = await tool_registry.execute("scoped_submit_probe", child2, kind="cancel_job", job="j6")
    assert r6["status"] == "pause"
    assert "不包含本次操作类型" in r6["pause_event"]["context"]

    # 6. Different session never inherits grants
    other_session = State.new("experiment", runs_dir, session_id="sess-other", project_id="proj-1")
    approvals.inherit_session_grants(other_session, state)
    other_session.hook_state["_current_tool_call_id_being_executed"] = "call-7"
    r7 = await tool_registry.execute("scoped_submit_probe", other_session, job="j7")
    assert r7["status"] == "pause"


@pytest.mark.asyncio
async def test_egress_host_approve_session_grants_exact_host_to_descendants_never_wildcard(tmp_path, monkeypatch):
    monkeypatch.setattr(danger, "BYPASS_ENABLED", False)
    monkeypatch.setattr(danger, "PREAUTHORIZED_CATEGORIES", set())
    state = State.new("experiment", tmp_path / "runs", session_id="sess-net", project_id="p1")
    state.hook_state["_current_tool_call_id_being_executed"] = "net-1"

    async def fetch_probe(*, state, host="data.example.org", **_):
        if not grants.is_granted(state, host):
            return grants.request_network_grant(state, host, reason="fetch benchmark data")
        return {"status": "success", "host": host}

    tool_registry.register_tool(
        tool_registry.ToolDefinition(
            name="scoped_net_probe",
            description="Network session grant probe",
            parameters_schema={"type": "object", "properties": {"host": {"type": "string"}}},
        ),
        fetch_probe,
    )
    paused = await tool_registry.execute("scoped_net_probe", state, host="data.example.org")
    assert paused["status"] == "pause"
    # recommended_option_index stays 1 (deny) even with 3rd approve_session option
    assert paused["pause_event"]["recommended_option_index"] == 1
    assert [c["id"] for c in paused["pause_event"]["option_details"]] == [
        "approve",
        "deny",
        "approve_session",
    ]
    rec = approvals.decide(state, paused["pause_event"], "approve_session")
    res = await approvals.run_approved(state, rec["operation_id"])
    assert res == {"status": "success", "host": "data.example.org"}

    # Descendant in same session inherits exact host with zero pause
    child = State.new("experiment", tmp_path / "runs", session_id="sess-net", project_id="p1")
    grants.inherit_network_grants(child, state)
    approvals.inherit_session_grants(child, state)
    child.hook_state["_current_tool_call_id_being_executed"] = "net-2"
    res2 = await tool_registry.execute("scoped_net_probe", child, host="data.example.org")
    assert res2 == {"status": "success", "host": "data.example.org"}

    # Subdomain / different host STILL pauses (no wildcard!)
    child.hook_state["_current_tool_call_id_being_executed"] = "net-3"
    res3 = await tool_registry.execute("scoped_net_probe", child, host="sub.data.example.org")
    assert res3["status"] == "pause"
    assert "主机不同" in res3["pause_event"]["context"]
