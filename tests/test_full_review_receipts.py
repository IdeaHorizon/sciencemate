import json
from types import SimpleNamespace

import pytest

from core import review_receipts as review
from core.dreaming_scheduler import last_dreaming_at


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_RUNS_ROOT", str(tmp_path))
    state = SimpleNamespace(
        node_type="_curator",
        tenant_id="org",
        project_id="p",
        project_worktree=tmp_path,
        hook_state={"node_inputs": {"mode": "dreaming"}},
        list_kb=lambda key, **kw: [{"id": "a", "revision": 2}] if key == "claims" else [],
    )
    review.prepare(state)
    calls = [
        dict(
            name="get_kb_record",
            args={"entity": "claims", "kb_id": "a"},
            result={"status": "success", "record": {"id": "a", "revision": 2}},
        ),
        dict(
            name="curator_scan",
            args={"scan_type": "mode3", "target_entity": "claims", "target_id": "a"},
            result={"status": "success"},
        ),
    ]
    return state, calls


@pytest.mark.parametrize(
    "variant",
    [
        "ok",
        "partial",
        "error",
        "empty",
        "stale",
        "changed",
        "integration",
        "failed",
        "legacy",
        "unscoped",
        "different",
    ],
)
def test_review_clock_requires_coverage(tmp_path, scenario, variant):
    state, calls = scenario
    if variant == "partial":
        calls.reverse()
    if variant == "error":
        calls[1]["result"]["status"] = "error"
    if variant == "empty":
        calls.clear()
    if variant == "stale":
        calls[0]["result"]["record"]["revision"] = 1
    if variant == "changed":
        state.list_kb = lambda key, **kw: []
    if variant == "integration":
        state.hook_state["node_inputs"]["mode"] = "integration"
    receipt = review.finish(state, calls)
    if variant == "legacy":
        receipt = {}
    if variant == "unscoped":
        receipt.pop("review_scope")
    if variant == "different":
        state.project_worktree = tmp_path / "other"
    folder = tmp_path / "1234567890-aaaaaa"
    folder.mkdir()
    (folder / "summary.json").write_text(
        json.dumps(
            dict(
                node_type="_curator",
                status="failed" if variant == "failed" else "completed",
                **receipt,
            )
        )
    )
    assert bool(last_dreaming_at("p", state=state)) == (variant == "ok")


@pytest.mark.asyncio
async def test_large_record_all_pages_from_real_tool_in_order(tmp_path, monkeypatch):
    from copy import deepcopy

    from core.bootstrap import bootstrap
    from core.state import State
    from core.tool_registry import execute

    bootstrap()
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    state = State.new("_curator", tmp_path / "runs", project_id="review")
    state.hook_state["node_inputs"] = {"mode": "dreaming"}
    item = state.write_kb(
        "claims",
        dict(
            claim_text="海水温度" * 1750,
            claim_type="empirical",
            orphan_reason="controlled",
            scope="project",
        ),
    )[0]
    review.prepare(state)
    pages = []
    args = dict(entity="claims", kb_id=item["id"], limit=7000)
    while args:
        value = await execute("get_kb_record", state, **args)
        assert value["status"] == "success" and value.get("record_json_page"), value
        pages.append(dict(name="get_kb_record", args=args, result=value))
        args = value.get("read_ref")
    assert len(pages) > 2
    args = dict(scan_type="mode3", target_entity="claims", target_id=item["id"])
    scan = dict(name="curator_scan", args=args, result=await execute("curator_scan", state, **args))

    def done(calls):
        return review.complete(
            dict(node_type="_curator", status="completed", **review.finish(state, calls))
        )

    assert done(pages + [scan])
    assert not done(pages[1:] + [scan])
    assert not done([pages[0], *pages[2:], scan])
    assert not done([*pages[:-1], scan, pages[-1]])
    for key in ("total_bytes", "revision", "offset", "next_offset"):
        invalid = deepcopy(pages)
        invalid[1]["result"][key] += 1
        assert not done(invalid + [scan])
    invalid = deepcopy(pages)
    invalid[1]["result"]["record_json_page"] = "partial"
    assert not done(invalid + [scan])


def test_workspace_replacement_cannot_inherit_review_or_notebook(tmp_path, scenario):
    import hashlib

    from core.research_learning import Notebook

    state, calls = scenario
    state.run_id = "test"
    legacy = hashlib.sha256(json.dumps(["org", "p", str(tmp_path.resolve())]).encode()).hexdigest()
    assert review.scope_key(state) == legacy
    marker = tmp_path / ".research/workspace.json"
    marker.parent.mkdir()
    marker.write_text(json.dumps(dict(project_id="p", workspace_id="a", version=1)))
    book = Notebook(state)
    assert book.scope != legacy
    book.event("decision", "d", {"question": "only workspace A"})
    review.prepare(state)
    marker.write_text(json.dumps(dict(project_id="p", workspace_id="b", version=1)))
    assert Notebook(state, read_only=True).recent("decision") == []
    assert "review_receipt" not in review.finish(state, calls)
    marker.write_text(json.dumps(dict(project_id="other", workspace_id="a", version=1)))
    with pytest.raises(ValueError):
        review.scope_key(state)
    marker.unlink()
    marker.symlink_to(tmp_path / "other")
    with pytest.raises(PermissionError):
        review.scope_key(state)


@pytest.mark.parametrize("case", ["same", "different", "write"])
def test_pending_acknowledgement_does_not_drop_concurrent_events(case):
    from core import dreaming_scheduler as scheduler

    pid = "events"
    scheduler.mark_pending(pid, reason="first")
    snapshot = scheduler.pending_snapshot(pid)
    if case == "write":
        scheduler.on_kb_write(pid, entity="claims", record={})
    else:
        scheduler.mark_pending(pid, reason="first" if case == "same" else "second")
    assert not scheduler.clear_pending(pid, expected=snapshot)
    assert scheduler.read_pending(pid)
    assert scheduler.clear_pending(pid, expected=scheduler.pending_snapshot(pid))
    assert scheduler.read_pending(pid) is None


def test_only_one_full_review_can_acknowledge_a_snapshot():
    from concurrent.futures import ThreadPoolExecutor

    from core import dreaming_scheduler as scheduler

    pid = "concurrent"
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: scheduler.on_kb_write(pid, entity="claims", record={}), range(60)))
        assert scheduler._read_counter(pid) == 60
        snapshot = scheduler.pending_snapshot(pid)
        assert (
            sum(pool.map(lambda _: scheduler.clear_pending(pid, expected=snapshot), range(10))) == 1
        )


@pytest.mark.asyncio
async def test_legacy_sweep_opt_in_qa_empty_and_skip_during_review(scenario, tmp_path, monkeypatch):
    import asyncio

    from cli import chat as ui
    from cli.commands import _handle_slash
    from core import dreaming_scheduler as scheduler
    from core import executor

    state, _ = scenario
    state.root = tmp_path
    started = asyncio.Event()
    invocations = []

    async def hold(**kwargs):
        invocations.append(kwargs["node_type"])
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(executor, "execute_node", hold)
    monkeypatch.delenv("HARNESS_AUTO_DREAMING", raising=False)
    state._research_dispatched = True
    assert ui._maybe_start_dreaming(state, None, None) is None
    monkeypatch.setenv("HARNESS_AUTO_DREAMING", "1")
    state._research_dispatched = False
    assert ui._maybe_start_dreaming(state, None, None) is None
    state._research_dispatched = True
    inventory = state.list_kb
    state.list_kb = lambda *a, **kw: []
    scheduler.mark_pending(state.project_id, reason="old")
    await ui._maybe_start_dreaming(state, None, None)
    assert not invocations and scheduler.read_pending(state.project_id)
    state.list_kb = inventory
    task = ui._maybe_start_dreaming(state, None, None)
    await asyncio.wait_for(started.wait(), 2)
    scheduler.mark_pending(state.project_id, reason="new")
    await _handle_slash("/skip-dreaming", state, [])
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "new" in scheduler.read_pending(state.project_id)["reasons"]
    assert scheduler.last_dreaming_at(state.project_id, state=state) is None
    assert ui._maybe_start_dreaming(state, None, None) is task
    assert invocations == ["_curator"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["interactive", "task_file", "platform"])
async def test_shared_entry_only_resumes_backlog_after_research_without_new_artifacts(
    tmp_path, monkeypatch, entry
):
    import asyncio

    import chat
    import platform_runtime
    from cli import chat as ui
    from core import coordinator_turn, learning_review, session_driver
    from core.agent_loop import LoopResult
    from core.harness import NodeHarness
    from tests.test_learning_review import Model
    from tests.test_small_delegation_inputs import parent

    state = parent(tmp_path)
    harness = NodeHarness(node_type="_orchestrator", tools=[], system_prompt="test")
    book = learning_review.Notebook(state)
    learning_review.queue(book, [learning_review.observation(book, "old", {"sample": 3})])
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "12000")
    model, messages, calls = Model(), [], []

    async def loop(*args):
        result = LoopResult(
            final_text="finished", turns=1, tool_calls=list(calls), terminal_cause="model_finished"
        )
        coordinator_turn.record(state, result)
        return result

    async def reply(*args, **kwargs):
        return "finished"

    monkeypatch.setattr(chat, "run_loop", loop)
    monkeypatch.setattr(chat, "_post_loop_reply", reply)
    chat_state = chat.ChatState()

    async def turn(prompt):
        if entry == "interactive":
            assert await chat._run_one_turn(state, harness, messages, model, prompt, chat_state)
        elif entry == "platform":
            frontend = platform_runtime._one_shot_frontend(lambda *a, **kw: None, "test")
            result = await session_driver.run_turn(
                state, harness, messages, model, prompt, frontend=frontend
            )
            assert result.status == "completed"
        else:
            task = tmp_path / "task.txt"
            task.write_text(prompt)
            args = SimpleNamespace(task_file=task, json_output=True, continuous=False)
            assert (
                await ui._run_non_interactive_task(
                    args=args,
                    state=state,
                    harness=harness,
                    llm=model,
                    messages=messages,
                    chat_state=chat_state,
                    mcp_clients=[],
                    saved_term=None,
                )
                == 0
            )
        await asyncio.gather(*learning_review._ACTIVE)

    state.hook_state["_dispatched_any_child"] = True  # historical activity is not this turn
    await turn("What is an average?")
    assert model.calls == 0 and not state._research_dispatched
    calls.append(
        {"name": "run_node", "args": {"node_type": "analysis"}, "result": {"status": "success"}}
    )
    await turn("Analyze the previous data")
    assert state._research_dispatched and model.calls == 1
    assert learning_review.pending_changes(book)
    assert state.list_artifacts(own_only=True) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["success", "newer", "turn_cap", "failed", "partial"])
async def test_legacy_sweep_acknowledges_only_covered_snapshot(
    scenario, tmp_path, monkeypatch, result
):
    from cli import chat as ui
    from core import dreaming_scheduler as scheduler
    from core import executor

    state, calls = scenario
    state.root = tmp_path
    state._research_dispatched = True
    monkeypatch.setenv("HARNESS_AUTO_DREAMING", "1")
    scheduler.mark_pending(state.project_id, reason="old")

    async def review_job(**kwargs):
        if result == "newer":
            scheduler.mark_pending(state.project_id, reason="old")
        return {
            "status": "failed" if result == "failed" else "completed",
            "loop_terminal": {"kind": "cancelled", "cause": "turn_cap"}
            if result == "turn_cap"
            else {},
            "node_type": "_curator",
            **review.finish(state, calls[:1] if result == "partial" else calls),
        }

    monkeypatch.setattr(executor, "execute_node", review_job)
    task = ui._maybe_start_dreaming(state, None, None)
    await task
    assert bool(scheduler.read_pending(state.project_id)) == (result != "success")
    assert ui._maybe_start_dreaming(state, None, None) is task


def test_only_real_research_dispatch_resumes_backlog():
    from chat import _research_dispatch

    def check(jobs, results):
        return _research_dispatch(
            SimpleNamespace(
                status="completed",
                tool_calls=[
                    dict(
                        name="run_nodes_parallel", args={"jobs": jobs}, result={"results": results}
                    )
                ],
            )
        )

    ok, error = {"status": "success"}, {"status": "error"}
    assert check([{"node_type": "_curator"}, {"node_type": "analysis"}], [ok, ok])
    assert not check([{"node_type": "_curator"}, {"node_type": "analysis"}], [ok, error])
    assert not check([{"node_type": "analysis", "read_only": True}], [ok])
    assert not check(3, [error])
