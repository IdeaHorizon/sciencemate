"""Auto-routed project chats use explicit research bindings even on the first turn."""

import asyncio

import pytest

from app.services import research_routing as routing
from app.services.project_repository import ProjectRepositoryError, get_project_repository
from tests.test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401, F811


@pytest.fixture
async def project_chat(runtime_client):  # noqa: F811
    client, factory = runtime_client
    headers = _headers(await _token(client, "researcher@atrium.local"))
    pid = (await client.get("/api/v1/projects/", headers=headers)).json()[0]["id"]
    url = f"/api/v1/projects/{pid}/sessions"

    async def create(**params):
        res = await client.post(
            url, headers=headers, json={"title": "Research", "automaticWorkspace": True, **params}
        )
        assert res.status_code == 201, res.text
        return res.json()

    async def send(sid, text, key, **options):
        return await client.post(
            f"/api/v1/chat/projects/{pid}/stream",
            headers=headers,
            json={
                "conversation_id": sid,
                "input_id": key,
                **options,
                "answer": {"kind": "text", "text": text},
            },
        )

    return client, headers, url, pid, create, send


async def test_new_chat_is_unbound_until_real_research(project_chat, monkeypatch):
    client, headers, url, pid, create, send = project_chat
    repo = get_project_repository()
    old = await create(automaticWorkspace=False)
    primary = repo.session_path(pid, old["id"])
    (primary / "plan/plan.md").write_text("FNO v26")
    (primary / "paper/manuscript.pdf").write_bytes(b"FNO")
    chat = await create()
    sid = chat["id"]
    assert chat["researchWorkspace"] is None and not chat["gitBranch"]
    with pytest.raises(ProjectRepositoryError):
        repo.session_path(pid, sid)
    greeting = await send(sid, "你好", "hello")
    assert "你好" in greeting.text
    assert (await client.get(url + "/" + sid, headers=headers)).json()["researchWorkspace"] is None
    uploaded = await client.post(
        url + "/" + sid + "/files", headers=headers, files={"file": ("mesh.txt", b"input")}
    )
    assert uploaded.status_code == 201, uploaded.text
    assert not (primary / "sources/mesh.txt").exists()
    result = await send(sid, "OpenFOAM 独立研究", "fresh")
    assert '"completed"' in result.text, result.text
    folder = repo.session_path(pid, sid)
    assert folder != primary
    assert (folder / "sources/mesh.txt").read_bytes() == b"input"
    assert not (folder / "plan/plan.md").exists()
    assert not (folder / "paper/manuscript.pdf").exists()
    assert (primary / "paper/manuscript.pdf").read_bytes() == b"FNO"
    await send(sid, "OpenFOAM 独立研究", "fresh")
    assert len(repo.workspace_catalogue(pid).read()["workspaces"]) == 2
    assert repo.session_path(pid, old["id"]) == primary


def decisions(monkeypatch, *items):
    seen = []
    replies = iter(items)

    async def choose(backend, brief):
        seen.append(brief)
        return routing.Choice.model_validate(next(replies)), 17

    monkeypatch.setattr(routing, "choose", choose)
    return seen


async def test_switch_in_place_share_fork_and_return(project_chat, monkeypatch):
    _, _, _, pid, create, send = project_chat
    repo = get_project_repository()
    old = await create(automaticWorkspace=False)
    primary = repo.session_path(pid, old["id"])
    (primary / "plan/plan.md").write_text("FNO v26")
    sid = (await create(researchWorkspaceId="primary"))["id"]
    assert repo.session_path(pid, sid) == primary
    seen = decisions(
        monkeypatch,
        {"action": "use", "workspace_id": "primary"},
        {"action": "create", "title": "OpenFOAM"},
        {"action": "inspect", "workspace_id": "primary"},
        {"action": "use", "workspace_id": "primary"},
        {"action": "fork", "workspace_id": "primary", "title": "FNO-alt"},
    )
    assert '"completed"' in (await send(sid, "继续这个研究", "a")).text
    assert repo.session_path(pid, sid) == primary
    result = await send(sid, "独立开展 OpenFOAM", "b")
    assert '"completed"' in result.text, result.text
    second = repo.session_path(pid, sid)
    assert second != primary and not (second / "plan/plan.md").exists()
    assert seen[1]["current"] == "primary"
    assert "FNO v26" not in str(seen[1])
    await send(sid, "之前的进度？", "c")
    assert repo.session_path(pid, sid) == second
    await send(sid, "回到第一项研究", "d")
    assert repo.session_path(pid, sid) == primary
    result = await send(sid, "复制原来的计划做独立对照实验", "e")
    assert '"completed"' in result.text, result.text
    fork = repo.session_path(pid, sid)
    assert fork not in (primary, second)
    assert (fork / "plan/plan.md").read_text() == "FNO v26"
    assert repo.session_path(pid, old["id"]) == primary
    assert repo.workspace_catalogue(pid).read()["active"] == "primary"


async def test_material_selection_is_not_a_fork(project_chat, monkeypatch):
    client, headers, url, pid, create, send = project_chat
    repo = get_project_repository()
    sid = (await create(researchWorkspaceId="primary"))["id"]
    primary = repo.session_path(pid, sid)
    (primary / "paper/manuscript.pdf").write_bytes(b"FNO")
    from io import BytesIO

    for name in ("measurements.txt", "unused.txt"):
        await asyncio.to_thread(
            repo.add_session_material,
            pid,
            sid,
            filename=name,
            stream=BytesIO(b"values"),
            uploaded_by="owner",
            note="",
            source="upload",
        )
    uploaded = await client.post(
        url + "/" + sid + "/files", headers=headers, files={"file": ("new.txt", b"new")}
    )
    assert uploaded.json()["staged"]
    assert not (primary / "sources/new.txt").exists()
    seen = decisions(
        monkeypatch,
        {
            "action": "create",
            "title": "New",
            "materials": [{"workspace_id": "primary", "name": "measurements.txt"}],
        },
    )
    result = await send(sid, "仅复用 measurements.txt 和本次上传的文件", "materials")
    assert '"completed"' in result.text, result.text
    folder = repo.session_path(pid, sid)
    assert seen[0]["attachments"] == ["new.txt"]
    assert (folder / "sources/new.txt").read_bytes() == b"new"
    assert (folder / "sources/measurements.txt").read_bytes() == b"values"
    assert not (folder / "sources/unused.txt").exists()
    assert not (folder / "paper/manuscript.pdf").exists()


async def test_invalid_decisions_never_fall_back_to_active(project_chat, monkeypatch):
    client, headers, url, pid, create, send = project_chat
    sid = (await create())["id"]
    repo = get_project_repository()
    decisions(
        monkeypatch,
        {"action": "use", "workspace_id": "other-project"},
        {"action": "create", "materials": [{"workspace_id": "primary", "name": "../paper.pdf"}]},
        {"action": "use", "workspace_id": "primary", "path": "/tmp/arbitrary"},
    )
    for i in range(3):
        res = await send(sid, "继续", str(i))
        assert '"incomplete"' in res.text, res.text
        assert (await client.get(url + "/" + sid, headers=headers)).json()[
            "researchWorkspace"
        ] is None
        assert len(repo.workspace_catalogue(pid).read()["workspaces"]) == 1


async def test_withdraw_while_selecting_cannot_bind(project_chat, monkeypatch, runtime_client):  # noqa: F811
    from sqlalchemy import select

    from app.models.execution import Command

    client, headers, url, pid, create, send = project_chat
    sid = (await create())["id"]
    selected, release = asyncio.Event(), asyncio.Event()

    async def paused(backend, brief):
        selected.set()
        await asyncio.wait_for(release.wait(), timeout=15)
        return routing.Choice(action="create", title="withdrawn"), 0

    monkeypatch.setattr(routing, "choose", paused)
    first = asyncio.create_task(send(sid, "create", "first"))
    try:
        await asyncio.wait_for(selected.wait(), timeout=10)
        async with runtime_client[1]() as db:
            command = await db.scalar(select(Command).where(Command.session_id == sid))
        result = await client.delete(f"{url}/{sid}/queued-inputs/{command.id}", headers=headers)
        assert result.status_code == 204, result.text
    finally:
        release.set()
        await asyncio.wait_for(first, timeout=10)
    data = get_project_repository().workspace_catalogue(pid).read()
    assert sid not in data["sessions"] and len(data["workspaces"]) == 1


async def test_three_studies_in_one_live_conversation(project_chat, runtime_client, monkeypatch):  # noqa: F811
    """Real API, SQLite, routing bridge and worker. Only the model endpoint is simulated."""
    import json

    from sqlalchemy import select

    from app.config import settings
    from app.models.model_backend import ModelBackendConfig
    from app.services.harness_sessions import harness_session_manager

    client, headers, url, pid, create, send = project_chat
    requests = []
    routes = []
    reviews = []

    async def handle(reader, writer):
        header = await reader.readuntil(b"\r\n\r\n")
        size = next(
            int(line.split(":")[1])
            for line in header.decode().splitlines()
            if line.lower().startswith("content-length:")
        )
        req = json.loads(await reader.readexactly(size))
        text = json.dumps(req["messages"], ensure_ascii=False)
        if "You select the scope" in text:
            assert not req.get("tools")
            routes.append(json.loads(req["messages"][-1]["content"]))
            answer = json.dumps({"action": "create", "title": routes[-1]["message"]})
        elif "independent scope checker" in text:
            assert not req.get("tools")
            reviews.append(json.loads(req["messages"][-1]["content"]))
            answer = json.dumps({"verdict": "interim", "reason": "Clarification only."})
        else:
            if req.get("tools"):
                requests.append(text)
            answer = "请说明希望研究的边界条件。"
        chunk = {
            "id": "stub",
            "created": 123,
            "model": "stub-model",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "delta" if req.get("stream") else "message": {
                        "role": "assistant",
                        "content": answer,
                    },
                }
            ],
            "usage": {"total_tokens": 21, "prompt_tokens": 10, "completion_tokens": 11},
        }
        if req.get("stream"):
            payload = ("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode()
            mime = b"text/event-stream"
        else:
            payload = json.dumps(chunk).encode()
            mime = b"application/json"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: "
            + mime
            + b"\r\nConnection: close\r\nContent-Length: "
            + str(len(payload)).encode()
            + b"\r\n\r\n"
            + payload
        )
        await writer.drain()
        writer.close()

    monkeypatch.setattr(settings, "harness_bridge_enabled", True)
    monkeypatch.setattr(settings, "database_url", str(runtime_client[1].kw["bind"].url))
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with runtime_client[1]() as db:
            backend = await db.scalar(
                select(ModelBackendConfig).where(ModelBackendConfig.provider == "demo")
            )
            backend.provider = "local"
            backend.base_url = f"http://127.0.0.1:{port}/v1"
            backend.model = "stub-model"
            backend.last_probe_ok = True
            backend.context_window_tokens = 128000
            await db.commit()
        sid = (await create())["id"]
        try:
            paths = []
            for i, label in enumerate(("FNO_PROBE", "FOAM_PROBE", "LLM_PROBE")):
                res = await asyncio.wait_for(send(sid, label, str(i)), 60)
                assert '"completed"' in res.text, res.text[-1000:]
                assert len(routes) == i + 1
                assert len(reviews) == i + 1
                assert reviews[-1]["human"] == [label]
                assert "边界条件" in reviews[-1]["reply"]
                assert requests and label in requests[-1]
                for earlier in routes[:-1]:
                    assert earlier["message"] not in requests[-1]
                assert "workspace_dir" not in routes[-1]
                paths.append(get_project_repository().session_path(pid, sid))
            assert len(set(paths)) == 3
        finally:
            await harness_session_manager.terminate_session(pid, sid)


async def test_first_use_then_switch_does_not_redirect_old_pdf_links(
    project_chat,
    monkeypatch,
    runtime_client,  # noqa: F811
):
    from sqlalchemy import select

    from app.models.execution import Command

    client, headers, url, pid, create, send = project_chat
    sid = (await create())["id"]
    repo = get_project_repository()
    seen = decisions(
        monkeypatch,
        {"action": "clarify", "text": "要继续哪一项？"},
        {"action": "create", "title": "FNO", "answers_clarification": True},
        {"action": "create", "title": "OpenFOAM"},
    )
    await send(sid, "研究湍流", "one")
    detail = (await client.get(f"{url}/{sid}", headers=headers)).json()
    assert detail["usage"]["totalTokens"] == 17
    result = await send(sid, "先开新课题 FNO", "two")
    assert '"completed"' in result.text, result.text
    assert seen[1]["pending_request"] == "研究湍流"
    first = repo.session_path(pid, sid)
    assert first == repo.project_path(pid)
    (first / "paper/manuscript.pdf").write_bytes(b"FNO")
    async with runtime_client[1]() as db:
        cmd = await db.scalar(select(Command).where(Command.idempotency_key == f"input:{sid}:two"))
        assert "研究湍流" in cmd.payload["message"]
        run = cmd.run_id
    await send(sid, "新课题 OpenFOAM", "three")
    second = repo.session_path(pid, sid)
    assert first != second
    (second / "paper/manuscript.pdf").write_bytes(b"OpenFOAM")
    url = f"/api/v1/projects/{pid}/repository/raw"
    params = {"sessionId": sid, "path": "paper/manuscript.pdf"}
    assert (await client.get(url, params=params, headers=headers)).content == b"OpenFOAM"
    params["runId"] = run
    res = await client.get(url, params=params, headers=headers)
    assert res.content == b"FNO", res.text
    params["sessionId"] = (await create(researchWorkspaceId="primary"))["id"]
    assert (await client.get(url, params=params, headers=headers)).status_code == 404


async def test_two_simultaneous_creates_have_separate_roots(project_chat, monkeypatch):
    _, _, _, pid, create, send = project_chat
    a, b = (await create())["id"], (await create())["id"]
    gate = asyncio.Barrier(2)

    async def choose(backend, brief):
        await asyncio.wait_for(gate.wait(), timeout=15)
        return routing.Choice(action="create", title=brief["message"]), 0

    monkeypatch.setattr(routing, "choose", choose)
    outcomes = await asyncio.gather(send(a, "study A", "one"), send(b, "study B", "one"))
    for res in outcomes:
        assert '"completed"' in res.text, res.text
    repo = get_project_repository()
    assert repo.session_path(pid, a) != repo.session_path(pid, b)
    assert len(repo.workspace_catalogue(pid).read()["workspaces"]) == 2


async def test_staged_file_conflict_preserves_binding_and_both_originals(project_chat, monkeypatch):
    from io import BytesIO

    client, headers, url, pid, create, send = project_chat
    repo = get_project_repository()
    old = (await create(automaticWorkspace=False))["id"]
    primary = repo.session_path(pid, old)
    await asyncio.to_thread(
        repo.add_session_material,
        pid,
        old,
        filename="mesh.txt",
        stream=BytesIO(b"old"),
        uploaded_by="owner",
        note="",
        source="upload",
    )
    sid = (await create())["id"]
    decisions(
        monkeypatch,
        {"action": "use", "workspace_id": "primary"},
        {"action": "create", "title": "separate"},
    )
    uploaded = await client.post(
        f"{url}/{sid}/files", headers=headers, files={"file": ("mesh.txt", b"new")}
    )
    assert uploaded.status_code == 201
    result = await send(sid, "continue", "one")
    assert "mesh.txt" in result.text
    assert sid not in repo.workspace_catalogue(pid).read()["sessions"]
    assert (primary / "sources/mesh.txt").read_bytes() == b"old"
    await send(sid, "new study", "two", retry_of="one")
    assert (repo.session_path(pid, sid) / "sources/mesh.txt").read_bytes() == b"new"


async def test_retries_do_not_reinterpret_or_duplicate_the_first_input(project_chat, monkeypatch):
    client, headers, url, pid, create, send = project_chat
    sid = (await create())["id"]
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def choose(backend, brief):
        calls.append(brief)
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=15)
        return routing.Choice(action="create", title="unique"), 0

    monkeypatch.setattr(routing, "choose", choose)
    first = asyncio.create_task(send(sid, "first study", "same"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        retry = await send(sid, "first study", "same")
        assert "queued" in retry.text
    finally:
        release.set()
        await asyncio.wait_for(first, timeout=25)
    assert len(calls) == 1
    messages = (await client.get(f"{url}/{sid}/messages", headers=headers)).json()
    assert len([item for item in messages["items"] if item["role"] == "user"]) == 1
