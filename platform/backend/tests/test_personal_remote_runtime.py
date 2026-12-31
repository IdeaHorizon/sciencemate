"""Personal desktops connect over real SSH to a real, independently running backend."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tarfile
from pathlib import Path
from uuid import uuid4

import asyncssh
import httpx
import pytest

from app.config import settings
from app.services import project_homes
from app.services import remote_servers as store
from app.services.other_homes import ThereIsNoSuchHomeError
from app.services.remote_relay import RuntimeAuthentication, destination
from app.services.remote_transport import HostKeyRequiredError, connect, provision, tunnels
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401

REPO = Path(__file__).resolve().parents[3]
TOKEN = "test-runtime-device-token"
PASSWORD = "test-ssh-password"


@pytest.fixture(autouse=True)
def private_test_credentials(monkeypatch):
    from cryptography.fernet import Fernet

    from app.services import credential_key

    key = Fernet.generate_key()
    monkeypatch.setattr(credential_key, "master_key", lambda: key)
    monkeypatch.setattr(settings, "remote_runtime_token", "")


@pytest.fixture
async def ssh_server(tmp_path):
    key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    private_key = tmp_path / "id_ed25519"
    private_key.write_bytes(client_key.export_private_key())
    commands = []

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return username == "researcher" and password == PASSWORD

        def validate_public_key(self, username, public_key):
            return username == "researcher" and public_key == client_key.convert_to_public()

        def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
            return dest_host == "127.0.0.1"

    async def execute(process):
        commands.append(process.command)
        proc = await asyncio.create_subprocess_shell(
            process.command,
            cwd=tmp_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        process.stdout.write(out.decode())
        process.stderr.write(err.decode())
        process.exit(proc.returncode)

    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[key],
        server_factory=Server,
        process_factory=execute,
        sftp_factory=asyncssh.SFTPServer,
    )
    record = {
        "id": store.PREFIX + str(uuid4()),
        "name": "Lab server",
        "host": "127.0.0.1",
        "port": server.sockets[0].getsockname()[1],
        "username": "researcher",
        "auth_method": "key",
        "identity_file": str(private_key),
        "fingerprint": key.get_fingerprint("sha256"),
        "runtime_port": 1,
        "version": "test",
        "service_manager": "systemd",
    }
    try:
        yield record, server, commands
    finally:
        await tunnels.close()
        server.close()
        await server.wait_closed()


@pytest.fixture(scope="module")
async def real_backend(tmp_path_factory):
    root = tmp_path_factory.mktemp("independent-remote-runtime")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = {
        **os.environ,
        "PLATFORM_PROFILE": "personal",
        "PLATFORM_DATA_ROOT": str(root / "data"),
        "HARNESS_FRAMEWORK_HOME": str(root / "data"),
        "REMOTE_RUNTIME_TOKEN": TOKEN,
        "HARNESS_ROOT": str(REPO),
        "HARNESS_BRIDGE_ENABLED": "false",
        "DATABASE_URL": f"sqlite+aiosqlite:///{root}/data/db.sqlite",
        "STATIC_UI_ROOT": "",
    }
    log = (root / "backend.log").open("w")
    process = subprocess.Popen(
        [sys.executable, "-m", "app.launcher", "start", "--port", str(port), "--no-browser"],
        cwd=REPO / "platform/backend",
        env=env,
        stdout=log,
        stderr=log,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            for _ in range(200):
                try:
                    response = await client.get(
                        url + "/api/v1/remote-runtime", headers={"Authorization": f"Bearer {TOKEN}"}
                    )
                    if response.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if process.poll() is not None:
                    pytest.fail((root / "backend.log").read_text()[-6000:])
                await asyncio.sleep(0.1)
            else:
                pytest.fail((root / "backend.log").read_text()[-6000:])
        runtime = {"url": url, "port": port, "root": root, "process": process}

        async def restart():
            nonlocal process
            arguments = process.args
            process.terminate()
            await asyncio.to_thread(process.wait, 15)
            process = subprocess.Popen(
                arguments,
                cwd=REPO / "platform/backend",
                env=env,
                stdout=log,
                stderr=log,
            )
            runtime["process"] = process
            async with httpx.AsyncClient(trust_env=False) as client:
                for _ in range(200):
                    try:
                        response = await client.get(
                            url + "/api/v1/remote-runtime",
                            headers={"Authorization": f"Bearer {TOKEN}"},
                        )
                        if response.status_code == 200:
                            return
                    except httpx.HTTPError:
                        pass
                    if process.poll() is not None:
                        pytest.fail((root / "backend.log").read_text()[-6000:])
                    await asyncio.sleep(0.1)
            pytest.fail("Restarted backend did not become ready")

        runtime["restart"] = restart
        yield runtime
    finally:
        process.terminate()
        await asyncio.to_thread(process.wait, 15)
        log.close()


async def test_unknown_fingerprint_requires_confirmation_and_pins_the_accepted_key(ssh_server):
    record, _, _ = ssh_server
    unknown = {**record, "fingerprint": None}
    with pytest.raises(HostKeyRequiredError) as refused:
        await connect(unknown, {})
    assert refused.value.fingerprint == record["fingerprint"]
    connection, observed = await connect(record, {})
    assert observed == record["fingerprint"]
    connection.close()
    await connection.wait_closed()
    with pytest.raises(ThereIsNoSuchHomeError, match="指纹"):
        await connect({**record, "fingerprint": "SHA256:some-other-machine"}, {})


async def test_password_authentication_and_reconnection_require_a_password(ssh_server):
    record, _, _ = ssh_server
    password_record = {**record, "auth_method": "password", "identity_file": ""}
    with pytest.raises(ThereIsNoSuchHomeError) as expired:
        await connect(password_record, {})
    assert expired.value.status == 401
    connection, _ = await connect(password_record, {"password": PASSWORD})
    connection.close()
    await connection.wait_closed()


def test_credential_storage_is_private_and_metadata_never_contains_secrets(tmp_path):
    record = {"id": store.PREFIX + str(uuid4()), "name": "Private lab", "host": "lab"}
    secrets = {"api_token": TOKEN, "password": PASSWORD, "passphrase": "secret-phrase"}
    store.save(record, secrets, remember_secret=False)
    assert TOKEN not in json.dumps(store.all_servers())
    assert PASSWORD not in store._path(record["id"], ".enc").read_text()
    assert store._path(record["id"], ".enc").stat().st_mode & 0o777 == 0o600
    store._session_credentials.clear()
    assert store.credentials_for(record["id"]) == {"api_token": TOKEN}
    store.save(record, secrets, remember_secret=True)
    store._session_credentials.clear()
    assert store.credentials_for(record["id"]) == secrets


async def test_a_real_remote_project_uses_server_folders_and_survives_desktop_disconnect(
    ssh_server,
    real_backend,
    runtime_client,  # noqa: F811
):
    record, _, commands = ssh_server
    record["runtime_port"] = real_backend["port"]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    headers = _headers(token)
    listing = await client.get(
        "/api/v1/projects/folders", headers={**headers, "X-Remote-Server": record["id"]}
    )
    assert listing.status_code == 200, listing.text
    assert listing.json()["available"] is True
    chosen = real_backend["root"] / "My remote research"
    created = await client.post(
        "/api/v1/projects/",
        headers=headers,
        json={"name": "Long study", "home": record["id"], "root_folder": str(chosen)},
    )
    assert created.status_code == 201, created.text
    project = created.json()
    assert project["home"]["kind"] == "remote"
    assert project["root_folder"] == str(chosen)
    assert (chosen / "PROJECT.md").is_file()
    assert project_homes.where_this_project_lives(project["id"]) == record["id"]
    assert not (Path(settings.platform_data_root) / "repositories" / project["id"]).exists()
    info = await client.get(f"/api/v1/projects/{project['id']}", headers=headers)
    assert info.status_code == 200, info.text
    await tunnels.close()  # What closing the desktop actually does.
    assert real_backend["process"].poll() is None
    assert not commands  # A tunnel disconnect sends no remote stop or cancel commands.
    restarted_desktop = await client.get(f"/api/v1/projects/{project['id']}", headers=headers)
    assert restarted_desktop.status_code == 200
    assert restarted_desktop.json()["root_folder"] == str(chosen)


async def test_project_is_visible_when_creation_is_acknowledged(runtime_client):  # noqa: F811
    from sqlalchemy import select

    from app.main import app
    from app.models.project import Project

    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    name = "Read immediately after create"

    async def observe_response(scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.start" and message["status"] == 201:
                async with factory() as reader:
                    assert await reader.scalar(select(Project.id).where(Project.name == name))
            await send(message)

        await app(scope, receive, observe)

    transport = httpx.ASGITransport(app=observe_response)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as observed:
        response = await observed.post("/api/v1/projects/", headers=headers, json={"name": name})
    assert response.status_code == 201, response.text


async def test_session_is_visible_when_creation_is_acknowledged(runtime_client):  # noqa: F811
    from sqlalchemy import select

    from app.main import app
    from app.models.execution import SessionProjection

    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    project = await client.post(
        "/api/v1/projects/", headers=headers, json={"name": "Session visibility"}
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]

    async def observe_response(scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.start" and message["status"] == 201:
                async with factory() as reader:
                    assert await reader.scalar(
                        select(SessionProjection.session_id).where(
                            SessionProjection.project_id == project_id
                        )
                    )
            await send(message)

        await app(scope, receive, observe)

    transport = httpx.ASGITransport(app=observe_response)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as observed:
        response = await observed.post(
            f"/api/v1/projects/{project_id}/sessions",
            headers=headers,
            json={"title": "Read immediately"},
        )
    assert response.status_code == 201, response.text


async def test_project_recommendations_read_context_over_real_ssh_without_moving_the_project(
    ssh_server, real_backend, monkeypatch,
):
    from app.models.user import User
    from app.services.feed import project_context

    record, _, commands = ssh_server
    record["runtime_port"] = real_backend["port"]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    monkeypatch.setattr(project_context.assembly, "can_choose_project_folders", lambda: True)
    created = await store.ask(record["id"], "POST", "/api/v1/projects/", json={
        "name": "Remote vortex study", "research_domain": "physics",
        "description": "Quantum turbulence and vortex reconnection",
    })
    user = User(
        id=str(uuid4()), email="feed-runtime@test.local", display_name="Reader", hashed_password="x"
    )
    await project_context.refresh_remote_projects(user)
    cached = project_context.cached_remote_projects(user)
    matching = [row for row in cached if row.id == created["id"]]
    assert len(matching) == 1
    assert matching[0].description == "Quantum turbulence and vortex reconnection"
    assert matching[0].home == record["id"]
    assert not (Path(settings.platform_data_root) / "repositories" / created["id"]).exists()
    await tunnels.close()
    assert real_backend["process"].poll() is None and not commands
    assert [row.id for row in project_context.cached_remote_projects(user)] == [
        row.id for row in cached
    ]


async def test_headless_runtime_requires_the_device_token(real_backend):
    async with httpx.AsyncClient(base_url=real_backend["url"], trust_env=False) as client:
        assert (await client.get("/api/v1/projects/")).status_code == 401
        assert (
            await client.get("/api/v1/remote-runtime", headers={"Authorization": "Bearer wrong"})
        ).status_code == 401
        correct = await client.get(
            "/api/v1/remote-runtime", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert correct.status_code == 200
        assert correct.json()["personal"] is True


async def test_a_real_backend_restarts_with_a_session_in_the_chosen_remote_root(
    ssh_server,
    real_backend,
):
    record, _, _ = ssh_server
    record["runtime_port"] = real_backend["port"]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    chosen = real_backend["root"] / "restartable-research"
    project = await store.create_project(
        record["id"], {"name": "Restart with a chosen folder", "root_folder": str(chosen)}, "en"
    )
    backend = await store.ask(
        record["id"],
        "POST",
        "/api/v1/settings/model-backends",
        json={"provider": "demo", "display_name": "Restart test", "model": "restart-test"},
    )
    session = await store.ask(
        record["id"],
        "POST",
        f"/api/v1/projects/{project['id']}/sessions",
        json={"title": "A durable session", "model_backend_id": backend["id"]},
    )
    pending = await store.ask(
        record["id"],
        "POST",
        f"/api/v1/projects/{project['id']}/sessions",
        json={"title": "Choose later", "modelBackendId": backend["id"], "automaticWorkspace": True},
    )
    assert session["researchWorkspace"] is not None
    assert pending["researchWorkspace"] is None
    previous_pid = real_backend["process"].pid
    await real_backend["restart"]()
    assert real_backend["process"].pid != previous_pid
    reopened = await store.ask(record["id"], "GET", f"/api/v1/projects/{project['id']}")
    sessions = await store.ask(record["id"], "GET", f"/api/v1/projects/{project['id']}/sessions")
    assert reopened["root_folder"] == str(chosen)
    by_id = {item["id"]: item for item in sessions}
    assert by_id[session["id"]]["researchWorkspace"]["id"] == session["researchWorkspace"]["id"]
    assert by_id[pending["id"]]["researchWorkspace"] is None
    assert not by_id[pending["id"]]["gitBranch"]


async def test_provisioning_uploads_and_executes_the_package_without_exposing_secrets(
    ssh_server, tmp_path, monkeypatch
):
    from app.services import remote_transport

    record, _, commands = ssh_server
    bundle = tmp_path / "sciencemate-runtime-0.5.22.tar.gz"
    installer = tmp_path / "install-runtime.sh"
    result = {
        "protocol": 1,
        "port": 18089,
        "token": TOKEN,
        "version": "0.5.22",
        "service_manager": "systemd",
    }
    import shlex

    installer.write_text(
        "#!/bin/sh\nprintf '%s\\n' "
        + shlex.quote("SCIENCEMATE_RUNTIME=" + json.dumps(result))
        + "\n"
    )
    with tarfile.open(bundle, "w:gz") as archive:
        archive.add(installer, arcname="install-runtime.sh")
    monkeypatch.setattr(remote_transport, "runtime_bundle", lambda: bundle)
    with pytest.raises(ThereIsNoSuchHomeError) as mismatch:
        await provision(record, {}, target_version="0.5.23")
    assert mismatch.value.status == 409 and not commands
    reports = []
    installed, secrets = await provision(
        record, {}, target_version="0.5.22",
        on_progress=lambda phase, percent: reports.append((phase, percent)),
    )
    assert reports[0] == ("uploading", 0)
    assert reports[-2:] == [("uploading", 100), ("installing", None)]
    assert installed["runtime_port"] == 18089
    assert "api_token" not in installed
    assert secrets["api_token"] == TOKEN
    assert TOKEN not in " ".join(commands)


def test_routing_never_reuses_a_local_root_or_leaks_local_settings_context():
    project_homes.this_one_lives_at("proj-remote", "remote:" + str(uuid4()))

    def scope(path, **headers):
        return {
            "path": path,
            "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
        }

    assert destination(scope("/api/v1/projects/", **{"x-project": "proj-remote"})) == ""
    assert destination(scope("/api/v1/projects/folders", **{"x-project": "proj-remote"})) == ""
    assert destination(scope("/api/v1/remote-servers", **{"x-project": "proj-remote"})) == ""
    assert destination(scope("/api/v1/projects/proj-remote/sessions")).startswith("remote:")


async def test_offline_servers_keep_cached_projects_and_missing_connections_fail_closed(
    ssh_server, real_backend
):
    record, server, _ = ssh_server
    record["runtime_port"] = real_backend["port"]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    created = await store.create_project(record["id"], {"name": "Offline research"}, "en")
    await tunnels.close()
    server.close()
    await server.wait_closed()
    projects = await store.list_projects()
    assert any(item["id"] == created["id"] and not item["home"]["reachable"] for item in projects)


async def test_runtime_authentication_does_not_protect_an_ordinary_desktop(monkeypatch):
    called = []

    async def downstream(scope, receive, send):
        called.append(True)

    wrapped = RuntimeAuthentication(downstream)
    await wrapped({"type": "http", "headers": []}, None, None)
    assert called == [True]


async def test_remote_execution_subscription_streams_over_the_project_tunnel(ssh_server):
    from app.api.v1.execution import _iter_remote_sse_frames

    record, _, commands = ssh_server
    requests = []

    async def serve(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
            b": keepalive\n\nevent: execution\ndata: {\"sequence\": 8}\n\n"
            b"event: end\ndata: {\"nextAfterSequence\": 8}\n\n"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as backend:
        record["runtime_port"] = backend.sockets[0].getsockname()[1]
        store.save(record, {"api_token": TOKEN}, remember_secret=False)
        async with asyncio.timeout(10):
            frames = [frame async for frame in _iter_remote_sse_frames(
                record["id"], project_id="project", session_id="session",
                run_id="run", after_sequence=7, language="zh",
            )]

    assert frames == [("execution", {"sequence": 8}), ("end", {"nextAfterSequence": 8})]
    request, = requests
    assert request.startswith(
        b"GET /api/v1/sessions/session/events/stream?runId=run&afterSequence=7 "
    )
    assert f"Authorization: Bearer {TOKEN}\r\n".encode() in request
    assert b"X-Project: project\r\n" in request
    assert b"X-Interface-Language: zh\r\n" in request
    assert tunnels.connected(record["id"])
    assert not commands


async def test_closing_an_observation_stream_releases_the_reader_but_keeps_ssh(ssh_server):
    from app.services.remote_relay import PersonalProjectsRelay

    record, _, commands = ssh_server
    closed = asyncio.Event()

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: still-running\n\n"
        )
        await writer.drain()
        await reader.read()
        closed.set()
        writer.close()
        await writer.wait_closed()

    backend = await asyncio.start_server(serve, "127.0.0.1", 0)
    record["runtime_port"] = backend.sockets[0].getsockname()[1]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    events = asyncio.Queue()
    await events.put({"type": "http.request", "body": b""})
    received = []

    async def send(message):
        received.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            await events.put({"type": "http.disconnect"})

    async def unused(scope, receive, send):
        pytest.fail("The remote project was answered locally")

    try:
        await asyncio.wait_for(
            PersonalProjectsRelay(unused)(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/v1/projects/observed/stream",
                    "headers": [(b"x-remote-server", record["id"].encode())],
                },
                events.get,
                send,
            ),
            3,
        )
        await asyncio.wait_for(closed.wait(), 1)
        assert tunnels.connected(record["id"])
        assert not commands
        assert any(b"still-running" in event.get("body", b"") for event in received)
    finally:
        backend.close()
        await backend.wait_closed()


async def test_connection_setup_confirms_the_host_checks_the_runtime_and_reuses_the_server(
    ssh_server,
    real_backend,
    runtime_client,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    import shlex

    from app.services import remote_transport

    record, _, _ = ssh_server
    result = {
        "protocol": 1,
        "port": real_backend["port"],
        "token": TOKEN,
        "version": "test",
        "service_manager": "systemd",
    }
    installer = tmp_path / "install-runtime.sh"
    installer.write_text(
        "#!/bin/sh\nprintf '%s\\n' "
        + shlex.quote("SCIENCEMATE_RUNTIME=" + json.dumps(result))
        + "\n"
    )
    bundle = tmp_path / "runtime.tar.gz"
    with tarfile.open(bundle, "w:gz") as archive:
        archive.add(installer, arcname="install-runtime.sh")
    monkeypatch.setattr(remote_transport, "runtime_bundle", lambda: bundle)
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    headers = _headers(token)
    data = {
        key: record[key]
        for key in ("name", "host", "username", "port", "auth_method", "identity_file")
    }

    async def setup(payload):
        response = await client.post(
            "/api/v1/remote-servers/connect", headers=headers, json=payload
        )
        assert response.status_code == 202, response.text
        operation_id = response.json()["operation_id"]
        for _ in range(400):
            operation = await client.get(
                f"/api/v1/remote-servers/operations/{operation_id}", headers=headers
            )
            if operation.json()["done"]:
                return operation.json()
            await asyncio.sleep(0.02)
        pytest.fail("Runtime setup did not finish")

    unknown = await setup(data)
    assert unknown["phase"] == "host_key"
    assert store.all_servers() == []
    accepted = await setup({**data, "fingerprint": unknown["fingerprint"]})
    assert accepted["phase"] == "ready", accepted
    assert TOKEN not in json.dumps(accepted)
    again = await setup(data)
    assert again["phase"] == "ready", again
    assert again["server"]["id"] == accepted["server"]["id"]
    listed = await client.get("/api/v1/remote-servers", headers=headers)
    assert len(listed.json()["items"]) == 1
    assert TOKEN not in listed.text
    server_id = accepted["server"]["id"]
    disconnected = await client.post(
        f"/api/v1/remote-servers/{server_id}/disconnect", headers=headers
    )
    assert disconnected.status_code == 204
    with pytest.raises(ThereIsNoSuchHomeError) as disabled:
        await store.ask(server_id, "GET", "/api/v1/remote-runtime")
    assert disabled.value.status == 503
    assert real_backend["process"].poll() is None
    checked = await client.post(f"/api/v1/remote-servers/{server_id}/check", headers=headers)
    assert checked.status_code == 200, checked.text


@pytest.mark.parametrize(("remote", "desktop", "offer", "unattended"), [
    ("0.5.20", "0.5.22", True, False),
    ("0.5.21", "0.5.22", True, False),
    ("0.5.22", "0.5.22", False, True),
    ("0.5.22", "0.5.23", True, True),
    ("0.10.1", "0.9.9", False, True),
    ("0.5.20", None, False, False),
    (None, "0.5.22", False, None),
    ("dev", "0.5.22", False, None),
])
def test_runtime_offer_uses_live_releases_only(remote, desktop, offer, unattended):
    record = {"name": "lab", "version": "0.1.0"}
    info = {"version": remote}
    result = store.runtime_versions(record, info, desktop)
    assert result["update_available"] is offer
    assert result["supports_unattended"] is unattended
    info["operation_modes"] = ["unattended"]
    assert not store.runtime_versions(record, info, desktop)["supports_continuous_research"]
    info["operation_modes"].append("continuous_research")
    assert store.runtime_versions(record, info, desktop)["supports_continuous_research"]
    assert store.runtime_versions(record, info, desktop)["supports_unattended"] is True


@pytest.mark.parametrize("remember", [True, False])
async def test_update_rechecks_versions_and_preserves_login_choice(
    runtime_client, ssh_server, monkeypatch, remember,  # noqa: F811
):
    from app import version
    from app.api.v1 import remote_servers as endpoint

    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, _ = ssh_server
    server_id = record["id"]
    path = f"/api/v1/remote-servers/{server_id}"
    store.save(record, {"api_token": TOKEN, "passphrase": PASSWORD}, remember_secret=remember)
    monkeypatch.setattr(version, "installed_version", lambda: "0.5.22")
    live = {"version": "0.5.20", "personal": True, "protocol": 1}
    installs = []
    proceed = asyncio.Event()

    async def describe(server, credentials, method, url):
        assert server["id"] == server_id and credentials["api_token"] == TOKEN
        assert (method, url) == ("GET", "/api/v1/remote-runtime")
        return live

    async def install(
        server, credentials, *, target_version, on_progress, expected_version, confirm_busy,
    ):
        assert not confirm_busy
        assert expected_version is None
        installs.append(target_version)
        assert server["fingerprint"] == record["fingerprint"]
        assert credentials["passphrase"] == PASSWORD
        on_progress("uploading", 42)
        await proceed.wait()
        on_progress("installing", None)
        live["version"] = target_version
        return {**server, "version": target_version}, credentials

    monkeypatch.setattr(store, "ask_connected", describe)
    monkeypatch.setattr(endpoint, "provision", install)
    response = await client.get(path + "/version", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["update_available"] and not installs
    assert response.json()["supports_unattended"] is False
    assert PASSWORD not in response.text and TOKEN not in response.text
    pair = {"remote_version": "0.5.20", "desktop_version": "0.5.22"}
    live["version"] = "0.5.23"
    assert (await client.post(path + "/update", headers=headers, json=pair)).status_code == 409
    assert not installs
    live["version"] = "0.5.20"
    response = await client.post(path + "/update", headers=headers, json=pair)
    assert response.status_code == 202, response.text
    operation_id = response.json()["operation_id"]
    try:
        duplicate = await client.post(path + "/update", headers=headers, json=pair)
        assert duplicate.status_code == 409
        status = await client.get(
            f"/api/v1/remote-servers/operations/{operation_id}", headers=headers
        )
        assert status.json() == {
            "id": operation_id, "phase": "uploading", "upload_percent": 42, "done": False,
        }
    finally:
        proceed.set()
    async with asyncio.timeout(5):
        while not (result := await endpoint.installation_status(operation_id))["done"]:
            await asyncio.sleep(0.01)
    assert result["phase"] == "ready" and installs == ["0.5.22"]
    assert "upload_percent" not in result
    assert TOKEN not in json.dumps(result) and PASSWORD not in json.dumps(result)
    assert store.get(server_id)["version"] == "0.5.22"
    assert store.credentials_for(server_id)["passphrase"] == PASSWORD
    store._session_credentials.pop(server_id)
    assert ("passphrase" in store.credentials_for(server_id)) is remember
    assert not (await client.get(path + "/version", headers=headers)).json()["update_available"]


async def test_auto_update_requires_live_idle_evidence_and_rechecks_the_result(
    runtime_client, ssh_server, monkeypatch,  # noqa: F811
):
    from app import version
    from app.api.v1 import remote_servers as endpoint

    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, _ = ssh_server
    path = f"/api/v1/remote-servers/{record['id']}/update"
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    monkeypatch.setattr(version, "installed_version", lambda: "0.5.27")
    live = {"version": "0.5.26", "protocol": 1, "personal": True}
    request = {"automatic": True, "remote_version": "0.5.26", "desktop_version": "0.5.27"}
    installs = []

    async def describe(*args):
        return live

    async def install(
        server, credentials, *, target_version, on_progress, expected_version, confirm_busy,
    ):
        assert not confirm_busy
        installs.append((expected_version, target_version))
        # The installer claiming success is insufficient. The first restart
        # still serves the old release, only the second reaches the target.
        if len(installs) == 2:
            live["version"] = target_version
        return {**server, "version": target_version}, credentials

    monkeypatch.setattr(store, "ask_connected", describe)
    monkeypatch.setattr(endpoint, "provision", install)
    for signal in [None, "yes", 1, False]:
        live["update_idle"] = signal
        response = await client.post(path, headers=headers, json=request)
        assert response.status_code == (423 if signal is False else 409)
    assert not installs
    live["update_idle"] = True
    for expected in ["failed", "ready"]:
        response = await client.post(path, headers=headers, json=request)
        assert response.status_code == 202
        op = response.json()["operation_id"]
        async with asyncio.timeout(5):
            while not (result := await endpoint.installation_status(op))["done"]:
                await asyncio.sleep(0.01)
        assert result["phase"] == expected
        if expected == "failed":
            assert store.get(record["id"])["version"] == record["version"]
    assert installs == [("0.5.26", "0.5.27")] * 2
    assert (await client.post(path, headers=headers, json=request)).status_code == 409


async def test_busy_restart_requires_explicit_manual_confirmation(
    runtime_client, ssh_server, monkeypatch,  # noqa: F811
):
    from app import version
    from app.api.v1 import remote_servers as endpoint

    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, _ = ssh_server
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    path = f"/api/v1/remote-servers/{record['id']}/update"
    monkeypatch.setattr(version, "installed_version", lambda: "0.6.0")
    live = {"version": "0.5.30", "protocol": 1, "personal": True, "update_idle": False}
    pair = {"remote_version": "0.5.30", "desktop_version": "0.6.0"}
    installs = []

    async def describe(*args):
        return live

    async def install(server, credentials, **kwargs):
        installs.append(kwargs)
        live["version"] = kwargs["target_version"]
        return server, credentials

    monkeypatch.setattr(store, "ask_connected", describe)
    monkeypatch.setattr(endpoint, "provision", install)
    for extra, status in [
        ({}, 423), ({"confirm_busy": "yes"}, 422),
        ({"confirm_busy": True, "automatic": True}, 409),
        ({"confirm_busy": True, "remote_version": "0.5.29"}, 409),
    ]:
        assert (await client.post(path, headers=headers, json=pair | extra)).status_code == status
    manual = pair | {"confirm_busy": True}
    live["update_idle"] = None
    assert (await client.post(path, headers=headers, json=manual)).status_code == 409
    assert not installs
    live["update_idle"] = False
    response = await client.post(path, headers=headers, json=manual)
    assert response.status_code == 202
    operation = response.json()["operation_id"]
    async with asyncio.timeout(5):
        while not (result := await endpoint.installation_status(operation))["done"]:
            await asyncio.sleep(0.01)
    assert result["phase"] == "ready"
    assert len(installs) == 1 and installs[0]["confirm_busy"] is True
    assert installs[0]["expected_version"] == "0.5.30"


@pytest.mark.parametrize("status", [
    "running", "waiting_compute", "waiting_human", "suspended", "stale_unknown",
    "unknown_future_state", "queued_input", "completed",
])
async def test_switch_checks_all_sessions_and_pending_inputs(
    runtime_client, status,  # noqa: F811
):
    from app.models.execution import Command, Run, SessionProjection
    from app.services.runtime_update import RuntimeUpdateGate
    from app.services.turn_inputs import PENDING

    _, factory = runtime_client
    scope = dict(tenant_id="t", workspace_id="w", project_id="p", session_id="s")
    async with factory() as db:
        db.add(SessionProjection(**scope))
        await db.flush()
        if status == "queued_input":
            db.add(Command(**scope, kind=PENDING, actor_user_id="u", idempotency_key="k"))
        else:
            db.add(Run(**scope, id="run", status=status))
        await db.flush()
        assert await RuntimeUpdateGate().idle(db) is (status == "completed")


async def test_superseded_lost_turn_does_not_block_an_idle_session(runtime_client):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from app.models.execution import Run, SessionProjection
    from app.services.runtime_update import RuntimeUpdateGate

    _, factory = runtime_client
    scope = dict(tenant_id="t", workspace_id="w", project_id="p", session_id="s")
    async with factory() as db:
        db.add(SessionProjection(**scope))
        await db.flush()
        old = datetime.now(UTC) - timedelta(days=1)
        db.add(Run(**scope, id="lost", status="stale_unknown", created_at=old))
        db.add(Run(**scope, id="child", parent_run_id="lost", status="completed"))
        await db.flush()
        assert not await RuntimeUpdateGate().idle(db)
        db.add(Run(**scope, id="next", status="completed"))
        await db.flush()
        assert await RuntimeUpdateGate().idle(db)


async def test_ssh_switch_authenticates_rechecks_and_closes_admission(
    runtime_client, monkeypatch,  # noqa: F811
):
    from fastapi import FastAPI

    from app import version
    from app.api.v1.remote_servers import runtime_router
    from app.database import get_db
    from app.services.harness_sessions import harness_session_manager

    _, factory = runtime_client
    app = FastAPI()
    app.include_router(runtime_router, prefix="/api/v1")

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = session
    wrapped = RuntimeAuthentication(app)
    monkeypatch.setattr(settings, "remote_runtime_token", TOKEN)
    monkeypatch.setattr(version, "installed_version", lambda: "0.5.26")
    working = False
    monkeypatch.setattr(harness_session_manager, "is_anyone_working", lambda: working)
    url = "/api/v1/remote-runtime"
    path = url + "/prepare-update"
    req = {"expected_version": "0.5.26"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wrapped), base_url="http://test"
    ) as client:
        assert (await client.post(path, json=req)).status_code == 401
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        assert (await client.get(url)).json()["update_idle"] is True
        stale = await client.post(path, json={"expected_version": "0.5.25"})
        assert stale.status_code == 409
        working = True  # Work started during the upload.
        assert (await client.post(path, json=req)).status_code == 423
        assert (await client.get(url)).json()["update_idle"] is False
        manual = {**req, "confirm_busy": True}
        wrapped.updates.writers = 1
        assert (await client.post(path, json=manual)).status_code == 423
        wrapped.updates.writers = 0
        assert (await client.post(path, json=manual)).json() == {"ready": True}
        assert (await client.post(path, json=manual)).status_code == 503
        wrapped.updates.until = 0
        working = False
        assert (await client.post(path, json=req)).json() == {"ready": True}
        assert (await client.post("/api/v1/projects/", json={})).status_code == 503
        assert (await client.get(url)).json()["update_idle"] is False
        wrapped.updates.until = 0  # The SSH installer went away.
        assert (await client.get(url)).json()["update_idle"] is True


async def test_request_started_during_the_idle_query_invalidates_the_switch():
    from app.services.runtime_update import RuntimeUpdateGate

    gate = RuntimeUpdateGate()
    gate.writers = 1

    class Database:
        async def scalar(self, query):
            gate.generation += 1
            return False

    assert not await gate.idle(Database(), reserve=True)
    assert not gate.switching


async def test_old_installer_cannot_silently_ignore_the_upgrade_guard(
    ssh_server, tmp_path, monkeypatch
):
    from app.services import remote_transport

    record, _, commands = ssh_server
    bundle = tmp_path / "sciencemate-runtime-1.2.3.tar.gz"
    script = tmp_path / "install-runtime.sh"
    monkeypatch.setattr(remote_transport, "runtime_bundle", lambda: bundle)
    for capable in (False, True):
        script.write_text(
            ("# /api/v1/remote-runtime/prepare-update\n" if capable else "")
            + 'test "$1" = --if-idle && test "$2" = 1.2.2 || exit 2\n'
            + "echo SCIENCEMATE_RUNTIME_ERROR=update_busy >&2; exit 1\n"
        )
        with tarfile.open(bundle, "w:gz") as archive:
            archive.add(script, arcname=script.name)
        with pytest.raises(ThereIsNoSuchHomeError) as caught:
            await provision(record, {}, target_version="1.2.3", expected_version="1.2.2")
        assert caught.value.status == (423 if capable else 502)
        assert "未重启" in caught.value.message
        with pytest.raises(ThereIsNoSuchHomeError) as manual:
            await provision(
                record, {}, target_version="1.2.3", expected_version="1.2.2", confirm_busy=True,
            )
        assert manual.value.status == 502
        assert "未重启" in manual.value.message
    assert TOKEN not in " ".join(commands)


async def test_old_runtime_approval_validation_error_is_actionable(monkeypatch):
    async def endpoint(*args):
        return "http://runtime"

    async def reject(*args, **kwargs):
        return httpx.Response(422, json={"detail": [
            {"loc": ["body", "operation_mode"], "type": "enum", "input": PASSWORD},
        ]})

    monkeypatch.setattr(tunnels, "endpoint", endpoint)
    monkeypatch.setattr(httpx.AsyncClient, "request", reject)
    with pytest.raises(ThereIsNoSuchHomeError) as error:
        await store.ask_connected({}, {"api_token": TOKEN}, "POST", "/api/v1/projects/",
                                  json={"operation_mode": "unattended"})
    assert error.value.status == 422
    assert "无人值守" in error.value.said_in("zh")
    assert "Unattended" in error.value.said_in("en")
    assert PASSWORD not in error.value.said_in("en")


@pytest.mark.parametrize("expired", ["ssh", "device"])
async def test_remote_login_loss_cannot_log_out_the_desktop(
    runtime_client, ssh_server, real_backend, expired,  # noqa: F811
):
    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, _ = ssh_server
    record["runtime_port"] = real_backend["port"]
    server = record["id"]
    if expired == "ssh":
        record.update(auth_method="password", identity_file="")
    store.save(record, {"api_token": "invalid-device-token"}, remember_secret=False)
    project_homes.this_one_lives_at("remote-auth-test", server)
    stale = {**headers, "X-Project": "remote-auth-test"}
    store._write(store._path(server, ".projects.json"), b'[{"id":"remote-auth-test"}]')

    # Both the streaming proxy and non-proxied creation can encounter a
    # challenge before (SSH) or after (device token) opening the tunnel.
    for response in [
        await client.get("/api/v1/projects/remote-auth-test", headers=headers),
        await client.get("/api/v1/sessions/test/events/stream", headers=stale),
        await client.get(
            "/api/v1/projects/folders", headers={**headers, "X-Remote-Server": server}
        ),
        await client.post("/api/v1/projects/", headers=headers,
                          json={"name": "Remote test", "home": server}),
    ]:
        assert response.status_code == 409, response.text
        assert "www-authenticate" not in response.headers
        assert "invalid-device-token" not in response.text
        assert response.json()["detail"]
    available = await client.get(f"/api/v1/remote-servers/{server}/availability", headers=headers)
    assert available.json()["state"] == "authentication_required"
    cached = next(item for item in await store.list_projects() if item["id"] == "remote-auth-test")
    assert cached["home"]["needs_sign_in"] and not cached["home"]["reachable"]

    identity = await client.get("/api/v1/auth/me", headers=stale)
    assert identity.status_code == 200, identity.text
    local = await client.post("/api/v1/projects/", headers=stale, json={"name": "Local after 401"})
    assert local.status_code == 201, local.text
    created = await client.post(
        f"/api/v1/projects/{local.json()['id']}/sessions",
        headers=stale, json={"title": "Still signed in"},
    )
    assert created.status_code == 201, created.text

    store.save(record, {"api_token": TOKEN, "password": PASSWORD}, remember_secret=False)
    checked = await client.get(f"/api/v1/remote-servers/{server}/availability", headers=headers)
    assert checked.json()["state"] == "online"
    assert (await client.get("/api/v1/projects/folders",
                             headers={**headers, "X-Remote-Server": server})).status_code == 200


async def test_server_checks_do_not_expire_the_desktop_login_when_ssh_needs_a_password(
    runtime_client, ssh_server,  # noqa: F811
):
    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, commands = ssh_server
    record.update(auth_method="password", identity_file="")
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    path = f"/api/v1/remote-servers/{record['id']}"
    for method, suffix in [("GET", "/version"), ("POST", "/check")]:
        response = await client.request(method, path + suffix, headers=headers)
        assert response.status_code == 409
        assert "SSH" in response.json()["detail"]
        assert TOKEN not in response.text
    assert not commands


async def test_availability_distinguishes_a_healthy_api_and_manual_disconnect(
    ssh_server,
    real_backend,
):
    from app.api.v1.remote_servers import runtime_version, server_availability

    record, _, commands = ssh_server
    record["runtime_port"] = real_backend["port"]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    assert (await server_availability(record["id"], lang="en"))["state"] == "online"
    versions = await runtime_version(record["id"], lang="en")
    assert versions["supports_unattended"] is True and not versions["update_available"]
    store.set_enabled(record["id"], False)
    assert (await server_availability(record["id"], lang="en"))["state"] == "disconnected"
    assert store.get(record["id"])["enabled"] is False
    assert not commands


async def test_an_api_which_accepts_tcp_but_never_answers_is_reported_unavailable(
    ssh_server,
    monkeypatch,
):
    from app.api.v1 import remote_servers as endpoint

    record, _, commands = ssh_server
    closed = asyncio.Event()

    async def stalled(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        await reader.read()
        writer.close()
        await writer.wait_closed()
        closed.set()

    backend = await asyncio.start_server(stalled, "127.0.0.1", 0)
    record["runtime_port"] = backend.sockets[0].getsockname()[1]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    monkeypatch.setattr(endpoint, "AVAILABILITY_TIMEOUT_SECONDS", 0.15)
    try:
        status = await asyncio.wait_for(endpoint.server_availability(record["id"], lang="en"), 1)
        assert status["state"] == "unavailable"
        await asyncio.wait_for(closed.wait(), 1)
        assert tunnels.connected(record["id"])
        assert not commands
    finally:
        backend.close()
        await backend.wait_closed()


@pytest.mark.parametrize("sse", [False, True])
async def test_relay_bounds_silent_responses_but_allows_quiet_research_streams(
    ssh_server,
    monkeypatch,
    sse,
):
    from app.services import remote_relay

    record, _, commands = ssh_server

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        if sse:
            body = b"data: still-working\n\n"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
            )
            await writer.drain()
            await asyncio.sleep(0.15)
            writer.write(body)
            await writer.drain()
        else:
            await reader.read()
        writer.close()
        await writer.wait_closed()

    backend = await asyncio.start_server(serve, "127.0.0.1", 0)
    record["runtime_port"] = backend.sockets[0].getsockname()[1]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    monkeypatch.setattr(remote_relay, "RESPONSE_HEADERS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(remote_relay, "RESPONSE_BODY_TIMEOUT_SECONDS", 0.025)
    events = asyncio.Queue()
    await events.put({"type": "http.request", "body": b""})
    received = []

    async def send(message):
        received.append(message)

    async def unexpected(scope, receive, send):
        pytest.fail("Remote request fell through to the local backend")

    try:
        await asyncio.wait_for(
            remote_relay.PersonalProjectsRelay(unexpected)(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/v1/projects/example/stream",
                    "headers": [(b"x-remote-server", record["id"].encode())],
                },
                events.get,
                send,
            ),
            2,
        )
        assert received[0]["status"] == (200 if sse else 503)
        payload = b"".join(item.get("body", b"") for item in received)
        assert (b"still-working" in payload) == sse
        assert not commands
    finally:
        backend.close()
        await backend.wait_closed()


async def test_remote_session_can_list_and_switch_across_multiple_desktop_personal_models(
    ssh_server,
    real_backend,
    runtime_client,  # noqa: F811
    monkeypatch,
):
    from app import database
    from app.auth import implicit_local_user
    from app.models.model_backend import ModelBackendConfig
    from app.services import model_backends, remote_models

    monkeypatch.setattr(settings, "profile", "personal")
    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    remote_models._delivered.clear()

    record, _, _ = ssh_server
    record["runtime_port"] = real_backend["port"]
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    client, factory = runtime_client
    monkeypatch.setattr(database, "get_session_factory", lambda: factory)

    async with factory() as db:
        user = await implicit_local_user(db)
        flash = ModelBackendConfig(
            scope_kind="personal",
            scope_id=user.id,
            provider="openai_compatible",
            display_name="deepseek-v4.1-flash",
            model="deepseek-v4.1-flash",
            base_url="https://flash.example.test/v1",
            roles=["reasoning", "visual_review"],
            credential_source="encrypted",
            encrypted_api_key=model_backends.encrypt_api_key("flash-key"),
            created_by_user_id=user.id,
            last_probe_ok=True,
        )
        pro = ModelBackendConfig(
            scope_kind="personal",
            scope_id=user.id,
            provider="deepseek",
            display_name="zju-deepseek-v4-pro",
            model="deepseek-v4-pro",
            base_url="https://zju.example.test/v1",
            roles=["reasoning"],
            credential_source="encrypted",
            encrypted_api_key=model_backends.encrypt_api_key("zju-key"),
            created_by_user_id=user.id,
            last_probe_ok=True,
        )
        db.add_all([flash, pro])
        await db.flush()
        await model_backends.set_effective_default(db, user, flash, role="reasoning")
        await db.commit()
        local_pro_id = pro.id

    token = await _token(client, "researcher@atrium.local")
    headers = _headers(token)
    project_folder = real_backend["root"] / "Remote model switch"
    created_project = await client.post(
        "/api/v1/projects/",
        headers=headers,
        json={
            "name": "Remote switch study",
            "home": record["id"],
            "root_folder": str(project_folder),
        },
    )
    assert created_project.status_code == 201, created_project.text
    project_id = created_project.json()["id"]

    listed = await client.get(
        "/api/v1/settings/model-backends",
        headers={**headers, "X-Project": project_id},
    )
    assert listed.status_code == 200, listed.text
    remote_by_name = {item["display_name"]: item for item in listed.json()}
    assert {"deepseek-v4.1-flash", "zju-deepseek-v4-pro"} <= set(remote_by_name)
    remote_flash_id = remote_by_name["deepseek-v4.1-flash"]["id"]
    remote_pro_id = remote_by_name["zju-deepseek-v4-pro"]["id"]
    assert remote_pro_id != local_pro_id

    created_session = await client.post(
        f"/api/v1/projects/{project_id}/sessions",
        headers=headers,
        json={"title": "Model switch session", "model_backend_id": remote_flash_id},
    )
    assert created_session.status_code == 201, created_session.text
    session_id = created_session.json()["id"]

    switched = await client.patch(
        f"/api/v1/projects/{project_id}/sessions/{session_id}",
        headers=headers,
        json={"model_backend_id": remote_pro_id},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["modelBackendId"] == remote_pro_id


@pytest.mark.parametrize("broken_archive", [False, True])
async def test_install_failure_identifies_the_stage_without_echoing_stderr(
    ssh_server, tmp_path, monkeypatch, broken_archive
):
    from app.services import remote_transport

    record, _, _ = ssh_server
    bundle = tmp_path / "sciencemate-runtime-1.2.3.tar.gz"
    if broken_archive:
        bundle.write_bytes(b"broken archive")
    else:
        script = tmp_path / "install-runtime.sh"
        script.write_bytes(f"if then {TOKEN}\n".encode())
        with tarfile.open(bundle, "w:gz") as archive:
            archive.add(script, arcname=script.name)
    monkeypatch.setattr(remote_transport, "runtime_bundle", lambda: bundle)
    with pytest.raises(ThereIsNoSuchHomeError) as caught:
        await provision(record, {})
    assert caught.value.status == 502
    assert ("解压失败" if broken_archive else "Bash 语法检查") in caught.value.message
    assert TOKEN not in caught.value.message


async def test_remembered_ssh_login_survives_restart_and_reconfiguration(
    runtime_client, ssh_server, real_backend, monkeypatch,  # noqa: F811
):
    from app.api.v1 import remote_servers as api

    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, _ = ssh_server
    record.update(auth_method="password", identity_file="", runtime_port=real_backend["port"])
    key = record["id"]
    store.save(record, {"password": PASSWORD, "api_token": TOKEN}, remember_secret=True)

    for _ in range(3):
        await tunnels.close()
        store._session_credentials.clear()
        listed = await client.get("/api/v1/remote-servers", headers=headers)
        assert listed.json()["items"][0]["remember_secret"] is True
        assert PASSWORD not in listed.text and TOKEN not in listed.text
        result = await store.ask(key, "GET", "/api/v1/remote-runtime")
        assert result["personal"]

    # Only the explicit, pinned connection can reuse credentials. Never infer
    # consent for a new record from a matching hostname.
    def fake_install(record, credentials, lang, *, remember_secret):
        assert credentials == {"password": PASSWORD}
        assert "use_saved_secret" not in record and "remember_secret" not in record
        store.save(record, {**credentials, "api_token": TOKEN}, remember_secret=remember_secret)
        return {"operation_id": "test"}

    monkeypatch.setattr(api, "_start_install", fake_install)
    data = {field: record[field] for field in ("name", "host", "username", "port", "auth_method")}
    data.update(use_saved_secret=True, remember_secret=True, password="")
    for payload in [data, {**data, "server_id": key, "auth_method": "key"},
                    {**data, "server_id": key, "host": "other.invalid"}]:
        response = await client.post(
            "/api/v1/remote-servers/connect", headers=headers, json=payload,
        )
        assert response.status_code == 409
    data.pop("remember_secret")
    for preference, remember in [({}, True), ({"remember_secret": True}, True),
                                 ({"remember_secret": False}, False)]:
        response = await client.post(
            "/api/v1/remote-servers/connect", headers=headers,
            json={**data, "server_id": key, **preference},
        )
        assert response.status_code == 202, response.text
        store._session_credentials.clear()
        assert bool(store.saved_login(record)) is remember
        assert ("password" in store.credentials_for(key)) is remember
    assert store.credentials_for(key) == {"api_token": TOKEN}


@pytest.mark.parametrize(("mode", "observed", "expected", "exit_code"), [
    ("--confirm-busy", "0.6.1", "0.6.1", 0),
    ("--confirm-busy", "0.6.1", "0.6.0", 1),
    ("--confirm-busy", "9.9.9", "9.9.9", 1),
    ("--if-idle", "0.6.1", "0.6.1", 23),
])
def test_busy_legacy_installer_requires_a_confirmed_known_version(mode, observed, expected, exit_code):
    """Exercise the pre-switch probe from the installer without touching systemd."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    class LegacyServer(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({
                "version": observed, "personal": True, "protocol": 1, "update_idle": False,
            }).encode())

        def do_POST(self):
            self.send_response(423)
            self.end_headers()

    script = (REPO / "deploy/personal/install-runtime.sh").read_text()
    probe = script.split("import http.client, json, os, sys", 1)
    probe = "import http.client, json, os, sys" + probe[1].split("\nPY\n", 1)[0]
    with HTTPServer(("127.0.0.1", 0), LegacyServer) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            result = subprocess.run(
                [sys.executable, "-c", probe, str(server.server_port), expected, mode],
                env={**os.environ, "REMOTE_RUNTIME_TOKEN": TOKEN}, timeout=10, check=False,
            )
            assert result.returncode == exit_code
        finally:
            server.shutdown()
            worker.join()


async def test_reauthenticate_existing_runtime_without_provision_or_disconnect(
    runtime_client,  # noqa: F811
    ssh_server,
    real_backend,
    monkeypatch,
):
    from app.api.v1 import remote_servers as api

    async def never_install(*args, **kwargs):
        pytest.fail("A new login must never install or restart the remote runtime")

    monkeypatch.setattr(api, "provision", never_install)
    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, commands = ssh_server
    record.update(auth_method="password", identity_file="", runtime_port=real_backend["port"])
    key = record["id"]
    path = f"/api/v1/remote-servers/{key}"
    store.save(record, {"api_token": TOKEN}, remember_secret=False)
    assert (await client.get(path + "/availability", headers=headers)).json()[
        "state"
    ] == "authentication_required"
    login = {"auth_method": "password", "secret": PASSWORD, "remember_secret": True}
    response = await client.post(path + "/login", headers=headers, json=login)
    assert response.status_code == 200, response.text
    assert PASSWORD not in response.text and TOKEN not in response.text
    assert tunnels.connected(key)
    endpoint = await tunnels.endpoint(record)
    # A live tunnel proves nothing about the new password. Reject it without
    # damaging the original tunnel, saved login or token.
    failed = await client.post(path + "/login", headers=headers, json={**login, "secret": "wrong"})
    assert failed.status_code == 409 and "wrong" not in failed.text
    assert await tunnels.endpoint(record) == endpoint
    # Open the encrypted record in three clean interpreter processes with no
    # inherited tunnel or session cache. The temporary key stands in for the OS keychain.
    from app.services import credential_key

    probe = """
import asyncio, sys
from app.config import settings
from app.services import credential_key, remote_servers
from app.services.remote_transport import tunnels
settings.platform_data_root = sys.argv[1]
key = sys.stdin.buffer.read()
credential_key.master_key = lambda: key
async def main():
    info = await remote_servers.ask(sys.argv[2], "GET", "/api/v1/remote-runtime")
    assert info["personal"]
    await tunnels.close()
asyncio.run(main())
"""
    await tunnels.close()
    for _ in range(3):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            probe,
            str(settings.platform_data_root),
            key,
            cwd=REPO / "platform/backend",
            stdin=asyncio.subprocess.PIPE,
        )
        await process.communicate(credential_key.master_key())
        assert process.returncode == 0
    # An explicit opt-out removes only the saved login.
    response = await client.post(
        path + "/login", headers=headers, json={**login, "remember_secret": False}
    )
    assert response.status_code == 200
    assert store.credentials_for(key)["password"] == PASSWORD
    assert not store.saved_login(record)
    await tunnels.close()
    store._session_credentials.clear()
    assert store.credentials_for(key) == {"api_token": TOKEN}
    assert real_backend["process"].poll() is None and not commands


async def test_reauthentication_cannot_change_identity_or_save_an_unverified_login(
    runtime_client,  # noqa: F811
    ssh_server,
    real_backend,
):
    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, commands = ssh_server
    record.update(auth_method="password", identity_file="", runtime_port=real_backend["port"])
    key = record["id"]
    path = f"/api/v1/remote-servers/{key}/login"
    login = {"auth_method": "password", "secret": PASSWORD, "remember_secret": True}
    for fingerprint, token, method in [
        (None, TOKEN, "password"),
        ("SHA256:wrong", TOKEN, "password"),
        (record["fingerprint"], "expired", "password"),
        (record["fingerprint"], TOKEN, "key"),
    ]:
        store.save(
            {**record, "fingerprint": fingerprint}, {"api_token": token}, remember_secret=False
        )
        response = await client.post(path, headers=headers, json={**login, "auth_method": method})
        assert response.status_code == 409, response.text
        assert not tunnels.connected(key)
        assert store.credentials_for(key) == {"api_token": token}
        assert not store.saved_login(record)
    assert not commands


async def test_adding_same_address_cannot_erase_saved_login_or_hide_corrupt_storage(
    runtime_client,  # noqa: F811
    ssh_server,
    monkeypatch,
):
    from app.api.v1 import remote_servers as api

    monkeypatch.setattr(api, "_start_install", lambda *a, **k: pytest.fail("Unexpected install"))
    client, _ = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    record, _, _ = ssh_server
    record.update(auth_method="password", identity_file="")
    store.save(record, {"api_token": TOKEN, "password": PASSWORD}, remember_secret=True)
    data = {field: record[field] for field in ("name", "host", "username", "port", "auth_method")}
    response = await client.post(
        "/api/v1/remote-servers/connect",
        headers=headers,
        json={**data, "password": PASSWORD, "remember_secret": False},
    )
    assert response.status_code == 409
    assert store.saved_login(record) == {"password": PASSWORD}
    store._path(record["id"], ".enc").write_bytes(b"corrupted")
    item = (await client.get("/api/v1/remote-servers", headers=headers)).json()["items"][0]
    assert item["credential_error"] is True
    assert TOKEN not in json.dumps(item) and PASSWORD not in json.dumps(item)
