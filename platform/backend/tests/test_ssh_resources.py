"""API, ownership, encrypted credentials and Harness share the same service."""

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app.auth import get_current_user
from app.config import settings
from app.main import app
from app.models.project import Project
from app.models.user import User
from app.services import ssh_resources


@pytest.fixture
def local_ssh(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("The remote supervisor requires a POSIX server")
    remote_home = tmp_path / "remote"
    remote_home.mkdir()
    popen = subprocess.Popen

    def local_popen(argv, *args, **kwargs):
        if isinstance(argv, list) and argv[0] == "ssh":
            # Run the exact command the transport sends without connecting to any host.
            argv = ["/bin/sh", "-c", argv[-1]]
            kwargs["env"] = {**kwargs["env"], "HOME": str(remote_home)}
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", local_popen)
    key = Fernet.generate_key()
    monkeypatch.setattr("app.services.credential_key.master_key", lambda: key)


async def identities(db):
    user = User(
        id=str(uuid4()),
        email=uuid4().hex + "@example.com",
        hashed_password="unused",
        display_name="SSH test",
    )
    project = Project(id=str(uuid4()), name="SSH test", owner_id=user.id)
    db.add_all([user, project])
    await db.commit()
    return user, project


@pytest.mark.asyncio
async def test_api_connect_exec_transfer_jobs_and_bridge(client, db_session, local_ssh):
    user, project = await identities(db_session)
    app.dependency_overrides[get_current_user] = lambda: user
    prefix = "/api/v1/projects/" + project.id + "/resources"
    secret = "short-password-42"
    connected = await client.post(
        prefix + "/ssh/connect", json=dict(host="test-host", password=secret)
    )
    assert connected.status_code == 200, connected.text
    resource = connected.json()["resource"]
    resource_id = resource["id"]
    assert secret not in connected.text and resource["has_secret_reference"]
    vault = ssh_resources._vault_path(resource_id)
    assert secret.encode() not in vault.read_bytes()
    assert vault.stat().st_mode & 0o077 == 0
    reconnected = await client.post(
        prefix + "/ssh/connect", json=dict(host="test-host", password=secret)
    )
    assert reconnected.status_code == 200, reconnected.text
    assert reconnected.json()["resource"]["id"] == resource_id
    listing = await client.get(prefix)
    assert listing.json()[0]["id"] == resource_id
    endpoint = prefix + "/" + resource_id + "/ssh"
    executed = await client.post(endpoint, json=dict(action="exec", command="printf hello"))
    assert executed.status_code == 200, executed.text
    assert executed.json()["stdout"] == "hello"
    failed = await client.post(endpoint, json=dict(action="exec", command="exit 9"))
    assert failed.json()["status"] == "error" and failed.json()["exit_code"] == 9
    submission = await client.post(
        endpoint, json=dict(action="submit", command="sleep 30", idempotency_key="one")
    )
    job_id = submission.json()["job_id"]
    replay = await client.post(
        endpoint, json=dict(action="submit", command="sleep 30", idempotency_key="one")
    )
    assert replay.json()["job_id"] == job_id
    other = await client.post(prefix + "/ssh/connect", json=dict(host="same-account-alias", password=secret))
    assert other.status_code == 200, other.text
    other_resource = other.json()["resource"]["id"]
    assert other_resource != resource_id
    other_endpoint = prefix + "/" + other_resource + "/ssh"
    for action in ("status", "cancel"):
        wrong_scope = await client.post(other_endpoint, json=dict(action=action, job_id=job_id))
        assert wrong_scope.status_code == 502
    other_history = await client.post(other_endpoint, json=dict(action="jobs"))
    assert other_history.json()["jobs"] == []
    rejected = await client.post(
        endpoint, json=dict(action="status", job_id="remote_job#1")
    )
    assert rejected.status_code == 422

    conflict_messages = {
        "zh": "此提交键已绑定到另一份输入清单。",
        "en": "Submission key already belongs to a different input manifest",
    }
    for lang in (None, "zh", "en"):
        bind_legacy = await client.post(
            endpoint,
            json=dict(
                action="submit", command="sleep 30", idempotency_key="one",
                input_manifest_sha256="a" * 64,
            ),
            headers={"X-Interface-Language": lang} if lang else None,
        )
        assert bind_legacy.status_code == 409, bind_legacy.text
        assert bind_legacy.json()["detail"] == {
            "error_code": "input_manifest_conflict",
            "message": conflict_messages[lang or "zh"],
            "resource_id": resource_id,
            "job_id": job_id,
            "existing_input_manifest_sha256": None,
            "requested_input_manifest_sha256": "a" * 64,
        }
    from core import remote_resources, tool_registry
    from core.bootstrap import bootstrap
    from core.state import State

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(remote_resources, "_handler", None)
    try:
        context = {
            key: getattr(settings, key)
            for key in (
                "database_url",
                "platform_data_root",
                "runtime_tenant_id",
                "profile",
                "secret_key",
            )
        }
        ssh_resources.install_worker_bridge(context, user_id=user.id, project_id=project.id)
        # The real worker opens another DB session, so publish the registration.
        await db_session.commit()
        state = State.new(
            node_type="_orchestrator",
            project_id=project.id,
            base_dir=Path(settings.platform_data_root) / "test-runs",
        )
        assert set(await remote_resources.bound_resources(state)) == {resource_id, other_resource}
        from types import SimpleNamespace
        assert await remote_resources.bound_resources(SimpleNamespace(project_id="unbound")) == ()
        result = await remote_resources.call(
            state, "cancel", resource_id=resource_id, job_id=job_id
        )
        assert result["state"] == "cancelled"
        history = await remote_resources.call(state, "jobs", resource_id=resource_id)
        assert any(job["job_id"] == job_id for job in history["jobs"])

        bootstrap()
        bound = await tool_registry.execute(
            "remote_job", state, action="submit", resource_id=resource_id, command="exit 0",
            idempotency_key="bound", input_manifest_sha256="a" * 64,
        )
        assert bound["input_manifest_sha256"] == "a" * 64
        observed = await client.post(
            endpoint, json=dict(action="status", job_id=bound["job_id"])
        )
        assert observed.json()["input_manifest_sha256"] == "a" * 64
        conflict = await tool_registry.execute(
            "remote_job", state, action="submit", resource_id=resource_id, command="exit 0",
            idempotency_key="bound", input_manifest_sha256="b" * 64,
        )
        assert conflict["status"] == "error"
        assert conflict["error"] == {
            "error_code": "input_manifest_conflict",
            "message": conflict_messages["zh"],
            "resource_id": resource_id,
            "job_id": bound["job_id"],
            "existing_input_manifest_sha256": "a" * 64,
            "requested_input_manifest_sha256": "b" * 64,
        }
        text = state.transcript_path.read_text()
        assert resource_id in text and secret not in text
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_experiment_settles_the_registered_ssh_job_with_its_input_binding(
    client, db_session, local_ssh, monkeypatch, tmp_path,
):
    pytest.importorskip("tree_sitter_bash", reason="full worker dependencies required")
    from core import pause_driver, remote_resources, tool_registry
    from core.bootstrap import bootstrap
    from core.state import State
    from nodes.experiment.tools import ledger, run_bootstrap
    from shared.lib import dangerous_commands

    user, project = await identities(db_session)
    app.dependency_overrides[get_current_user] = lambda: user
    prefix = f"/api/v1/projects/{project.id}/resources"
    secret = "short-password-42"
    connected = await client.post(
        f"{prefix}/ssh/connect", json={"host": "test-host", "password": secret}
    )
    assert connected.status_code == 200, connected.text
    resource_id = connected.json()["resource"]["id"]
    await db_session.commit()

    monkeypatch.setattr(remote_resources, "_handler", None)
    monkeypatch.setattr(remote_resources, "_bindings", None)
    # Exercise the worker's actual project authority, with no broader grant.
    monkeypatch.setattr(dangerous_commands, "BYPASS_ENABLED", False)
    monkeypatch.setattr(dangerous_commands, "PREAUTHORIZED_CATEGORIES", set())
    monkeypatch.setattr(pause_driver, "AUTO_APPROVE_ENABLED", True)
    monkeypatch.setattr(pause_driver, "_APPROVAL_POLICY", "unattended")
    context = {key: getattr(settings, key) for key in (
        "database_url", "platform_data_root", "runtime_tenant_id", "profile", "secret_key",
    )}
    ssh_resources.install_worker_bridge(context, user_id=user.id, project_id=project.id)
    bootstrap()
    state = State.new(node_type="experiment", project_id=project.id, base_dir=tmp_path / "runs")
    requirement = "Run the staged script and check its output."
    state.hook_state["node_inputs"] = {
        "experiment_spec": requirement,
        "prereg_assignment": {"kind": "none", "reason": "Operation fixture"},
    }
    await run_bootstrap.establish(state)
    script = state.root / "produce.py"
    script.write_text("from pathlib import Path\nPath('result.txt').write_text('fresh result')\n")

    resources = await tool_registry.execute("discover_resources", state, save_artifact=False)
    available = {row["resource_id"]: row for row in resources["project_resources"]}
    assert available[resource_id]["new_job_approval"] == "project_bound", resources
    result = await tool_registry.execute(
        "submit_job", state, scheduler="ssh", resource_id=resource_id, dry_run=False,
        command=f"python3 produce.py {secret}", output_paths=["result.txt"], foreground_wait_s=5,
        stage_in=[{"src": str(script), "dst": "produce.py"}],
    )
    assert result.get("state") == "succeeded", result
    path = Path(result["output_collection"]["files"][0]["path"])
    assert path.read_text() == "fresh result"
    intent = next(row for row in ledger.open_ledger(state).records() if row["kind"] == "intent")
    assert intent["submit_authority"] == "project_bound"
    status = await client.post(f"{prefix}/{resource_id}/ssh", json={
        "action": "status", "job_id": result["job_id"],
    })
    assert status.status_code == 200, status.text
    digest = intent["ssh_request"]["input_manifest_sha256"]
    assert len(digest) == 64 and status.json()["input_manifest_sha256"] == digest
    assert secret not in status.text
    assert "REDACTED" in status.json()["command"]
    lookup = {
        "action": "lookup", "idempotency_key": intent["nonce"],
        "command": intent["ssh_request"]["command"], "cwd": intent["ssh_request"]["cwd"],
        "timeout": intent["ssh_request"]["timeout"], "input_manifest_sha256": digest,
    }
    endpoint = f"{prefix}/{resource_id}/ssh"
    observed = await client.post(endpoint, json=lookup)
    assert observed.status_code == 200 and observed.json()["job_id"] == result["job_id"]
    for mismatch in (
        {"command": "exit 0"}, {"cwd": "other"}, {"timeout": lookup["timeout"] + 1},
        {"input_manifest_sha256": "f" * 64}, {"idempotency_key": "never-launched"},
    ):
        rejected = await client.post(endpoint, json={**lookup, **mismatch})
        assert rejected.status_code == 502
    listed = await client.post(endpoint, json={"action": "jobs"})
    assert [row["job_id"] for row in listed.json()["jobs"]].count(result["job_id"]) == 1
    closure = await tool_registry.execute(
        "finish", state, outcome="success", summary=requirement,
        verification=[{
            "requirement": requirement, "checks": [{"kind": "file", "path": str(path)}],
        }],
    )
    assert closure["status"] == "success", closure


@pytest.mark.asyncio
async def test_credentials_cannot_be_retargeted_or_inherited(db_session, local_ssh):
    user, project = await identities(db_session)
    connected = await ssh_resources.connect(
        db_session, user, project.id, host="original", password="a-secret"
    )
    rid = connected["resource"]["id"]
    from app.models.resource import ProjectResource

    resource = await db_session.get(ProjectResource, rid)
    other = User(
        id=str(uuid4()),
        email=uuid4().hex + "@example.com",
        hashed_password="x",
        display_name="Other",
    )
    with pytest.raises(HTTPException) as forbidden:
        ssh_resources._transport(resource, other)
    assert forbidden.value.status_code == 403
    resource.config = {**resource.config, "ssh": {"host": "attacker"}}
    with pytest.raises(HTTPException) as retarget:
        ssh_resources._transport(resource, user)
    assert retarget.value.status_code == 409
    resource.config = {**resource.config, "ssh": {"host": "original"}}
    resource.secret_ref = None
    with pytest.raises(HTTPException) as removed:
        ssh_resources._transport(resource, user)
    assert removed.value.status_code == 409


@pytest.mark.asyncio
async def test_disabled_resource_stops_new_work_but_allows_cleanup(db_session, local_ssh):
    user, project = await identities(db_session)
    connected = await ssh_resources.connect(db_session, user, project.id, host="test-host")
    rid = connected["resource"]["id"]
    job = await ssh_resources.operate(
        db_session, user, project.id, rid, "submit", command="sleep 30", idempotency_key="cancel"
    )
    from app.models.resource import ProjectResource

    resource = await db_session.get(ProjectResource, rid)
    resource.is_enabled = False
    with pytest.raises(HTTPException) as disabled:
        await ssh_resources.operate(db_session, user, project.id, rid, "exec", command="echo no")
    assert disabled.value.status_code == 409
    cancelled = await ssh_resources.operate(
        db_session, user, project.id, rid, "cancel", job_id=job["job_id"]
    )
    assert cancelled["state"] == "cancelled"


def test_worker_socket_path_does_not_enter_app_settings(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    context = {
        key: getattr(settings, key)
        for key in (
            "database_url",
            "platform_data_root",
            "runtime_tenant_id",
            "profile",
            "secret_key",
        )
    }
    code = """import os
from core.platform_services import bind_worker,DELIVERY_ENV
bind_worker(user_id='user',project_id='project')
assert DELIVERY_ENV not in os.environ
assert os.environ['HARNESS_CONTROL_SOCKET'].endswith('.sock')
print('bound')
"""
    process = subprocess.run(
        [sys.executable, "-c", code],
        text=True,
        capture_output=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "HARNESS_CONTROL_SOCKET": str(tmp_path / "worker.sock"),
            "HARNESS_PLATFORM_RUNTIME": json.dumps(context),
            "PYTHONPATH": os.pathsep.join((str(repo), str(repo / "platform/backend"))),
        },
    )
    assert process.returncode == 0, process.stderr
    assert process.stdout.strip() == "bound"


@pytest.mark.asyncio
async def test_worker_can_manage_disabled_account_only_at_original_binding(
    db_session, local_ssh, monkeypatch
):
    from core import remote_resources

    from app.models.resource import ProjectResource

    user, project = await identities(db_session)
    connected = await ssh_resources.connect(db_session, user, project.id, host="test-host")
    row = connected["resource"]
    rid = row["id"]
    resource = await db_session.get(ProjectResource, rid)
    job = await ssh_resources.operate(
        db_session, user, project.id, rid, "submit", command="sleep 30", idempotency_key="old"
    )
    resource.is_enabled = False
    await db_session.flush()

    async def dispatch(action, **params):
        return await ssh_resources.dispatch(db_session, user, project.id, action, **params)

    assert (await dispatch("list"))["resources"] == []
    assert (await dispatch("list", cleanup_resource_id="unrelated"))["resources"] == []
    (original,) = (await dispatch("list", cleanup_resource_id=rid))["resources"]
    assert original["id"] == rid and not original["is_enabled"]
    binding = remote_resources.ssh_binding_sha256(row)
    bound = dict(resource_id=rid, expected_binding_sha256=binding)
    for action, params in [
        ("exec", {"command": "echo no"}),
        ("submit", {"command": "echo no", "idempotency_key": "new"}),
        ("get", {"path": "output.txt"}),
        ("put", {"path": "input.txt", "content_base64": "YQ=="}),
    ]:
        with pytest.raises(HTTPException) as error:
            await dispatch(action, **bound, **params)
        assert error.value.status_code == 409
    assert (await dispatch("lookup", command="sleep 30", idempotency_key="old", **bound))[
        "job_id"
    ] == job["job_id"]
    assert (await dispatch("cancel", job_id=job["job_id"], **bound))["state"] == "cancelled"

    # The account can change after the worker's last metadata read.
    resource.is_enabled = True
    resource.endpoint = "ssh://replacement"
    await db_session.flush()
    monkeypatch.setattr(
        ssh_resources, "_transport", lambda *_: pytest.fail("opened replacement connection")
    )
    for action, params in [
        ("probe", {}),
        ("exec", {"command": "echo no"}),
        ("submit", {"command": "echo no", "idempotency_key": "new"}),
        ("lookup", {"command": "sleep 30", "idempotency_key": "old"}),
        ("status", {"job_id": job["job_id"]}),
        ("cancel", {"job_id": job["job_id"]}),
        ("get", {"path": "output.txt"}),
        ("put", {"path": "input.txt", "content_base64": "YQ=="}),
    ]:
        with pytest.raises(HTTPException) as error:
            await dispatch(action, **bound, **params)
        assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_failed_connection_belongs_to_one_attempt_and_never_replaces_account(
    client, db_session, local_ssh, monkeypatch, caplog
):
    user, project = await identities(db_session)
    app.dependency_overrides[get_current_user] = lambda: user
    endpoint = f"/api/v1/projects/{project.id}/resources/ssh/connect"
    launch = subprocess.Popen
    accounts = []

    def connect(argv, *args, **kwargs):
        if argv[0] == "ssh":
            account = argv[argv.index("-l") + 1]
            accounts.append(account)
            if account == "unavailable":
                raise FileNotFoundError("ssh")
            if account == "old":
                argv = [
                    sys.executable, "-c",
                    "import sys; print('private server banner', file=sys.stderr); sys.exit(255)",
                ]
        return launch(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", connect)

    async def register(account, **extra):
        return await client.post(endpoint, json=dict(host="test-host", user_name=account, **extra))

    missing_client = await register("unavailable")
    no_password = await register("old")
    password = await register("old", password="attempt-only-secret")
    assert {r.status_code for r in (missing_client, no_password, password)} == {502}
    assert len({r.json()["detail"] for r in (missing_client, no_password, password)}) == 3
    assert "OpenSSH" in missing_client.json()["detail"]
    for value in ("private server banner", "attempt-only-secret"):
        assert value not in no_password.text + password.text + caplog.text
    connected = await register("new", password="new-fixture-secret")
    assert connected.status_code == 200
    resource = connected.json()["resource"]
    assert resource["config"]["ssh"]["user"] == "new"
    failed_again = await register("old")
    assert failed_again.status_code == 502
    from app.models.resource import ProjectResource

    saved = await db_session.get(ProjectResource, resource["id"], populate_existing=True)
    assert saved.config["ssh"]["user"] == "new"
    assert accounts == ["unavailable", "old", "old", "new", "old"]
