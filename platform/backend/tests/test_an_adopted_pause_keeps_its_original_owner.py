"""A backend restart does not invalidate the original worker's frozen offer.

The worker, socket, lock, Core approval and effect are real. The planner is a
fixed offline fixture, so these tests never call a model or a remote resource.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.services import harness_sessions as hs
from app.services.harness_contract import _harness_root, worker_addressing
from tests._live_worker import HARNESS_ROOT, runtime_layout, worker_env, wait_for_socket
from tests.test_a_restarted_backend_reattaches_its_worker import short_root


_APPROVAL_WORKER = r'''
import asyncio, json, os, pathlib, sys
sys.path.insert(0, sys.argv[1])
import platform_runtime as pr
from core import tool_registry
from core.harness import NodeHarness, SummarizerConfig
from core.llm import LLMMessage, LLMResponse
from core.project_workspace import working_directory
from shared.lib import dangerous_commands as danger

async def effect(*, state, value, **_):
    key = json.dumps({"value": value})
    if not danger.is_confirmed(state, key):
        return danger.build_pause_payload(state, tool="adopted_effect", text=key,
                                         category="audit", preview=key)
    path = working_directory(state) / "approved-effects.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"value": value, "pid": os.getpid()}) + "\n")
    return {"status": "success", "value": value, "pid": os.getpid(), "effect_path": str(path)}

tool_registry.register_tool(tool_registry.ToolDefinition(name="adopted_effect",
    description="An exact offline approval fixture", parameters_schema={"type":"object",
    "properties":{"value":{"type":"string"}},"required":["value"]}), effect)

class Planner:
    stream_display = None
    def __init__(self): self.calls = 0
    async def chat(self, messages, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(content=None, tool_calls=[{"id":"original-effect", "type":"function",
                "function":{"name":"adopted_effect","arguments":json.dumps({"value":"frozen"})}}],
                finish_reason="tool_calls", usage={})
        return LLMResponse(content="Original operation completed.",tool_calls=[],finish_reason="stop",usage={})

class Session(pr.PlatformSession):
    async def start(self):
        await super().start()
        self.harness = NodeHarness(node_type="_orchestrator", tools=["adopted_effect"], max_turns=2,
            summarizer=SummarizerConfig(enabled=False), loop_hooks_disable=["memory_delta","kb_delta",
            "turn_budget","memory_onboarding","law_review_gate"])
        self.messages = [LLMMessage(role="system", content="Execute the bounded offline fixture.")]

pr.PlatformSession = Session
emit = pr.JsonlEmitter(sys.stdout, pr.SecretFilter([]))
source = pr._control_request_source(sys.argv[2], emit.rebind_stream)
sys.stderr.write("ready\n");sys.stderr.flush()
try:
    asyncio.run(pr.serve_jsonl(source, emit, llm=Planner()))
finally:
    source.close()
'''


async def _noop(*args, **kwargs):
    return None


@pytest_asyncio.fixture
async def adopted_pause(short_root, monkeypatch):
    from app.config import settings
    p, s, owner = "adopt-project", "adopt-session", "adopt-owner"
    worktree_root = short_root / "wt"
    run_root = runtime_layout(worktree_root, p, s)
    run_root.parent.mkdir(parents=True)
    workspace = short_root / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.name", "Offline fixture"], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.email", "fixture@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(workspace), "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
    monkeypatch.setattr(settings, "project_worktree_root", str(worktree_root))
    monkeypatch.setattr(settings, "harness_root", str(HARNESS_ROOT))
    _harness_root.cache_clear()
    sock = worker_addressing().control_socket_path(short_root, p, s)
    token = "adoption-test-token"
    proc = subprocess.Popen([sys.executable, "-c", _APPROVAL_WORKER, str(HARNESS_ROOT), str(sock),
                             "--serve"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=worker_env(sock, spawn_token=token), start_new_session=True)
    session = None
    try:
        assert proc.stderr is not None and "ready" in proc.stderr.readline()
        wait_for_socket(sock)
        channel = await hs._connect_control_address(str(sock), spawn_token=token,
                                                    timeout_seconds=5, handshake=True)
        native = hs._ProjectHarnessSession(project_id=p,session_id=s,owner_user_id=owner,
            platform_context_hash=None,
            process=None, stderr_task=None, provider_secrets=(), spawn_token=token, channel=channel,
            worker=hs._ReattachedWorker(proc.pid))
        ready = await native._rpc_locked({"op":"init","request_id":"init-adoption",
            "tenant_id":"test-tenant","project_id":p,"session_id":s,
            "home_dir":str(short_root/"home"),"state_dir":str(run_root.parent),"workspace_dir":str(workspace)},
            terminal_types={"ready"},on_progress=_noop,on_protocol_event=_noop,timeout_seconds=20)
        assert ready["supports_mount_identity"] is True
        binding = hs.AppRunBinding(owner,s,ready["run_id"],s)
        async with native.claim():
            result = await native.turn(binding=binding,message="Run the exact bounded fixture.",
                                      on_progress=_noop,on_protocol_event=_noop)
        assert result["status"] == "paused", result
        original_offer = result["pause_event"]["offer"]["offer_id"]
        await native.detach()  # A backend restart releases transport, never its worker.
        session = await hs.reattach_session(p,s,owner_user_id=owner)
        assert session and session.paused
        assert session.supports_mount_identity
        assert session.offer_id == original_offer and proc.poll() is None
        manager = hs.HarnessSessionManager()
        manager._sessions[manager._key(p,s)] = session
        async def no_replacement(**kwargs):
            raise AssertionError("Answering an adopted offer must not start another worker")
        monkeypatch.setattr(manager,"_get_or_create",no_replacement)
        yield SimpleNamespace(manager=manager,session=session,project=p,conversation=s,owner=owner,
            binding=binding,offer=original_offer,process=proc,workspace=workspace,run_root=run_root,
            pause=result["pause_event"], short_root=short_root)
    finally:
        if session is not None:
            await session.terminate()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        _harness_root.cache_clear()


async def _answer(case, **overrides):
    values = dict(user=SimpleNamespace(id=case.owner), project_id=case.project,
        conversation_id=case.conversation, run_id=case.binding.run_id, session_id=case.conversation,
        answer="", choice={"offer_id":case.offer,"choice_id":"approve"},
        on_progress=_noop,on_protocol_event=_noop)
    values.update(overrides)
    return await case.manager.answer(**values)


@pytest.mark.asyncio
async def test_same_source_cold_adoption_approves_original_worker_exactly_once(adopted_pause):
    case = adopted_pause
    result = await _answer(case)
    assert result["status"] == "completed" and case.session.alive
    records = [json.loads(path.read_text()) for path in (case.run_root/"approvals").glob("*.json")]
    assert len(records) == 1 and records[0]["phase"] == "completed", records
    assert records[0]["result"]["status"] == "success", records[0]["result"]
    effect_path = Path(records[0]["result"]["effect_path"])
    effects = [json.loads(line) for line in effect_path.read_text().splitlines()]
    assert effects == [{"value":"frozen","pid":case.process.pid}]
    assert records[0]["operation"]["tool_call_id"] == "original-effect"
    assert records[0]["result"]["pid"] == case.process.pid
    with pytest.raises(hs.HarnessSessionStaleError):
        await _answer(case)
    assert len(effect_path.read_text().splitlines()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch",["offer","owner","run"])
async def test_adoption_preserves_original_offer_and_owner_identity(adopted_pause,mismatch):
    case = adopted_pause
    kwargs = ({"choice":{"offer_id":"superseded-offer","choice_id":"approve"}} if mismatch=="offer"
              else {"user":SimpleNamespace(id="another-owner")} if mismatch=="owner"
              else {"run_id":"another-run"})
    with pytest.raises(hs.HarnessSessionError):
        await _answer(case,**kwargs)
    assert case.session.paused and case.session.offer_id == case.offer
    assert case.session.alive and not list(case.short_root.rglob("approved-effects.jsonl"))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending",["closed","cancelled"])
async def test_a_closed_or_cancelled_original_owner_is_not_resumed(adopted_pause,ending):
    case = adopted_pause
    if ending=="closed":
        await case.session.terminate()
    else:
        receipt = await case.manager.interrupt_run(user_id=case.owner, project_id=case.project,
            session_id=case.conversation,run_id=case.binding.run_id,reason="Stop original operation")
        assert receipt["result"]["status"] == "cancelled"
        assert case.session.alive and case.process.poll() is None
    with pytest.raises(hs.HarnessSessionStaleError):
        await _answer(case)
    assert not list(case.short_root.rglob("approved-effects.jsonl"))


@pytest.mark.parametrize("state",["working","unknown"])
def test_occupied_adopted_activity_keeps_the_original_owner(monkeypatch,state):
    from app.services.harness_contract import worker_activity
    activity = worker_activity().Activity(state=state)
    session = SimpleNamespace(conversation_in_flight=False)
    monkeypatch.setattr(hs,"read_worker_activity",lambda *args:activity)
    assert hs.HarnessSessionManager._occupied(session,"p","s")
    assert hs.worker_context_decision(same_context=False,conversation_in_flight=True)=="defer"
    assert hs.worker_context_decision(same_context=False,conversation_in_flight=False)=="respawn"
