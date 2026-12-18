"""会话诊断包：人点一下，拿到的 zip 里就是说清「出了什么事」要的全部记录。

判据写在人会拿它做什么上：

- 会话派出去的**每一个** run 都在里面，不只是调度器那一个 —— 节点里出的错
  在子 run 的目录里（本机实测一个会话 12 个子 run，与调度器目录平级）。
- 同一时段与本会话关联的后端日志在里面，更早的不在；traceback 跟着它那条记录走。
- 模型的 key 一个字节都不出门，哪个文件里都没有。
- 组织服务器上，别人的日志不进包。
- 打完的临时文件不留在服务器上。
- worker 跑到一半死掉，它临终说的话进后端日志 —— 诊断包截日志就截得到它。
"""
from __future__ import annotations

# ruff: noqa: F811  （`runtime_client` 是借来的 pytest fixture，参数名遮住导入名是它的正常长相）
import asyncio
import io
import json
import logging
import os
import sys
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.config import the_data_root
from app.models.execution import ExecutionEvent, Run, SessionMessage, SessionProjection
from app.models.model_backend import ModelBackendConfig
from app.services import session_diagnostics as diagnostics
from app.services.model_backends import encrypt_api_key
from app.services.project_repository import get_project_repository
from app.services.session_diagnostics import (
    slice_backend_log,
    write_diagnostics_bundle,
)

from .test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401

#: 故意不长成 `sk-…`：抹掉它的必须是「按库里的原值抹」，不是形状兜底。
SECRET = "ds-live-7f3a9c2e5b8d1f40a6c3e9b2"


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S") + ",123"


def _log_line(moment: datetime, message: str) -> str:
    return f"timestamp={_stamp(moment)} | level=INFO | logger=app.test | message={message}\n"


async def _open_session(client: AsyncClient, token: str) -> tuple[str, str]:
    projects = await client.get("/api/v1/projects/", headers=_headers(token))
    assert projects.status_code == 200, projects.text
    project_id = projects.json()[0]["id"]
    created = await client.post(
        f"/api/v1/projects/{project_id}/sessions",
        headers=_headers(token),
        json={"title": "诊断包"},
    )
    assert created.status_code == 201, created.text
    return project_id, created.json()["id"]


def _seed_runs(runs_root: Path, project_id: str, session_id: str) -> dict[str, Path]:
    orchestrator = runs_root / f"orchestrator__{project_id}__session__{session_id}"
    child = runs_root / "1788723286-9837f2"
    (orchestrator / "event_blobs").mkdir(parents=True)
    child.mkdir(parents=True)
    (orchestrator / "events.jsonl").write_text(
        json.dumps({"type": "started", "env": {"LLM_API_KEY": SECRET}}) + "\n", encoding="utf-8"
    )
    (orchestrator / "transcript.jsonl").write_text(
        '{"role": "user", "content": "开始"}\n', encoding="utf-8"
    )
    (orchestrator / "event_blobs" / "a43c.bin").write_bytes(b"\x00\x01blob")
    (child / "events.jsonl").write_text(
        '{"type": "error", "message": "节点里真正出的错"}\n', encoding="utf-8"
    )
    return {"orchestrator": orchestrator, "child": child}


def _members(payload: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.mark.asyncio
async def test_the_bundle_carries_every_run_the_logs_of_that_time_and_no_key(
    runtime_client, tmp_path, monkeypatch
) -> None:
    client, factory = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)

    # 别人配的后端也算：抹的是这台后端握着的**每一把** key，不只是这个会话用的那把。
    someone = str(uuid4())
    async with factory() as db:
        db.add(ModelBackendConfig(
            scope_kind="personal", scope_id=someone, provider="openai_compatible",
            display_name="真 key", model="m", base_url="http://provider.invalid/v1",
            credential_source="encrypted", encrypted_api_key=encrypt_api_key(SECRET),
            created_by_user_id=someone,
        ))
        await db.commit()
        session = await db.scalar(
            select(SessionProjection).where(SessionProjection.session_id == session_id)
        )
        created_local = session.created_at.astimezone().replace(tzinfo=None)

    runs_root = get_project_repository().session_runtime_path(project_id, session_id)
    runs = _seed_runs(runs_root, project_id, session_id)
    # worker 的套接字这一类「不是普通文件」的东西：打不进 zip，也不该跟过去。
    # 用命名管道造它（套接字路径在这层嵌套目录下会超 104 字节的上限）。
    special = hasattr(os, "mkfifo")
    if special:
        os.mkfifo(runs["orchestrator"] / "execution.json")

    logs = the_data_root() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "backend.log").write_text(
        _log_line(created_local - timedelta(days=2), "两天前的事，不该进包")
        + _log_line(created_local, f"GET /sessions/sibling/events?ref={session_id} private-sibling")
        + _log_line(created_local, "private-unrelated")
        + f"Traceback mentions {session_id} but belongs to another session.\n"
        + _log_line(created_local + timedelta(seconds=5), f"{session_id} 会话开始后出的错")
        + 'Traceback (most recent call last):\n  File "x.py", line 1\nValueError: 跟着上一条走\n'
        + _log_line(
            created_local + timedelta(seconds=6),
            f"GET /sessions/{session_id}/x Authorization=Bearer {'a' * 32}",
        ),
        encoding="utf-8",
    )
    for name in ("shell.log", "permissions.jsonl", "permissions-snapshot.json", "unrelated.log"):
        (logs / name).write_text("private-machine-log", encoding="utf-8")
    for name in (
        "scratch/events.jsonl",
        "conversation.json",
        ".chat.lock",
        "skill_snapshot.json",
        "first_turn_node_inputs.json",
        ".platform-runtime-identity.json",
        "private-data.txt",
    ):
        output = runs["orchestrator"] / name
        output.parent.mkdir(exist_ok=True)
        output.write_text("private-duplicate", encoding="utf-8")

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    response = await client.get(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/diagnostics",
        headers=_headers(token),
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert f"session-diagnostics-{session_id[:8]}-" in response.headers["content-disposition"]

    members = _members(response.content)
    orchestrator = f"runs/{runs['orchestrator'].name}"
    for name in (
        f"{orchestrator}/events.jsonl",
        f"{orchestrator}/transcript.jsonl",
        f"runs/{runs['child'].name}/events.jsonl",
        "logs/backend.log",
        "manifest.json",
        "README.txt",
    ):
        assert name in members, f"{name} 应当在包里；实际：{sorted(members)}"
    assert "节点里真正出的错" in members[f"runs/{runs['child'].name}/events.jsonl"].decode()

    for name, data in members.items():
        assert SECRET.encode() not in data, f"模型 key 出现在 {name} 里"
    assert b"[REDACTED]" in members[f"{orchestrator}/events.jsonl"]

    backend_log = members["logs/backend.log"].decode()
    assert "会话开始后出的错" in backend_log
    assert "ValueError: 跟着上一条走" in backend_log, "traceback 要跟着它那条记录一起进包"
    assert "两天前的事" not in backend_log
    assert "a" * 32 not in backend_log, "Bearer 后面那串也要抹"

    manifest = json.loads(members["manifest.json"])
    assert manifest["session"]["id"] == session_id
    assert manifest["scope"] == "detailed"
    assert manifest["timeline"]["runs"]["items"] == []
    assert manifest["timeline"]["events"]["items"] == []
    assert f"{orchestrator}/event_blobs/a43c.bin" not in members
    assert "logs/shell.log" not in members
    assert all("private-" not in name for name in members)
    for data in members.values():
        assert b"private-" not in data and str(tmp_path).encode() not in data
    assert "title" not in manifest["session"] and "git_worktree_path" not in manifest["session"]
    assert manifest["app"]["profile"] == "personal"
    assert manifest["redactions"] >= 2
    if special:
        assert f"{orchestrator}/execution.json" not in members
        assert {"path": f"{orchestrator}/execution.json", "reason": "不是普通文件"} in manifest[
            "skipped"
        ]

    assert list(scratch.iterdir()) == [], "打完的 zip 不许留在服务器的临时目录里"


@pytest.mark.asyncio
async def test_someone_who_cannot_see_the_session_cannot_download_it(runtime_client) -> None:
    client, _ = runtime_client
    owner = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, owner)
    outsider = await _token(client, "outsider@other.local")
    response = await client.get(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/diagnostics",
        headers=_headers(outsider),
    )
    assert response.status_code in {403, 404}, response.text
    assert not response.content.startswith(b"PK"), "拒绝的时候不许把包也带出去"


def test_on_an_org_server_only_records_naming_this_session_leave(tmp_path) -> None:
    """组织服务器的日志是很多人共用的：只收点名这个会话或项目的记录，别的日志文件不收。"""
    now = datetime.now().replace(microsecond=0)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "backend.log").write_text(
        _log_line(now, "GET /api/v1/projects/proj-mine/sessions/sess-mine/events")
        + _log_line(now, "GET /api/v1/projects/proj-mine/sessions/sess-mine-sibling/events")
        + _log_line(now, "GET /api/v1/projects/proj-mine/sessions/sess-other/events")
        + _log_line(now, "别人的会话 sess-theirs 出错了")
        + "Traceback: 别人的 traceback\n"
        + _log_line(now, "Harness worker for proj-mine/sess-mine exited mid-session")
        + "worker stderr 的续行\n",
        encoding="utf-8",
    )
    (logs / "shell.log").write_text("整台机器的壳日志\n", encoding="utf-8")

    bundle = write_diagnostics_bundle(
        project_id="proj-mine", session_id="sess-mine", session_facts={},
        session_created_at=None, runs_root=None, logs_dir=logs, secrets=(),
        shared_log=True, profile_label="org", app_version="0.5.3", destination_dir=tmp_path,
    )
    try:
        members = _members(bundle.path.read_bytes())
    finally:
        bundle.path.unlink()
    text = members["logs/backend.log"].decode()
    assert "sess-mine/events" in text
    assert "worker stderr 的续行" in text
    assert "sess-theirs" not in text and "别人的 traceback" not in text
    assert "sess-mine-sibling" not in text and "sess-other" not in text
    assert "logs/shell.log" not in members
    assert bundle.manifest["app"]["profile"] == "org"


def test_the_org_server_is_wired_to_filter_through_the_assembly(monkeypatch) -> None:
    """「日志是不是共用的」由装配层回答；组织档起的后端，打包时真的走过滤。"""
    from app.config import settings
    from app.services.session_diagnostics import build_for_session

    monkeypatch.setattr(settings, "profile", "org")
    now = datetime.now().replace(microsecond=0)
    logs = the_data_root() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "backend.log").write_text(
        _log_line(now, "GET /api/v1/projects/p-wired/sessions/s-wired/events")
        + _log_line(now, "别人的会话 s-other"),
        encoding="utf-8",
    )
    bundle = build_for_session(
        project_id="p-wired", session_id="s-wired", session_facts={},
        session_created_at=None, secrets=(),
    )
    try:
        text = _members(bundle.path.read_bytes())["logs/backend.log"].decode()
    finally:
        bundle.path.unlink()
    assert "s-wired/events" in text and "s-other" not in text
    assert bundle.manifest["app"]["profile"] == "org"


def test_an_oversized_log_keeps_its_tail_and_an_oversized_snapshot_is_named_not_packed(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(diagnostics, "FILE_CAP_BYTES", 64)
    runs = tmp_path / "runs" / "orchestrator__p__session__s"
    runs.mkdir(parents=True)
    lines = [json.dumps({"n": index}) for index in range(40)]
    (runs / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (runs / "activity.json").write_bytes(b"\x00" * 1000)

    bundle = write_diagnostics_bundle(
        project_id="p", session_id="s", session_facts={}, session_created_at=None,
        runs_root=tmp_path / "runs", logs_dir=tmp_path / "no-logs", secrets=(),
        shared_log=False, profile_label="personal", app_version=None, destination_dir=tmp_path,
    )
    try:
        members = _members(bundle.path.read_bytes())
    finally:
        bundle.path.unlink()
    kept = members["runs/orchestrator__p__session__s/events.jsonl"].decode().splitlines()
    assert kept[-1] == lines[-1], "出事的地方通常在最后 —— 留的必须是尾巴"
    assert all(json.loads(line) for line in kept), "从一个完整行开始，每一行都读得懂"
    assert "runs/orchestrator__p__session__s/activity.json" not in members
    skipped = {entry["path"]: entry for entry in bundle.manifest["skipped"]}
    assert skipped["runs/orchestrator__p__session__s/activity.json"]["bytes"] == 1000


def test_the_log_slice_drops_the_oldest_records_when_it_is_too_big(tmp_path) -> None:
    now = datetime.now().replace(microsecond=0)
    log = tmp_path / "backend.log"
    log.write_text(
        "".join(_log_line(now, f"第 {index} 条") for index in range(100)), encoding="utf-8"
    )
    data, facts = slice_backend_log(
        log, since_local=now - timedelta(minutes=1), naming=None, cap_bytes=500
    )
    text = data.decode()
    assert "第 99 条" in text and "第 0 条" not in text
    assert facts["dropped_oldest_for_size"] > 0


@pytest.mark.asyncio
async def test_a_worker_that_dies_mid_session_leaves_its_reason_in_the_backend_log(caplog) -> None:
    """退出原因从前只拼进那一轮的失败信息；后端日志里没有，诊断包就截不到。"""
    from app.services.harness_runtime import _drain_stderr
    from app.services.harness_sessions import _ProjectHarnessSession

    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        f"import sys; sys.stderr.write('ModuleNotFoundError: boom {SECRET}'); sys.exit(3)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    session = _ProjectHarnessSession(
        project_id="proj-1", session_id="sess-1", owner_user_id="u1",
        platform_context_hash=None,
        process=process, stderr_task=asyncio.create_task(_drain_stderr(process.stderr)),
        provider_secrets=(SECRET,),
    )
    await process.wait()
    with caplog.at_level(logging.ERROR, logger="app.services.harness_sessions"):
        first = await session._process_exit_error()
        await session._process_exit_error()
    records = [r.getMessage() for r in caplog.records if "exited mid-session" in r.getMessage()]
    assert len(records) == 1, f"每次再问都会再算一遍，日志只该记一次；实际 {len(records)} 次"
    assert "proj-1/sess-1" in records[0]
    assert "exit code 3" in records[0]
    assert "ModuleNotFoundError: boom" in records[0]
    assert SECRET not in records[0]
    assert "ModuleNotFoundError" in str(first)


# ── 界面会抹的，包里也抹；只抹密钥，不剪证据 ──────────────────────────────────


def test_what_the_ui_would_hide_does_not_leave_in_the_bundle(tmp_path) -> None:
    """诊断包和界面入库用**同一个**「什么算密钥」（``app.services.redaction``）。

    审查时的探针：这些值曾经原样进了包 —— 包只认模型 key 的原值和 sk-/Bearer 两种形状，
    而界面入库那一层早就抹它们。运行目录里 worker 的 ``spawn_token`` 同理。
    """
    connection = "postgresql://alice:hunter2pass@db.internal:5432/research"
    aws = "AKIA" + "IOSFODNN7EXAMPL1"
    github = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\n-----END RSA PRIVATE KEY-----"
    spawn_token = "st-9f1e2d3c4b5a69788796a5b4c3d2e1f0"
    evidence = "/Users/someone/afs/project-worktrees/p/s/results/table.csv"
    runs = tmp_path / "runs" / "orchestrator__p__session__s"
    (runs / "event_blobs").mkdir(parents=True)
    (runs / "events.jsonl").write_text(
        json.dumps({"type": "tool_result", "env": {"DATABASE_URL": connection},
                    "output": f"aws={aws} gh={github}", "password": "p@ssw0rd-plain",
                    "cookie": "session=abcdef0123456789", "path": evidence}) + "\n",
        encoding="utf-8",
    )
    (runs / "activity.json").write_text(
        json.dumps({"pid": 4242, "spawn_token": spawn_token}, indent=2), encoding="utf-8")
    (runs / "transcript.jsonl").write_text(f"模型写下的笔记\n{pem}\n", encoding="utf-8")
    (runs / "event_blobs" / "b1.bin").write_bytes(
        b"\x00\xff\xfe" + f"Authorization: Bearer {github}".encode() + b"\x80\x81")

    bundle = write_diagnostics_bundle(
        project_id="p", session_id="s", session_facts={}, session_created_at=None,
        runs_root=tmp_path / "runs", logs_dir=tmp_path / "no-logs", secrets=(),
        shared_log=False, profile_label="personal", app_version=None, destination_dir=tmp_path,
    )
    try:
        members = _members(bundle.path.read_bytes())
    finally:
        bundle.path.unlink()
    everything = b"\n".join(members.values())
    for secret in (connection, "hunter2pass", aws, github, "MIIEow", spawn_token,
                   "p@ssw0rd-plain", "session=abcdef0123456789"):
        assert secret.encode() not in everything, f"{secret!r} 出了门"
    assert "runs/orchestrator__p__session__s/event_blobs/b1.bin" not in members
    blob, hits = diagnostics.Redactor([])((runs / "event_blobs" / "b1.bin").read_bytes())
    assert hits and github.encode() not in blob
    assert blob.startswith(b"\x00\xff\xfe") and blob.endswith(b"\x80\x81"), "二进制原样往返"
    # 只抹密钥，不做界面那套截断和路径缩写：诊断要的是原样的证据。
    events = members["runs/orchestrator__p__session__s/events.jsonl"].decode()
    assert evidence in events, "绝对路径被缩写了 —— 那是界面展示的事，诊断包要原样"
    assert '"type": "tool_result"' in events




async def test_a_second_bundle_while_one_is_building_is_told_to_wait(runtime_client) -> None:
    """同一时间只打一个：第二个直接 429，不去占仓库读写共用的线程池。"""
    from app.api.v1 import sessions as sessions_api

    client, _ = runtime_client
    owner = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, owner)
    assert sessions_api._DIAGNOSTICS_SLOT.acquire(blocking=False), "前提：没有别的在打"
    try:
        response = await client.get(
            f"/api/v1/projects/{project_id}/sessions/{session_id}/diagnostics",
            headers=_headers(owner),
        )
    finally:
        sessions_api._DIAGNOSTICS_SLOT.release()
    assert response.status_code == 429, response.text
    assert response.headers.get("retry-after")


def test_logs_count_toward_the_whole_bundle_cap(tmp_path, monkeypatch) -> None:
    """整包上限对运行记录和日志一视同仁 —— 日志曾经不计入。"""
    monkeypatch.setattr(diagnostics, "TOTAL_CAP_BYTES", 200)
    now = datetime.now().replace(microsecond=0)
    runs = tmp_path / "runs" / "orchestrator__p__session__s"
    runs.mkdir(parents=True)
    (runs / "events.jsonl").write_text("x" * 150 + "\n", encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "backend.log").write_text(_log_line(now, "s " + "y" * 120), encoding="utf-8")

    bundle = write_diagnostics_bundle(
        project_id="p", session_id="s", session_facts={}, session_created_at=None,
        runs_root=tmp_path / "runs", logs_dir=logs, secrets=(),
        shared_log=False, profile_label="personal", app_version=None, destination_dir=tmp_path,
    )
    try:
        members = _members(bundle.path.read_bytes())
    finally:
        bundle.path.unlink()
    assert "logs/backend.log" not in members
    assert "logs/backend.log" in {entry["path"] for entry in bundle.manifest["skipped"]}
    assert sum(len(data) for name, data in members.items()
               if name not in {"manifest.json", "README.txt"}) <= 200


def test_one_log_record_bigger_than_the_cap_keeps_its_tail(tmp_path) -> None:
    now = datetime.now().replace(microsecond=0)
    log = tmp_path / "backend.log"
    log.write_text(_log_line(now, "开头" + "z" * 2000 + "结尾在这"), encoding="utf-8")
    data, _facts = slice_backend_log(
        log, since_local=now - timedelta(minutes=1), naming=None, cap_bytes=300)
    assert len(data) <= 300
    assert "结尾在这" in data.decode("utf-8", errors="replace")


@pytest.mark.asyncio
async def test_the_bundle_carries_the_environment_report_and_the_permission_records(
    runtime_client, tmp_path, monkeypatch
) -> None:
    """窄单 B #1217 判据 4 + G #1222 判据 4：条幅读的那份环境报告原文在 logs/、摘要在 manifest 的
    environment 节；icacls 账本与权限快照跟着 logs/ 进包。"""
    from app.services import permissions_snapshot

    client, _factory = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)

    changed = {
        "type": "environment_warning", "code": "data_root_permissions_changed", "severity": "degraded",
        "path": str(the_data_root() / "harness-state"), "error": "DACL 变了", "changed_by_us": False,
    }
    monkeypatch.setattr(permissions_snapshot, "_latest_change", changed)
    logs = the_data_root() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "permissions.jsonl").write_text('{"path": "x", "before": "a", "after": "b", "rc": 0}\n', encoding="utf-8")
    (logs / "permissions-snapshot.json").write_text('{"app_version": "0.5.7", "entries": {}}', encoding="utf-8")

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    response = await client.get(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/diagnostics", headers=_headers(token)
    )
    assert response.status_code == 200, response.text
    members = _members(response.content)
    for name in ("logs/environment.json", "logs/permissions.jsonl", "logs/permissions-snapshot.json"):
        assert name in members, f"{name} 应当在包里；实际：{sorted(members)}"
    report = json.loads(members["logs/environment.json"])
    assert [w["code"] for w in report["warnings"]] == ["data_root_permissions_changed"]
    section = json.loads(members["manifest.json"])["environment"]
    assert section["file"] == "logs/environment.json"
    assert section["warnings"] == [{"code": "data_root_permissions_changed", "severity": "degraded",
                                    "path": changed["path"]}]


def test_a_bundle_without_an_environment_report_says_so(tmp_path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    bundle = write_diagnostics_bundle(
        project_id="p", session_id="s" * 8, session_facts={}, session_created_at=None,
        runs_root=None, logs_dir=logs, secrets=[], shared_log=False, profile_label="personal",
        app_version=None, destination_dir=tmp_path,
    )
    try:
        assert "unavailable" in bundle.manifest["environment"]
        assert "logs/environment.json" in _members(bundle.path.read_bytes())
    finally:
        bundle.path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_summary_without_run_files_shows_scoped_recent_failure_even_after_archive(
    runtime_client, monkeypatch,
):
    from app.api.v1 import sessions as api

    client, factory = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project, session_id = await _open_session(client, token)
    _, sibling = await _open_session(client, token)
    now = datetime.now(UTC)
    async with factory() as db:
        session = await db.get(SessionProjection, session_id)
        session.title = "private-title"
        session.lifecycle_status = "archived"
        scope = dict(tenant_id=session.tenant_id, workspace_id=session.workspace_id,
                     project_id=project, session_id=session_id)
        for i in range(21):
            db.add(
                Run(
                    **scope,
                    id=f"run-{i}",
                    node_type="experiment",
                    status="failed",
                    created_at=now + timedelta(seconds=i),
                    retry_count=2,
                    summary={
                        "failure": {
                            "code": "worker_failed" if i != 10 else "/private-code/user path",
                            "message": "private-detail",
                        }
                    },
                )
            )
        db.add(Run(**{**scope, "session_id": sibling}, id="sibling-run",
                   status="running", created_at=now + timedelta(minutes=1)))
        db.add(SessionMessage(
            session_id=session_id, sequence=102, role="user", content="private-conversation",
            actor_user_id="private-user", run_id="run-20",
        ))
        await db.flush()
        for i in range(1, 102):
            db.add(ExecutionEvent(
                **scope, id=f"event-{i}", sequence=i, run_id="run-20", attempt_no=3,
                kind="tool.failed", occurred_at=now, origin="raw_transcript",
                payload={"text": "private-payload"}, visibility="standard", adapter_version="1",
            ))
        await db.commit()

    async def report(*args, **kwargs):
        return {"source": "live", "warnings": [{"code": "environment_warning",
                "severity": "degraded", "path": "/private-path", "details": "x" * 3_000_000}]}

    def unavailable(*args):
        pytest.fail("Summary must not browse the session runtime")

    monkeypatch.setattr(api, "current_environment", report)
    monkeypatch.setattr(diagnostics, "session_runs_root", unavailable)
    url = f"/api/v1/projects/{project}/sessions/{session_id}/diagnostics/summary"
    response = await client.get(url, headers=_headers(token))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert "diagnostics-summary-" in response.headers["content-disposition"]
    files = _members(response.content)
    assert set(files) == {"README.txt", "manifest.json"}
    assert (
        b"private-" not in b"".join(files.values()) and b"sibling-run" not in files["manifest.json"]
    )
    manifest = json.loads(files["manifest.json"])
    assert manifest["scope"] == "summary" and not manifest["sources"]
    for value in (
        "worker_failed",
        "tool.failed",
        "run-20",
        manifest["request_id"],
        "environment_warning",
    ):
        assert value.encode() in files["README.txt"]
    assert manifest["timeline"]["runs"]["items"][9]["failure_code"] is None
    assert manifest["session"]["lifecycle_status"] == "archived"
    assert manifest["environment"]["warnings"] == [
        {"code": "environment_warning", "severity": "degraded"}
    ]
    assert manifest["request_id"] == response.headers["x-request-id"]
    runs = manifest["timeline"]["runs"]
    assert runs["has_older"] and len(runs["items"]) == 20
    last = runs["items"][-1]
    assert (
        last["id"] == "run-20"
        and last["failure_code"] == "worker_failed"
        and last["retry_count"] == 2
    )
    events = manifest["timeline"]["events"]
    assert events["has_older"] and [e["sequence"] for e in events["items"]] == list(range(2, 102))
    assert events["items"][-1]["kind"] == "tool.failed"
    messages = manifest["timeline"]["messages"]["items"]
    assert messages[-1]["role"] == "user" and messages[-1]["sequence"] == 102
    async with factory() as db:
        assert (await db.get(SessionProjection, session_id)).lifecycle_status == "archived"


def test_unreadable_log_directory_and_secret_filename_do_not_spoil_export(tmp_path, monkeypatch):
    logs, runs = tmp_path / "logs", tmp_path / "runs"
    logs.mkdir()
    runs.mkdir()
    (runs / (SECRET + ".txt")).write_bytes(b"private-content")
    (runs / "events.jsonl").write_text("evidence")
    original = Path.lstat

    def denied(path):
        if path == logs / "backend.log":
            raise PermissionError("denied")
        return original(path)

    monkeypatch.setattr(Path, "lstat", denied)
    bundle = write_diagnostics_bundle(
        project_id="p", session_id="s", session_facts={}, session_created_at=None,
        runs_root=runs, logs_dir=logs, secrets=[SECRET], shared_log=False,
        profile_label="personal", app_version=None, destination_dir=tmp_path,
    )
    files = _members(bundle.path.read_bytes())
    assert not any(SECRET in name for name in files)
    assert SECRET.encode() not in b"".join(files.values())
    assert files["runs/events.jsonl"] == b"evidence"
    assert any(row["path"] == "logs/backend.log" and "PermissionError" in row["reason"]
               for row in json.loads(files["manifest.json"])["skipped"])


def test_detailed_archive_keeps_failure_and_current_turn_without_replaying_context(tmp_path):
    runs = tmp_path / "runs"
    folder = runs / "orchestrator__project__session__target"
    folder.mkdir(parents=True)
    seed = {"event": "loop_seed", "seed_bytes": 812, "messages": [
        {"role": "system", "content": "private-system"},
        {"role": "user", "content": "private-previous"},
        {"role": "user", "content": "current question"},
    ]}
    records = [
        seed, {"event": "hook_injection", "contents": ["private-document"], "count": 1},
        {"event": "llm_response", "reasoning_content": "private-reasoning", "content": "reply",
         "model_binding": {"base_url": "https://private-host", "provider": "model_provider"}},
        {"event": "error", "session_id": "target", "code": "worker_failed"},
        {"event": "error", "session_id": "another", "message": "private-other"},
    ]
    (folder / "transcript.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    (folder / "events.jsonl").write_text(
        json.dumps({"type": "transcript", "event": seed, "transcript_path": "/private-user"}) + "\n"
        + '{"event":"loop_seed","messages":["private-truncated"\n'
        + '{"event":"tool_result","result":"' + ("x" * (2 * 1024 * 1024)) + 'private-huge"}\n'
    )
    (folder / "activity.json").write_text('{"command":"private-process","state":"interrupted"}')
    archive = write_diagnostics_bundle(
        project_id="project", session_id="target", session_facts={"title": "private-title"},
        session_created_at=None, runs_root=runs, logs_dir=tmp_path / "logs", secrets=[],
        shared_log=False, profile_label="personal", app_version=None, destination_dir=tmp_path,
        environment={"source": "live", "data_root": "/private-location",
                     "doctor": {"secret": "private-note"}, "capabilities": {"readable": True}},
    )
    try:
        files = _members(archive.path.read_bytes())
    finally:
        archive.path.unlink()
    data = b"\n".join(files.values())
    assert b"private-" not in data
    assert data.count(b"current question") == 1
    for expected in (b"worker_failed", b"model_provider", b"reply", b"interrupted", b"readable",
                     b"record_too_large", b"invalid_json", b"different_session"):
        assert expected in data
    for name, value in files.items():
        if name.endswith(".jsonl"):
            assert all(json.loads(row) for row in value.splitlines())
