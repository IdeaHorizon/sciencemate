"""The real PATCH/committed DB/bootstrap/client path, in one unchanged worker PID."""
import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from app.auth import get_current_user
from app.main import app
from app.models.model_backend import ModelBackendConfig
from app.models.project import Project
from app.models.user import User
from app.services.harness_sessions import _child_environment
from app.services.sessions import create_session


@pytest.mark.asyncio
async def test_patch_reaches_existing_worker_and_its_preexisting_silent_client(client, db_session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    requests = []

    async def endpoint(reader, writer):
        header = await reader.readuntil(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in header.decode().split("\r\n")[1:] if ": " in line)
        request = json.loads(await reader.readexactly(int(headers["Content-Length"])))
        requests.append(request)
        payload = json.dumps({"model": request["model"], "choices": [{
            "message": {"content": "same research, next request"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8}}).encode()
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(endpoint, "127.0.0.1", 0)
    user = User(id=str(uuid4()), email=uuid4().hex + "@example.com", hashed_password="unused",
                display_name="Researcher", institution_id="test-institution", group_id="test-group")
    project = Project(id=str(uuid4()), name="Switch during research", owner_id=user.id)
    backends = [ModelBackendConfig(
        id=str(uuid4()), display_name=name, provider="local", model=name,
        base_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1",
        scope_kind="personal", scope_id=user.id, roles=["reasoning"], default_for_roles=[],
        is_enabled=True, credential_source="none", last_probe_ok=True,
        context_window_tokens=window, created_by_user_id=user.id,
    ) for name, window in (("original-model", 1000000), ("selected-model", 64000))]
    backends[0].roles = ["reasoning", "visual_review"]
    backends[0].last_vision_ok = True
    db_session.add_all([user, project, *backends])
    await db_session.flush()
    session = await create_session(db_session, user=user, project=project, title="same session",
                                   summary=None, model_backend_id=backends[0].id)
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: user
    root = Path(__file__).resolve().parents[3]
    environment = _child_environment(root, {"reasoning": backends[0], "visual_review": backends[0]})
    environment.update(LLM_STREAM="0", HARNESS_FRAMEWORK_HOME=os.environ["HARNESS_FRAMEWORK_HOME"])
    code = '''
import asyncio, json, os, sys
from types import SimpleNamespace
from platform_runtime import _apply_request_scope, _hide_provider_key_from_children
from core.llm import LLMClient, LLMMessage
from core import model_roles
async def main():
    with _hide_provider_key_from_children():
        session = SimpleNamespace(state=SimpleNamespace(project_id=sys.argv[1], session_id=sys.argv[2]))
        _apply_request_scope(session, {"app_binding": {"user_id": sys.argv[3]}})
        client = LLMClient()
        silent = client.spawn_silent()
        async def call(source):
            response = await source.chat([LLMMessage("user", "continue the same research")])
            print(json.dumps({"pid": os.getpid(), "binding": response.model_binding,
                              "visual": model_roles.available("visual_review")}), flush=True)
        await call(client)
        await asyncio.to_thread(sys.stdin.readline)
        await call(client)
        await call(silent)
        await asyncio.to_thread(sys.stdin.readline)
        await call(LLMClient())
asyncio.run(main())
'''
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, project.id, session.session_id, user.id,
        cwd=root, env=environment, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def receive():
        line = await asyncio.wait_for(process.stdout.readline(), 15)
        if not line:
            await process.wait()
            pytest.fail((await process.stderr.read()).decode())
        return json.loads(line)

    try:
        first = await receive()
        result = await client.patch(f"/api/v1/projects/{project.id}/sessions/{session.session_id}",
                                    json={"model_backend_id": backends[1].id})
        assert result.status_code == 200, result.text
        await db_session.commit()
        process.stdin.write(b"continue\n")
        await process.stdin.drain()
        following = [await receive() for _ in range(2)]
        assert all(row["visual"] for row in [first, *following]), "An auxiliary role disappeared during worker refresh"
        backends[0].roles = ["reasoning"]
        await db_session.commit()
        process.stdin.write(b"refresh again\n")
        await process.stdin.drain()
        following.append(await receive())
        assert not following[-1]["visual"]
        assert first["binding"]["backend_id"] == backends[0].id
        assert all(row["pid"] == first["pid"] for row in following)
        assert all(row["binding"]["backend_id"] == backends[1].id and
                   row["binding"]["context_window_tokens"] == 64000 for row in following)
        assert [row["model"] for row in requests] == ["original-model"] + ["selected-model"] * 3
        assert await asyncio.wait_for(process.wait(), 10) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        server.close()
        await server.wait_closed()
