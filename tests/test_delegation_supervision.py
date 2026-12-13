"""Use a real child loop and a parent that can choose a direction but cannot write."""
import asyncio
import json

import pytest

from core import job_wait, supervision
from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse
from core.session_inbox import interjection_turn
from core.state import State


def reply(*calls, text=""):
    return LLMResponse(content=text, tool_calls=[
        {"id": f"call-{i}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(data)}}
        for i, (name, data) in enumerate(calls)
    ], finish_reason="tool_calls" if calls else "stop", usage={})


def guide(action):
    return reply(("guide_delegation", {"action": action, "reason": "Compare the control"}))


class Script:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.seen = []

    async def chat(self, messages, tools, **_):
        self.seen.append((list(messages), [s["function"]["name"] for s in tools or ()]))
        answer = next(self.responses)
        return await answer() if callable(answer) else answer


@pytest.fixture
def pair(tmp_path):
    bootstrap()
    parent = State.new("_orchestrator", tmp_path / "runs", project_id="project", session_id="s")
    child = State.new("analysis", tmp_path / "runs", project_id="project", session_id="s",
                      parent_dispatch_id="dispatch")
    child.parent_run_id = parent.run_id
    child.hook_state["node_inputs"] = {"task": "Estimate predictive gain"}
    return parent, child


def scope(parent, boss):
    return supervision.scope(parent, [LLMMessage(role="user", content="forecast")], boss)


def ask():
    return ("consult_parent", {"change": "invalid premise", "evidence": "a.csv",
                                "question": "expand?"})


async def run(child, llm):
    return await run_loop(NodeHarness(node_type="analysis", system_prompt="test",
                          tools=["run_bash"], max_turns=6), child,
                          [LLMMessage(role="user", content="work")], llm)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["return", "adjust", "continue"])
async def test_real_loop_respects_direction_before_another_effect(pair, action, monkeypatch):
    parent, child = pair
    boss = Script(guide(action))
    from core import tool_registry
    original = tool_registry.execute
    effects = []

    async def execute(name, state, **args):
        if name == "run_bash":
            effects.append(args)
            return {"status": "success"}
        return await original(name, state, **args)

    monkeypatch.setattr(tool_registry, "execute", execute)
    worker = Script(reply(ask(), ("run_bash", {"cmd": "echo expand"})), reply(text="done"))
    with scope(parent, boss):
        result = await run(child, worker)
    assert "consult_parent" in worker.seen[0][1]
    assert len(boss.seen) == 1 and boss.seen[0][1] == ["guide_delegation"]
    assert "forecast" in boss.seen[0][0][-1].content
    assert bool(effects) == (action == "continue")
    if action == "return":
        assert result.status == "incomplete" and result.terminal_cause == "delegation_recalled"
        assert len(worker.seen) == 1
    else:
        assert result.status == "completed"
    if action == "adjust":
        assert any("Compare the control" in (m.content or "") for m in worker.seen[1][0])
    if action != "continue":
        assert child.transcript_path.read_text().count('"event": "delegation_decision_applied"') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["return", "adjust", "continue"])
async def test_active_job_notifies_before_exit_and_cannot_duplicate_a_decision(pair, monkeypatch, action):
    from core import isolation
    parent, child = pair
    native = isolation.native_backend_name()
    if not native or isolation.Invariant.WRITE_BOUNDARY not in isolation.select_backend(native).capabilities():
        pytest.skip("native sandbox unavailable")
    monkeypatch.setattr(job_wait, "_POLL_BACKOFF", (0.025,))
    work = child.root / "outputs" / "analysis"
    work.mkdir(parents=True, exist_ok=True)

    async def during():
        assert not (work / "done").exists()
        (work / "release").touch()
        return guide(action)

    packet = json.dumps({"research_progress": dict(
        seq=1, unit="pilot", outcome="inconclusive", evidence="controls", issue="wrong reference")})
    cmd = f"echo '{packet}'; while [ ! -f release ];do sleep .1; done; echo ok > done"
    boss = Script(during)
    worker = Script(reply(("run_bash", {"cmd": cmd, "managed": True, "timeout": 12,
                                        "cwd": str(work)})), reply(text="done"))
    with scope(parent, boss):
        result = await run(child, worker)
    assert (work / "done").exists()
    assert len(boss.seen) == 1
    if action == "return":
        assert result.status == "incomplete"
    else:
        assert result.status == "completed"
        assert sum("Compare the control" in (m.content or "") for m in worker.seen[1][0]) == 1
    assert child.transcript_path.read_text().count('"event": "delegation_decision_applied"') == 1
    assert "wrong reference" in boss.seen[0][0][-1].content


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["project_id", "session_id", "parent_run_id", "parent_dispatch_id"])
async def test_cross_scope_or_missing_identity_no_access(pair, key):
    parent, child = pair
    setattr(child, key, None)
    boss = Script()
    with scope(parent, boss), supervision.scope(child, [], None):
        assert await supervision.notify(child, source="child", fact={"new": "x"}) is None
    assert not boss.seen


@pytest.mark.asyncio
async def test_assignment_and_user_boundary_are_not_cut_off_with_work_log(pair):
    parent, child = pair
    task = "check manuscript " * 280 + "retain dissenting results"
    goal = "background " * 310 + "no additional experiments"
    child.hook_state["node_inputs"]["task"] = task
    boss = Script(guide("continue"))
    messages = [LLMMessage(role="user", origin="caller", content=goal),
                LLMMessage(role="tool", name="read_file", content="value " * 900)]
    with supervision.scope(parent, messages, boss), supervision.scope(child, [], None):
        await supervision.notify(child, source="child", fact={"change": "outlier"})
    packet = json.loads(boss.seen[0][0][-1].content)
    assert packet["assignment"]["task"] == task
    assert packet["goal"] == [goal]
    assert packet["prior_observations"][0]["excerpt"] is True


@pytest.mark.asyncio
async def test_recovery_and_human_priority(pair):
    parent, child = pair
    boss = Script(guide("adjust"))
    fact = {"change": "lost baseline"}
    for _ in range(2):
        with scope(parent, boss), supervision.scope(child, [], None):
            await supervision.notify(child, source="child", fact=fact)
            assert supervision.pending(child)
    assert len(boss.seen) == 1
    with scope(parent, boss), supervision.scope(child, [], None):
        async with interjection_turn(parent):
            pass
        assert not supervision.pending(child)


@pytest.mark.asyncio
async def test_late_answer_after_user_replaces_assignment(pair):
    parent, child = pair
    started, end = asyncio.Event(), asyncio.Event()

    async def late():
        started.set()
        await end.wait()
        return guide("return")

    boss = Script(late)
    with scope(parent, boss), supervision.scope(child, [], None):
        task = asyncio.create_task(supervision.notify(child, source="job", fact={"issue": "x"}))
        await asyncio.wait_for(started.wait(), 3)
        async with interjection_turn(parent):
            end.set()
        assert await task is None
        assert not supervision.pending(child)


@pytest.mark.asyncio
async def test_no_review_for_activity_or_unsafe_model_output(pair):
    parent, child = pair
    boss = Script(reply(("run_node", {"task": "switch"})))
    with scope(parent, boss), supervision.scope(child, [], None):
        await supervision.observe_issue(child, {"work_progress": {"latest": {"unit": "healthy"}}})
        assert not boss.seen
        for _ in range(2):
            assert not await supervision.notify(child, source="job", fact={"change": "new"})
        assert len(boss.seen) == 1 and not supervision.pending(child)


@pytest.mark.asyncio
async def test_suspended_parent_can_recall_a_real_dispatch(pair, monkeypatch):
    from core import executor, llm, loader

    parent, _ = pair
    child_harness = NodeHarness(node_type="_curator", system_prompt="work", tools=[], max_turns=4)
    monkeypatch.setattr(loader, "load_harness", lambda *_a, **_k: child_harness)
    monkeypatch.setattr(executor, "load_harness", lambda *_a, **_k: child_harness)
    worker = Script(reply(ask()), reply(text="unwanted next action"))
    monkeypatch.setattr(llm, "LLMClient", lambda: worker)
    boss = Script(reply(("run_node", {"node_type": "_curator", "task": "curate"})),
                  guide("return"), reply(text="corrected"))
    parent_harness = NodeHarness(node_type="_orchestrator", system_prompt="parent",
                                 tools=["run_node"], callable_nodes=["*"], max_turns=5)
    await run_loop(parent_harness, parent, [LLMMessage(role="user", content="review")], boss)
    assert len(boss.seen) == 3, [str(x[0][-1].content)[:500] for x in boss.seen]
    assert boss.seen[1][1] == ["guide_delegation"]
    assert len(worker.seen) == 1
    original = [m for m in boss.seen[-1][0] if m.role == "tool" and m.name == "run_node"]
    assert len(original) == 1
    assert "Compare the control" in original[0].content
    assert json.loads(original[0].content)["status"] != "success"


@pytest.mark.asyncio
async def test_nested_project_tradeoff_goes_to_root_and_siblings_serialize(pair):
    parent, child = pair
    root = Script(guide("continue"))
    grandchild = State.new("derivation", parent.root.parent, project_id=parent.project_id,
                           session_id=parent.session_id, parent_dispatch_id="second")
    grandchild.parent_run_id = child.run_id
    middle = Script()
    with scope(parent, root), supervision.scope(child, [], middle), supervision.scope(grandchild, [], None):
        for seq in (1, 2):
            await supervision.notify(grandchild, source="job", fact={"seq": seq, "issue": "scope"},
                                     project=True)
        assert len(root.seen) == 1 and not middle.seen


@pytest.mark.asyncio
async def test_changed_dispatch_invalidates_previous_recall_even_for_same_child(pair):
    parent, child = pair
    with scope(parent, Script(guide("return"))), supervision.scope(child, [], None):
        await supervision.notify(child, source="child", fact={"change": "new"})
        supervision.acknowledge(child, supervision.pending(child))
        assert supervision.pending(child)["action"] == "return"
        child.parent_dispatch_id = "new"
        assert not supervision.pending(child)


@pytest.mark.asyncio
async def test_no_automatic_replay_after_parent_recalls_an_unchanged_timeout(pair, monkeypatch):
    from core import tool_registry

    parent, child = pair
    attempts = []

    async def interrupted(name, state, **kwargs):
        attempts.append(name)
        return {"status": "timeout", "timeout_s": 600, "safe_to_retry": False}

    monkeypatch.setattr(tool_registry, "execute", interrupted)
    boss = Script(guide("return"))
    operation = ("run_bash", {"cmd": "simulate"})
    worker = Script(reply(operation), reply(operation), reply(text="done"))
    with scope(parent, boss):
        result = await run(child, worker)
    assert attempts == ["run_bash"]
    assert result.terminal_cause == "delegation_recalled"
    assert "unchanged_retry" in boss.seen[0][0][-1].content


@pytest.mark.asyncio
async def test_changed_input_and_more_sampling_are_local_decisions(pair):
    from core import tool_call_cache
    parent, child = pair
    boss = Script()
    with scope(parent, boss), supervision.scope(child, [], None):
        args = {"cmd": "sample"}
        supervision.remember_failure(child, "run_bash", args, {"status": "success"})
        await supervision.before_action(child, "run_bash", args)
        supervision.remember_failure(child, "run_bash", args, {"status": "timeout"})
        await supervision.before_action(child, "run_bash", {"cmd": "smaller control"})
        tool_call_cache.note_mutation(child)
        await supervision.before_action(child, "run_bash", args)
        assert not boss.seen


@pytest.mark.asyncio
async def test_new_selectors_of_already_delivered_material_can_request_a_change(pair, monkeypatch):
    from core import tool_registry
    from core.harness import SummarizerConfig
    parent, child = pair
    path = str(child.root / "observations")

    async def read(**kwargs):
        return {"status": "success", "content": "observed value",
                "_source_observations": [{"path": path, "sha256": "a" * 64,
                                          "offset": 0, "read_chars": 14}]}

    monkeypatch.setattr(tool_registry, "execute", lambda *a, **kw: read())
    worker = Script(*(reply(("read_file", {"path": f"alias{i}"})) for i in range(5)), reply(text="done"))
    boss = Script(guide("return"))
    harness = NodeHarness(node_type="analysis", tools=["read_file"], max_turns=15,
                          summarizer=SummarizerConfig(strategy="archive"))
    with scope(parent, boss):
        result = await run_loop(harness, child, [LLMMessage(role="user", content="work")], worker)
    assert result.terminal_cause == "delegation_recalled"
    assert len(boss.seen) == 1
    assert "covered_material" in boss.seen[0][0][-1].content
    assert any(m.context_slot == "read_progress" for m in worker.seen[-1][0])


def test_failed_job_and_successful_transport_are_separate_facts():
    physical = {"status": "success", "job_id": "branch", "state": "failed", "exit_code": 139}
    result = job_wait.explain_interruption(physical)
    assert physical.items() <= result.items()
    assert result["safe_to_retry"] is False
    assert "job failed" in result["recovery"]
    assert result["execution_outcome"] == "failed"
    observed = dict(status="timeout", job_id="branch", wait_outcome="connection_unconfirmed")
    assert job_wait.interruption(observed) == "observation_ended"
    assert job_wait.interruption(dict(observed, do_not_resubmit=True)) == "unconfirmed"
    running = dict(physical, state="running", exit_code=None, wait_outcome="wait_elapsed_running")
    assert job_wait.explain_interruption(running) is running


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [guide("continue"), reply(text="unavailable")])
async def test_scope_continuation_is_not_a_license_to_replay_a_failed_job(pair, monkeypatch, answer):
    from core import tool_registry

    parent, child = pair
    attempts = []

    async def physical(name, state, **args):
        attempts.append(args["cmd"])
        return dict(status="success", state="failed", job_id="existing", exit_code=139)

    monkeypatch.setattr(tool_registry, "execute", physical)
    op = ("run_bash", {"cmd": "simulate"})
    worker = Script(reply(op), reply(op, ("run_bash", {"cmd": "publish"})),
                    reply(("run_bash", {"cmd": "diagnose"})), reply(text="done"))
    boss = Script(answer)
    with scope(parent, boss):
        await run(child, worker)
    assert attempts == ["simulate", "diagnose"]
    assert len(boss.seen) == 1
    results = [json.loads(m.content) for m in worker.seen[2][0] if m.role == "tool"]
    assert all(x.get("executed") is False for x in results[-2:])
    if answer.tool_calls:
        assert results[-2]["scope_decision"]["action"] == "continue"


@pytest.mark.asyncio
async def test_progress_advice_reaches_the_worker_without_blocking_the_batch(pair, monkeypatch):
    from core import tool_registry
    parent, child = pair
    effects = []

    async def act(*args, **kwargs):
        effects.append("work")
        if len(effects) == 1:
            await supervision.observe_issue(child, {"work_progress": {"source": "pilot",
                "issue": {"unit": "first", "outcome": "two records", "issue": "one input"}}})
        return {"status": "success"}

    monkeypatch.setattr(tool_registry, "execute", act)
    boss = Script(guide("continue"))
    worker = Script(reply(("run_bash", {"cmd": "pilot"}), ("run_bash", {"cmd": "independent"})),
                    reply(text="done"))
    with scope(parent, boss):
        result = await run(child, worker)
    assert result.status == "completed"
    assert effects == ["work", "work"]
    assert sum("Compare the control" in (m.content or "") for m in worker.seen[1][0]) == 1
