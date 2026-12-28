
from coordinator_turn_fixture import settle
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from core import cancellation
from core.llm import LLMClient, LLMMessage
from core.research_deadline import ResearchTimeExpired
from core.state import State


def contract(seconds):
    now = datetime.now(timezone.utc)
    return {"accepted_at": (now - timedelta(minutes=1)).isoformat(),
            "closeout_at": (now + timedelta(seconds=seconds)).isoformat(),
            "deadline_at": (now + timedelta(seconds=seconds + 30)).isoformat()}


@pytest.fixture
def wake_after_deadline(monkeypatch):
    from core import research_deadline

    offset = timedelta()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + offset

    def wake():
        nonlocal offset
        offset = timedelta(hours=2)

    monkeypatch.setattr(research_deadline, "datetime", Clock)
    monkeypatch.setattr(research_deadline, "_UTC_RECHECK_S", 0.02)
    return wake


@pytest.mark.asyncio
async def test_wall_jump_closes_root_while_provider_is_silent(tmp_path, monkeypatch, wake_after_deadline):
    from core.loader import load_harness
    from core.session_driver import SessionFrontend, run_turn

    state = State.new("_orchestrator", tmp_path)
    state.research_deadline = contract(2700)
    client = LLMClient(api_key="fixture", model="fixture", base_url="http://fixture")
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def silent(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(client, "for_request", lambda: asyncio.sleep(0, result=client))
    monkeypatch.setattr(client, "_chat_bound", silent)
    run = asyncio.create_task(run_turn(state, load_harness("_orchestrator"), [], client, "study",
                                       frontend=SessionFrontend()))
    await asyncio.wait_for(entered.wait(), 5)
    wake_after_deadline()
    outcome = await asyncio.wait_for(run, 1)
    assert outcome.status == "incomplete" and "无法核实交付记录" in outcome.reply
    assert closed.is_set() and not cancellation.signal_for(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("budgeted", [True, False])
async def test_wall_jump_in_selected_external_wait(tmp_path, monkeypatch, wake_after_deadline, budgeted):
    from core import job_wait
    from nodes.experiment.tools import resource_manager as rm

    state = State.new("experiment", tmp_path)
    state.research_deadline = contract(2700) if budgeted else None
    entered = asyncio.Event()
    release = asyncio.Event()
    running = {"status": "success", "scheduler": "local", "job_id": "original",
               "scheduler_phase": "running", "workflow_status": "awaiting_external_job"}
    observations = []

    async def read_health(*args, **kwargs):
        observations.append(args[2])
        if len(observations) == 1:
            return running
        entered.set()
        await release.wait()
        return {**running, "scheduler_phase": "terminal", "workflow_status": "awaiting_analysis"}

    monkeypatch.setattr(rm, "_probe_external_job_health_cancellable", read_health)
    monkeypatch.setattr(rm, "_external_job_record", lambda *a, **k: {"submission_nonce": "bound"})
    wait = asyncio.create_task(rm._wait_for_external_job(state, "local", "original", poll_interval_s=0))
    await asyncio.wait_for(entered.wait(), 1)
    wake_after_deadline()
    if not budgeted:
        release.set()
    result = await asyncio.wait_for(wait, 1)
    if budgeted:
        assert result["status"] == "incomplete" and result["wait_outcome"] == "research_deadline"
        assert result["health"] == {**running, "last_observation_only": True,
                                    "observation_cutoff": "research_deadline"}
    else:
        assert result["wait_outcome"] == "scheduler_terminal"
    assert observations == ["original", "original"]
    assert job_wait.load(state)["identity"]["submission_nonce"] == "bound"
    assert not cancellation.signal_for(state)


@pytest.mark.asyncio
async def test_hard_wall_jump_releases_only_background_observer(tmp_path, wake_after_deadline):
    from core.session_driver import SessionFrontend, wait_for_background

    state = State.new("_orchestrator", tmp_path)
    state.research_deadline = contract(2700)
    waiting = asyncio.Event()
    released = asyncio.Event()
    physical = state.execution.create_task(released.wait())

    class Frontend(SessionFrontend):
        def emit(self, event, **fields):
            waiting.set()

    try:
        observer = asyncio.create_task(wait_for_background(Frontend(), state))
        await asyncio.wait_for(waiting.wait(), 1)
        wake_after_deadline()
        with pytest.raises(ResearchTimeExpired):
            await asyncio.wait_for(observer, 1)
        assert not physical.done() and not cancellation.signal_for(state)
    finally:
        released.set()
        await physical


@pytest.mark.asyncio
async def test_resuming_expired_selected_wait_keeps_its_original_handle(tmp_path, wake_after_deadline,
                                                                       monkeypatch):
    from core import job_wait
    from core.agent_loop import run_loop
    from core.harness import NodeHarness

    state = State.new("experiment", tmp_path)
    state.research_deadline = contract(2700)
    selected = {"scheduler": "local", "job_id": "existing", "submission_nonce": "bound"}
    job_wait.register(state, "wait_for_external_job", selected, selected)
    async def no_dispatch(*args, **kwargs):
        pytest.fail("expired recovery dispatched a tool")
    monkeypatch.setattr("core.tool_registry.execute", no_dispatch)
    wake_after_deadline()
    with pytest.raises(ResearchTimeExpired):
        await run_loop(NodeHarness(node_type="experiment"), state, [], None)
    assert job_wait.load(state)["identity"] == selected
    assert not cancellation.signal_for(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before", "stream", "retry"])
async def test_model_work_obeys_one_real_utc_cutoff(tmp_path, monkeypatch, phase):
    import httpx
    state = State.new("writing", tmp_path)
    state.research_deadline = contract(-1 if phase == "before" else 0.15)
    client = LLMClient(api_key="fixture", model="fixture", base_url="http://fixture", max_retries=5)
    seen = []

    async def stream(self, payload, *, timeout):
        seen.append("opened")
        try:
            if phase == "retry":
                raise httpx.ConnectError("fixture outage")
            while True:
                await asyncio.sleep(0.005)
        finally:
            seen.append("closed")

    monkeypatch.setattr(LLMClient, "_consume_stream", stream)
    monkeypatch.setattr(LLMClient, "for_request", lambda self: asyncio.sleep(0, result=self))
    monkeypatch.setattr("core.llm.stream_enabled", lambda: True)
    with cancellation.bind_run(state), pytest.raises(ResearchTimeExpired):
        await asyncio.wait_for(client.chat([LLMMessage(role="user", content=phase)],
                                          tools=[{"type":"function","function":{"name":"fixture"}}]), 2)
    assert seen == ([] if phase == "before" else ["opened", "closed"])
    assert not cancellation.signal_for(state)


def test_root_reports_bound_job_facts_without_claiming_task_completion(tmp_path, monkeypatch):
    import json
    from core.ledger import write_record
    from core.research_deadline import observed_closeout
    from nodes.experiment.tools import ledger, resource_manager

    root = State.new("_orchestrator", tmp_path / "runs", session_id="session")
    root.research_deadline = {**contract(-1), "origin_run_id": "task", "language": "en"}
    root.project_worktree = tmp_path / "project"
    child = State.new("experiment", root.root.parent, session_id=root.session_id)
    child.append_transcript("run_start", research_deadline=root.research_deadline)
    root.append_transcript("platform_request_start", research_deadline=root.research_deadline)
    root.append_transcript("subagent_call_start", child_node_type="experiment", dispatch_id="live-child")
    journal = ledger.open_ledger(child, write=True, bootstrap=True)

    for name in ("first", "second"):
        journal.append("intent", nonce=name, scheduler="local")
        journal.append("job_bound", nonce=name, external_id=name, container_runtime_id=f"id-{name}")
        receipt = {"job_id": name, "submission_nonce": name, "scheduler": "local",
                   "launch_adapter": "native-local-job"}
        write_record(root.project_worktree, artifact_type="job_submission", name=name,
                     directory="experiments", content=json.dumps(receipt),
                     produced_by_node_type="experiment", produced_by_run_id=child.run_id)
    journal.append("job_terminal", nonce="first", derived_state="COMPLETED", exit_code=0)
    def inspect(job_id, runtime_id):
        assert (job_id, runtime_id) == ("second", "id-second")
        return {"ok": True, "sandbox_state": {"exists": True, "running": True}}

    monkeypatch.setattr(resource_manager, "_local_container_status", inspect)
    reply = observed_closeout(root)
    assert "Work stopped at the task cutoff" in reply and "local/first · COMPLETED · exit_code=0" in reply
    assert "Last recorded step: experiment (dispatched)." in reply
    assert "local/second · running" in reply
    root.research_deadline = {**root.research_deadline, "origin_run_id": "different-task"}
    other = observed_closeout(root)
    assert "local/" not in other and "Last recorded step" not in other


@pytest.mark.asyncio
async def test_expired_task_returns_observed_output_without_stopping_other_work(tmp_path, monkeypatch):
    import chat
    from core.loader import load_harness
    from core.session_driver import SessionFrontend, run_turn, next_action
    state = State.new("_orchestrator", tmp_path)
    state.research_deadline = contract(-2)
    async def no_research(*args, **kwargs):
        pytest.fail("expired task started an author or model")
    monkeypatch.setattr(chat, "_run_one_turn_raw", no_research)
    outcome = await run_turn(state, load_harness("_orchestrator"), [], None, "old task",
                             frontend=SessionFrontend())
    assert outcome.status == "incomplete" and "无法核实交付记录" in outcome.reply
    assert not cancellation.signal_for(state)
    assert (await next_action(state, outcome.reply, reason="autonomous")).reason == "research_deadline"


@pytest.mark.asyncio
async def test_actual_child_returns_current_source_with_unreviewed_scope(tmp_path, monkeypatch, wake_after_deadline):
    import json
    from core.research_deadline import observed_closeout
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs
    from nodes.writing.tools.w_common import manuscript_dir
    from shared.tools.run_node import _run_node_tool

    parent, inputs, _ = parent_and_inputs(tmp_path)
    original = contract(2700)
    parent.research_deadline = original
    client = LLMClient(api_key="fixture", model="fixture", base_url="http://fixture")
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **k: client)
    monkeypatch.setattr(client, "for_request", lambda: asyncio.sleep(0, result=client))
    invoked = []

    async def active_provider(*args, **kwargs):
        child = cancellation.current_state()
        assert child.node_type == "writing" and child.research_deadline == original
        assert child.hook_state["_research_deadline"] == original
        invoked.append(child.run_id)
        _rendered(child)
        section = next((manuscript_dir(child) / "sections").glob("*.tex"))
        with section.open("a") as target:
            target.write("\nUpdated source after the last PDF snapshot.\n")
        wake_after_deadline()
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "_chat_bound", active_provider)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert invoked == [result["child_run_id"]], result
    run_dir = parent.root.parent / result["child_run_id"]
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "incomplete" and summary["loop_terminal"]["cause"] == "research_deadline"
    delivery = json.loads((run_dir / "writing_execution.json").read_text())["delivery"]
    assert delivery["delivery_format"] == "source_only" and not delivery["pdf_path"]
    reply = observed_closeout(parent)
    assert "未查到同版独审意见" in reply and ".pdf)" not in reply and "manuscript-source.zip)" in reply, reply
    assert not cancellation.signal_for(parent)

    # A different task in the same already-populated project has no claim on this file.
    parent.research_deadline = {**original, "origin_run_id": "unrelated-plan", "language": "en"}
    reply = observed_closeout(parent)
    assert "No registered output was found for this task" in reply
    assert "manuscript" not in reply and "](" not in reply


@pytest.mark.asyncio
async def test_delayed_answer_closes_real_pause_without_applying_it(tmp_path, monkeypatch):
    import io
    import json
    from core import research_deadline
    from core.llm import LLMResponse
    from core.pause import clear_all
    from platform_runtime import serve_jsonl
    from test_platform_runtime import _FakeLLM, _write_instruction_files

    original = {**contract(30), "origin_run_id": "real-budgeted-task", "language": "en"}
    ended = False
    clock = research_deadline.remaining

    def remaining(state, *, until="closeout_at"):
        if ended and getattr(state, "research_deadline", None) == original:
            return -1
        return clock(state, until=until)

    monkeypatch.setattr(research_deadline, "remaining", remaining)
    home = tmp_path / "home"
    _write_instruction_files(home, "project-rpc")
    llm = _FakeLLM([
        LLMResponse(content=None, tool_calls=[{"id":"permission", "type":"function", "function":{
            "name":"request_human_input", "arguments":json.dumps({"question":"Choose scope.",
            "options":["A", "B"], "recommended_option_index":0})}}], finish_reason="tool_calls", usage={}),
        LLMResponse(content="Fresh task finished", tool_calls=[], finish_reason="stop", usage={}),
    ])
    binding = {"run_id":"real-budgeted-task", "research_deadline":original}
    requests = [
        {"op":"init", "request_id":"init", "tenant_id":"tenant", "project_id":"project-rpc",
         "session_id":"session-rpc", "home_dir":str(home)},
        {"op":"turn", "request_id":"start", "message":"Ask which scope to study.", "app_binding":binding},
        {"op":"answer", "request_id":"late", "pause_id":"permission", "answer":"A", "app_binding":binding},
        {"op":"turn", "request_id":"fresh", "message":"Fresh task", "app_binding":{"run_id":"fresh"}},
        {"op":"terminate", "request_id":"end"},
    ]
    results = {}
    def emit(event_type, **payload):
        nonlocal ended
        if event_type == "result":
            results[payload["request_id"]] = payload["data"]
            if payload["request_id"] == "start":
                ended = True

    clear_all()
    try:
        await serve_jsonl(io.StringIO("".join(json.dumps(r) + "\n" for r in requests)), emit, llm=llm)
        assert results["start"]["status"] == "paused"
        assert results["late"]["status"] == "incomplete" and results["late"]["pause_event"] is None
        assert "output record could not be verified" in results["late"]["final_text"]
        assert results["fresh"]["status"] == "completed" and len(llm.seen) == 2
    finally:
        clear_all()


@pytest.mark.asyncio
async def test_expiry_releases_wait_without_cancelling_a_physical_owner(tmp_path):
    from core.session_driver import SessionFrontend, wait_for_background

    state = State.new("_orchestrator", tmp_path)
    state.research_deadline = contract(-60)
    released = asyncio.Event()
    task = state.execution.create_task(released.wait())
    try:
        with pytest.raises(ResearchTimeExpired):
            await wait_for_background(SessionFrontend(), state)
        assert not task.done() and not cancellation.signal_for(state)
    finally:
        released.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler", ["local", "ssh"])
async def test_expired_task_cannot_submit_a_new_job(tmp_path, scheduler):
    from nodes.experiment.tools.resource_manager import _submit_job

    state = State.new("experiment", tmp_path)
    state.research_deadline = contract(-2)
    result = await _submit_job(state, "unused", scheduler=scheduler, dry_run=False)
    assert result == {"status":"incomplete", "job_submitted":False, "reason":"research_deadline"}
    assert not cancellation.signal_for(state)

@pytest.mark.asyncio
async def test_job_poll_returns_last_real_observation_at_closeout(tmp_path):
    from core import job_wait

    state = State.new("experiment", tmp_path)
    state.research_deadline = contract(0.08)
    initial = {"status": "success", "scheduler_phase": "running", "submission_nonce": "original"}
    async def no_repoll():
        pytest.fail("Wait restarted after consuming its research time")

    result = await asyncio.wait_for(job_wait.poll(state, no_repoll, lambda row: False,
        interval=180, initial=initial), 2)
    assert result == {**initial, "observation_cutoff": "research_deadline", "last_observation_only": True}
    assert not cancellation.signal_for(state)


@pytest.mark.asyncio
async def test_task_cutoff_releases_the_analysis_shell_and_its_sleeping_process(tmp_path, wake_after_deadline):
    import os
    from shared.tools.builtin import _run_bash

    state = State.new("analysis", tmp_path / "runs")
    state.research_deadline = contract(2700)
    work = state.root / "outputs" / "analysis"
    work.mkdir(parents=True, exist_ok=True)
    marker = work / "child-pid"
    task = asyncio.create_task(_run_bash(state, "echo $$ > child-pid.tmp && mv child-pid.tmp child-pid && exec sleep 1800",
                                         cwd=str(work), timeout=1800))
    async with asyncio.timeout(10):
        while not marker.is_file():
            if task.done():
                pytest.fail(f"Shell exited before recording its PID: {task.result()}")
            await asyncio.sleep(0.02)
    pid = int(marker.read_text())
    wake_after_deadline()
    with pytest.raises(ResearchTimeExpired):
        await asyncio.wait_for(task, 10)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not cancellation.signal_for(state)


def test_cutoff_shows_only_attributed_existing_working_files_from_this_task(tmp_path):
    from core.research_deadline import observed_closeout

    state = State.new("_orchestrator", tmp_path / "runs", session_id="ice")
    state.research_deadline = {**contract(-1), "language": "en"}
    state.project_worktree = tmp_path / "project"
    folder = state.project_worktree / "plan" / "results"
    folder.mkdir(parents=True)
    for name in ("previous.csv", "comparison.csv", "unrelated.csv", ".env"):
        (folder / name).touch()
    state.append_transcript("platform_request_start", research_deadline={"origin_run_id": "previous"})
    state.append_transcript("child_workspace_changed", paths=["plan/results/previous.csv"])
    state.append_transcript("platform_request_start", research_deadline=state.research_deadline)
    state.append_transcript("child_workspace_changed", paths=["plan/results/comparison.csv", "plan/results/missing.csv",
                                                              "plan/results/.env", "../outside.pdf"])
    reply = observed_closeout(state)
    assert "[comparison.csv](plan/results/comparison.csv)" in reply
    assert "No registered output" in reply
    assert all(name not in reply for name in ("previous.csv", "unrelated.csv", "missing.csv", ".env", "outside.pdf"))


def test_normal_closeout_auto_links_only_outputs_of_the_bound_task(tmp_path):
    from core.closing_manifest import append_to_reply
    from core.ledger import write_record

    state = State.new("_orchestrator", tmp_path / "runs", session_id="ice")
    state.project_worktree = tmp_path / "project"
    state.research_deadline = contract(600)
    folder = state.project_worktree / "paper"
    folder.mkdir(parents=True)
    for name, binding in (("old", contract(-600)), ("current", state.research_deadline)):
        child = State.new("writing", state.root.parent, session_id=state.session_id)
        child.append_transcript("run_start", research_deadline=binding)
        path = folder / (name + ".pdf")
        path.write_bytes(name.encode())
        write_record(state.project_worktree, artifact_type="manuscript", name=name, directory="paper",
                     content=name, metadata={"pdf_path": str(path)}, produced_by_node_type="writing",
                     produced_by_run_id=child.run_id, frozen=True)
    settle(state)
    reply = append_to_reply(state, "The manuscript is available.")
    assert "current.pdf" in reply and "old.pdf" not in reply


def test_deadline_includes_the_current_public_finding_before_the_file_status(tmp_path):
    from core.coordinator_update import _owner
    from core.research_deadline import observed_closeout

    state = State.new("_orchestrator", tmp_path)
    state.research_deadline = contract(-1)
    finding = "答对的次数没有增加。"
    state.hook_state["_coordinator_updates"] = dict(
        owner=_owner(state), finding={"text": finding, "version": None, "pins": {}})
    reply = observed_closeout(state)
    assert reply.startswith(finding) and reply.count(finding) == 1
    assert "无法核实交付记录" in reply
    state.hook_state["_supervision_user_version"] = 2
    assert finding not in observed_closeout(state)
