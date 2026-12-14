"""Exercise real project records, session join semantics and scoped KB ingestion."""
import asyncio
import json
import threading

import pytest

from core.bootstrap import bootstrap
from core.session_driver import wait_for_background
from core.state import State

bootstrap()

from nodes._curator import background
from shared.tools.run_node import _run_node_tool, _run_nodes_parallel
from tests.test_small_delegation_inputs import parent


@pytest.fixture
def project(tmp_path):
    state = parent(tmp_path)
    state.background_curation = True
    metadata = state.project_worktree / ".research"
    metadata.mkdir(exist_ok=True)
    (metadata / "workspace.json").write_text(json.dumps({"project_id": state.project_id, "workspace_id": "test"}))
    producer = State.new("experiment", tmp_path / "runs", project_id=state.project_id,
                         session_id=state.session_id, project_worktree=state.project_worktree)
    source = producer.save_artifact("experiment_log", "temperature", "At 400 K the sign reverses.")
    job = {"node_type": "_curator", "background": True, "node_inputs": {"artifact_ids": [source["id"]]}}
    return state, producer, job


def drain(state, queued):
    assert queued["status"] == "queued", queued
    background._worker.submit(lambda: None).result(timeout=10)
    return json.loads((state.root.parent / queued["child_run_id"] / "summary.json").read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize("research_first", [True, False])
async def test_analysis_does_not_join_curator(project, monkeypatch, research_first):
    state, _, job = project
    entered, release = threading.Event(), threading.Event()
    scan = background._scan_text_for_disagreements

    def blocked(text):
        entered.set()
        assert release.wait(10)
        return scan(text)

    async def execute(**kwargs):
        assert kwargs["node_type"] == "analysis"
        assert await asyncio.to_thread(entered.wait, 5)
        assert not release.is_set()
        return {"node_type": "analysis", "run_id": "analysis-test", "status": "completed",
                "turns": 1, "tokens_used": 0, "artifacts": [], "final_text_preview": "done"}

    monkeypatch.setattr(background, "_scan_text_for_disagreements", blocked)
    monkeypatch.setattr("core.executor.execute_node", execute)
    jobs = [job, {"node_type": "analysis", "task": "解释温度反转"}]
    if research_first:
        jobs.reverse()
    try:
        batch = await _run_nodes_parallel(state, jobs=jobs)
        assert not batch["failures"], batch
        assert batch["results"][int(not research_first)]["status"] == "success"
        assert entered.is_set()
        await wait_for_background(None, state)
        assert not state.list_kb("chunks")
    finally:
        release.set()
    receipt = drain(state, batch["results"][int(research_first)])
    assert receipt["status"] == "completed", receipt
    assert receipt["session_id"] == state.session_id
    chunk, = state.list_kb("chunks")
    assert chunk["scope"] == "project" and chunk["created_by_node_type"] == "_curator"
    assert chunk["text"] == "At 400 K the sign reverses."
    assert chunk["origin_artifact_version"] == 1
    assert not (state.project_worktree / "MEMORY.md").exists()


@pytest.mark.asyncio
async def test_stale_source_and_repeated_delivery(project, monkeypatch):
    state, producer, job = project
    scan = background._scan_text_for_disagreements
    def change(text):
        producer.save_artifact("experiment_log", "temperature", "Corrected result at 310 K.")
        return scan(text)
    monkeypatch.setattr(background, "_scan_text_for_disagreements", change)
    receipt = drain(state, await _run_node_tool(state, **job))
    assert next(iter(receipt["results"].values()))["reason"] == "source_changed"
    assert not state.list_kb("chunks")
    monkeypatch.setattr(background, "_scan_text_for_disagreements", scan)
    for _ in range(2):
        assert drain(state, await _run_node_tool(state, **job))["status"] == "completed"
    chunk, = state.list_kb("chunks")
    assert chunk["text"] == "Corrected result at 310 K."
    assert chunk["origin_artifact_version"] == 2
    assert chunk["revision"] == 1 and chunk["origin_run_id"] == producer.run_id
    from core.knowledge_retrieval import retrieve
    match, = retrieve(state, "chunks", "corrected", scope="project")["records"]
    assert match["id"] == chunk["id"]
    producer.save_artifact("experiment_log", "temperature", "Only the control was cooler.")
    assert drain(state, await _run_node_tool(state, **job))["status"] == "completed"
    assert not retrieve(state, "chunks", "corrected", scope="project")["records"]
    assert state.get_kb_record("chunks", chunk["id"])["superseded_by_chunk_id"]
    producer.save_artifact("experiment_log", "temperature", chunk["text"])
    drain(state, await _run_node_tool(state, **job))
    current, = retrieve(state, "chunks", "corrected", scope="project")["records"]
    assert current["id"] != chunk["id"] and current["origin_artifact_version"] == 4
    producer.mark_frozen(current["origin_artifact_id"])
    drain(state, await _run_node_tool(state, **job))
    assert state.get_kb_record("chunks", current["id"])["origin_artifact_frozen"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["off", "scope", "read_only", "maintenance", "unregistered", "missing"])
async def test_no_implicit_foreground_fallback(project, case, monkeypatch):
    state, _, job = project
    monkeypatch.setattr(background._worker, "submit", lambda *a: pytest.fail("unauthorized background work"))
    monkeypatch.setattr("core.executor.execute_node", lambda **k: pytest.fail("foreground fallback"))
    if case == "off":
        state.background_curation = False
    if case == "scope":
        state.hook_state["_callable_nodes"] = ["analysis"]
    if case == "read_only":
        job["read_only"] = True
    if case == "maintenance":
        job["node_inputs"]["mode"] = "dreaming"
    if case == "unregistered":
        job["node_inputs"]["artifact_ids"] = ["../MEMORY.md", "compression_log__test"]
    if case == "missing":
        job["node_inputs"] = {}
    result = await _run_node_tool(state, **job)
    assert result["status"] in {"skipped", "error"}, result
    assert not state.list_kb("chunks")


@pytest.mark.asyncio
async def test_failure_has_separate_receipt(project, monkeypatch):
    state, _, job = project
    def unavailable(*args):
        raise OSError("index unavailable")
    monkeypatch.setattr(background, "register_artifact_record", unavailable)
    result = await _run_node_tool(state, **job)
    assert drain(state, result)["status"] == "failed"
    assert not state.list_kb("chunks")
    await wait_for_background(None, state)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_single_tool_side_by_side_and_constrained(project, monkeypatch, allowed):
    from core.tool_registry import execute
    state, _, job = project
    async def run(**kwargs):
        assert kwargs["node_type"] == "analysis"
        assert "curate_artifact_ids" not in kwargs["node_inputs"]
        return {"node_type": "analysis", "run_id": "native-analysis", "status": "completed",
                "turns": 1, "tokens_used": 0, "artifacts": [], "final_text_preview": "done"}
    monkeypatch.setattr("core.executor.execute_node", run)
    answer = await execute("run_node", state, node_type="analysis", task="解释已有的温度比较",
                           curate_artifact_ids=job["node_inputs"]["artifact_ids"],
                           task_constraints={} if allowed else {"disallowed_callees": ["_curator"]})
    assert answer["status"] == "success", answer
    if allowed:
        assert drain(state, answer["curation"])["status"] == "completed"
        assert len(state.list_kb("chunks")) == 1
    else:
        assert "curation" not in answer
        assert not state.list_kb("chunks")


@pytest.mark.asyncio
async def test_disagreements_are_leads_and_never_promote_or_change_verdicts(project):
    state, producer, job = project
    producer.save_artifact("experiment_log", "temperature",
                           "I disagree with claim_abcdef123456 because the sign reverses at 400 K.")
    report = drain(state, await _run_node_tool(state, **job))
    assert next(iter(report["results"].values()))["disagreements"] == 1
    source, = state.list_kb("chunks")
    assert source["disagreement_leads"][0]["claim_id"] == "claim_abcdef123456"
    assert not state.list_kb("claims")
    assert source["scope"] == "project"


@pytest.mark.asyncio
async def test_waiting_for_kb_does_not_block_research_publication(project, monkeypatch):
    import core.state
    from contextlib import contextmanager

    state, producer, job = project
    waiting, release = threading.Event(), threading.Event()
    lock = core.state._kb_file_lock

    @contextmanager
    def blocked(path):
        waiting.set()
        assert release.wait(10)
        with lock(path):
            yield

    monkeypatch.setattr(core.state, "_kb_file_lock", blocked)
    queued = await _run_node_tool(state, **job)
    try:
        assert await asyncio.to_thread(waiting.wait, 5)
        await asyncio.wait_for(asyncio.to_thread(producer.save_artifact, "experiment_log", "temperature",
                                                  "Revised during background work."), 5)
    finally:
        release.set()
    receipt = drain(state, queued)
    assert next(iter(receipt["results"].values()))["reason"] == "source_changed"
    assert not state.list_kb("chunks")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["materials", "forward", "explicit_skip", "implicit", "disabled", "file"])
async def test_evidence_is_selected_once_at_handoff(project, monkeypatch, case):
    state, producer, job = project
    state.background_curation = case != "disabled"
    [identity] = job["node_inputs"]["artifact_ids"]
    producer.save_artifact("experiment_log", "unrelated", "An unrelated experiment.")
    material = producer.artifact_head(identity).path
    (state.project_worktree / "notes.csv").write_text("temperature")
    inputs = {"material_paths": [material, "notes.csv"]}
    kwargs = {"node_inputs": inputs}
    if case == "forward":
        kwargs = {"forward_artifact_ids": [identity]}
    elif case == "explicit_skip":
        kwargs["curate_artifact_ids"] = []
    elif case == "implicit":
        kwargs = {}
    elif case == "file":
        (state.project_worktree / "inputs.json").write_text(json.dumps(inputs))
        kwargs = {"node_inputs_file": "inputs.json"}

    async def run(**kw):
        return {"node_type": "analysis", "run_id": "handoff-test", "status": "completed",
                "turns": 1, "tokens_used": 0, "artifacts": [], "final_text_preview": "done"}

    monkeypatch.setattr("core.executor.execute_node", run)
    result = await _run_node_tool(state, node_type="analysis", task=f"Explain {material}", **kwargs)
    assert result["status"] == "success", result
    if case in {"materials", "forward"}:
        assert result["curation"]["artifact_ids"] == [identity]
        assert drain(state, result["curation"])["status"] == "completed"
        source, = state.list_kb("chunks")
        assert source["origin_artifact_id"] == identity
    else:
        assert "curation" not in result
        assert not state.list_kb("chunks")
