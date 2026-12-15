"""Regression for a denied download retried in unattended mode and an offline cache."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from core import (
    approvals,
    capabilities,
    capability_grants,
    executor,
    offline_resources,
    pause_driver,
)
from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "hf"))
    monkeypatch.setenv("HARNESS_GRANTS_FILE", str(tmp_path / "site" / "grants.yaml"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "operator")
    monkeypatch.setattr(capabilities, "_cache", None)
    bootstrap()
    return State.new("experiment", tmp_path / "states", project_id="project", session_id="session")


def _entry(**extra):
    return {
        "project_id": "project",
        "node_type": "experiment",
        "execution_target": "local",
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        **extra,
    }


def _source(**extra):
    return {**_entry(kind="egress_host", host="hf-mirror.com"), **extra}


def test_effective_authority_is_exact_scoped_live_and_never_a_checkpoint_copy(context, tmp_path):
    state = context
    parent = State.new(
        "_orchestrator", tmp_path / "states", project_id="project", session_id="session"
    )
    parent.hook_state["preauthorized_egress_hosts"] = ["hf-mirror.com"]
    executor._inherit_network_grants(state, parent)
    assert not capability_grants.is_granted(state, "hf-mirror.com")
    capabilities.write_grants_file({"operator": [_source()]})
    assert capability_grants.is_granted(state, "https://hf-mirror.com/v1")
    assert not capability_grants.is_granted(state, "cdn.hf-mirror.com")
    assert not capability_grants.is_granted(parent, "hf-mirror.com")
    assert "hf-mirror.com" not in str(capabilities.render_compute_section())
    assert capability_grants.grants_ledger(state)[0]["source"] == "operator"
    # The real fetcher's decision, including a redirect, uses current authority.
    from nodes.experiment.tools.resource_fetch import _egress_access_decision

    assert _egress_access_decision(state, "https://hf-mirror.com")["allowed"]
    capabilities.write_grants_file({"operator": []})
    assert not _egress_access_decision(state, "https://hf-mirror.com")["allowed"]
    assert "network_grants" not in state.hook_state


@pytest.mark.parametrize(
    "change",
    [
        {"project_id": "other"},
        {"node_type": "analysis"},
        {"execution_target": "ssh:cluster"},
        {"task_contract_digest": "unrelated"},
        {"expires_at": "2020-01-01T00:00:00+00:00"},
    ],
)
def test_sources_only_apply_to_the_declared_scope(context, change):
    capabilities.write_grants_file({"operator": [_source(**change)]})
    assert not capability_grants.is_granted(context, "hf-mirror.com")


@pytest.mark.parametrize(
    "bad",
    [
        {"expires_at": "2040-01-01"},
        {"host": "*.example.org"},
        {"host": "https://example.org"},
        {"host": "example.org?@other.org"},
        {"not_a_scope": "other"},
        {"project_id": "*"},
    ],
)
def test_malformed_declarations_cannot_expand_authority(context, bad):
    with pytest.raises(ValueError):
        capabilities.write_grants_file({"operator": [_source(**bad)]})
    assert capability_grants.granted_hosts(context) == ()


@pytest.mark.asyncio
async def test_only_repeated_unattended_denials_collapse_even_after_reopen(context, monkeypatch):
    from core.conversation_store import restore_snapshot, state_snapshot

    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", True)
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", "unattended")
    host = "hf-mirror.com"
    card = (await execute("request_network_access", context, host=host, reason="download"))[
        "pause_event"
    ]
    op = approvals.decide(context, card, "deny", answered_by="auto")
    await approvals.run_approved(context, op["operation_id"])
    restored = State(
        run_id=context.run_id,
        node_type=context.node_type,
        root=context.root,
        project_id=context.project_id,
        session_id=context.session_id,
    )
    restore_snapshot(restored, state_snapshot(context))
    retry = await execute(
        "request_network_access", restored, host="https://HF-MIRROR.COM/data", reason="try again"
    )
    assert retry["error_code"] == "approval_denied" and not retry["executed"]
    assert len(restored.hook_state["blockers"]) == 1
    assert retry["blocker_id"] == restored.hook_state["blockers"][0]["blocker_id"]
    other = await execute(
        "request_network_access", restored, host="cdn.hf-mirror.com", reason="redirect"
    )
    assert other["status"] == "pause"
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", "assisted")
    assert (await execute("request_network_access", restored, host=host, reason="manual"))[
        "status"
    ] == "pause"
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", "unattended")
    capabilities.write_grants_file({"operator": [_source()]})
    assert (await execute("request_network_access", restored, host=host, reason="after grant"))[
        "already_granted"
    ]


@pytest.mark.asyncio
async def test_verified_weight_inventory_checks_bytes_and_mount_scope(
    context, tmp_path, monkeypatch
):
    import threading

    main_thread = threading.get_ident()
    original = hashlib.file_digest
    threads = []

    def track(*args, **kwargs):
        threads.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(hashlib, "file_digest", track)
    path = tmp_path / "model.bin"
    path.write_bytes(b"weights")
    row = _entry(
        kind="model_weight",
        model="tiny",
        path=str(path),
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    capabilities.write_grants_file({"operator": [row]})
    assert offline_resources.verified_weights(context) == []
    context.sandbox_manifest = {"mounts": [{"path": str(path), "mode": "ro"}]}
    await offline_resources.prepare_weights(context)
    assert offline_resources.verified_weights(context)[0]["model"] == "tiny"
    assert len(threads) == 1 and threads[0] != main_thread
    path.write_bytes(b"changed")
    assert offline_resources.verified_weights(context) == []


def test_resources_are_in_the_actual_startup_prompt(context):
    from core.context_engine import build_messages
    from core.harness import NodeHarness

    capabilities.write_grants_file({"operator": [_source()]})
    harness = NodeHarness(node_type="experiment", system_prompt="Experiment", tools=[])
    context.tokens_limit = 1_000
    context.tokens_used = 24
    prompt = build_messages(harness, context, {})[0].content
    assert "hf-mirror.com" in prompt and '"tokens_remaining":976' in prompt
    assert '"verified_weight_files":[]' in prompt and '"disk_bytes":' in prompt
    assert "task_resources" in context.hook_state["_startup_injection_manifest"]["system"]


def test_preupgrade_dispatch_declaration_dies_on_restore(context):
    host = "hf-mirror.com"
    grant = capability_grants.NetworkGrant(
        host=host,
        reason="legacy",
        asked_by_run_id=context.run_id,
        scope="descendants",
        source="dispatch",
        basis="dispatch_preauthorized:old-run",
    )
    context.hook_state["network_grants"] = {host: grant.as_dict()}
    assert not capability_grants.is_granted(context, host)


def test_workspace_registry_and_task_download_prohibition_never_delegate_authority(
    context, monkeypatch
):
    from core import task_constraints

    capabilities.write_grants_file({"operator": [_source()]})
    with monkeypatch.context() as patch:
        patch.setenv("HARNESS_GRANTS_FILE", str(context.root / "grants.yaml"))
        capabilities.write_grants_file({"operator": [_source()]})
        assert not capability_grants.is_granted(context, "hf-mirror.com")
    assert capability_grants.is_granted(context, "hf-mirror.com")
    task_constraints.save(context, task_constraints.TaskConstraints(external_download=False))
    assert not capability_grants.is_granted(context, "hf-mirror.com")
    facts = offline_resources.snapshot(context)
    assert (
        not facts["external_download"]
        and not facts["exact_hosts"]
        and not facts["download_domains"]
    )


def test_snapshot_clamps_hardware_to_remaining_reservations_and_closeout(context):
    from core import resource_budget

    resource_budget.declare(context, {"core_hours": 5, "concurrent_jobs": 1, "disk_bytes": 20})
    resource_budget.reserve(context, job_key="test", cores=2, walltime_hours=1, disk_bytes=13)
    context.research_deadline = {
        "closeout_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    }
    facts = offline_resources.snapshot(context)
    assert facts["budget_remaining"] == {"core_hours": 3, "concurrent_jobs": 0, "disk_bytes": 7}
    assert 0 < facts["command_walltime_seconds"] <= 60
    assert facts["disk_bytes"] == 7


def test_unreadable_machine_preserves_policy_and_marks_capacity_unknown(context, monkeypatch):
    from shared.lib import hostinfo

    monkeypatch.setattr(hostinfo, "available_cpus", lambda: None)
    monkeypatch.setattr(hostinfo, "memory", lambda: hostinfo.Memory(None, None))
    monkeypatch.setattr(hostinfo, "disk", lambda _: hostinfo.Disk(None, None))
    capabilities.write_grants_file({"operator": [_source()]})
    facts = offline_resources.snapshot(context)
    assert facts["exact_hosts"] == ["hf-mirror.com"]
    assert facts["disk_bytes"] is facts["memory_bytes"] is facts["cpu_limit"] is None
