"""Cross-workspace, evidence-binding and counterexample regressions."""

from __future__ import annotations

import json

import numpy as np
import pytest

from core import kb_vector_index as index
from core.knowledge_retrieval import retrieve
from core.state import State


class _Embeddings:
    model_id = "controlled-2d"
    dim = 2

    def embed(self, texts):
        return np.tile(np.array([1.0, 0.0], dtype=np.float32), (len(texts), 1))


def managed(tmp_path, branch="A"):
    state = State.new(
        "analysis", tmp_path / "runs", project_id="managed-science", session_id=branch
    )
    worktree = tmp_path / branch
    (worktree / ".research").mkdir(parents=True)
    (worktree / ".research/workspace.json").write_text(
        json.dumps({"workspace_id": branch, "project_id": state.project_id})
    )
    state.project_worktree = worktree
    return state


def claim(state, text="Results from trial A", **extra):
    return state.write_kb(
        "claims",
        {
            "claim_text": text,
            "claim_type": "empirical",
            "orphan_reason": "controlled",
            "scope": "project",
            **extra,
        },
    )[0]


def test_semantic_index_uses_managed_source_and_cache_is_per_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "0")
    monkeypatch.setattr("core.embeddings.get_default_embedding_client", _Embeddings)
    a, b = managed(tmp_path), managed(tmp_path, "B")
    expected = [claim(a), claim(b, "Another observation from B")]
    assert index.project_index(a) != index.project_index(b)
    for state, record in ((a, expected[0]), (b, expected[1])):
        location = index.project_index(state)
        assert not index._scope_embeddings_dir("project", location).is_relative_to(
            state.project_worktree
        )
        assert index.load_index("claims", "project", location)[1] == [record["id"]]
        found = retrieve(state, "claims", "unrelated query", scope="project")
        assert [r["id"] for r in found["records"]] == [record["id"]]
        assert found["health"]["semantic"] == "ready"
        assert found["records"][0]["retrieval"]["semantic_score"] == 1
        assert (
            retrieve(state, "concepts", "unknown", scope="project")["health"]["semantic"] == "empty"
        )
    assert index.load_index("claims", "project", a.project_id)[1] == []


def test_wrong_root_not_ready_even_if_signature_valid(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    a = managed(tmp_path)
    record = claim(a)
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "0")
    monkeypatch.setattr("core.embeddings.get_default_embedding_client", _Embeddings)
    monkeypatch.setattr(index, "project_index", lambda state: state.project_id)
    result = retrieve(a, "claims", "Results", scope="project")
    assert result["health"]["scopes"]["project"] == "incomplete_coverage"
    assert result["health"]["semantic"] == "unavailable"
    assert result["records"][0]["id"] == record["id"]


def test_knowledge_health_uses_explicit_workspace(tmp_path, monkeypatch, capsys):
    from core.knowledge_health import main

    a = managed(tmp_path)
    claim(a)
    monkeypatch.setattr("core.embeddings.get_default_embedding_client", _Embeddings)
    monkeypatch.setattr(
        "sys.argv",
        [
            "health",
            "--project-id",
            a.project_id,
            "--workspace",
            str(a.project_worktree),
            "--rebuild-indexes",
        ],
    )
    main()
    health = json.loads(capsys.readouterr().out)["project"]
    assert health["entities"]["claims"]["records"] == health["indexes"]["claims"]["indexed"] == 1
    monkeypatch.setattr(
        "sys.argv", ["health", "--project-id", "different", "--workspace", str(a.project_worktree)]
    )
    with pytest.raises(SystemExit):
        main()


@pytest.mark.asyncio
async def test_projected_evidence_binds_files_and_distinguishes_long_artifact_ids(tmp_path):
    from nodes.analysis.tools.analysis_mode import unresolvable_adjudication_evidence
    from nodes.analysis.tools.research_state import _update_research_state
    from shared.lib.kb_schema import is_experiment_id
    from shared.tools.library.kb import project_research_state_to_kb

    state = managed(tmp_path)
    state.workspace_records_dir = state.project_worktree / "plan"
    state.workspace_records_dir.mkdir()
    evidence = state.workspace_records_dir / "recount.txt"
    evidence.write_text("Observed 168, rejecting 237")
    log = state.save_artifact("experiment_log", "long_experiment_identity_107", "measured 168")[
        "id"
    ]
    assert not is_experiment_id(log)
    assert is_experiment_id("experiment_0a1b2c3d4e5f")
    rows = [
        {
            "id": f"H{i}",
            "status": "refuted",
            "proposition": "AsterLake has 237 samples.",
            "note": "Measured 168",
            "evidence": [ref],
        }
        for i, ref in enumerate([log, "plan/recount.txt"], 1)
    ]
    saved = await _update_research_state(state, verdict="continue", hypotheses=rows)
    assert saved["status"] == "success", saved
    source = state.read_artifact("research_state__research_state")
    assert (
        source["metadata"]["file_evidence_pins"]["plan/recount.txt"]["bytes"]
        == evidence.stat().st_size
    )
    assert not unresolvable_adjudication_evidence(state, rows)
    outcome = await project_research_state_to_kb(state, source)
    assert all(r["action"] == "flipped" for r in outcome), outcome
    chunks = [
        state.get_kb_record("chunks", state.get_kb_record("claims", r["claim_id"])["sources"][0])
        for r in outcome
    ]
    assert chunks[0]["origin_artifact_id"] == log
    assert chunks[1]["origin_file_pin"]["project_path"] == "plan/recount.txt"
    assert "Observed 168" not in chunks[1]["text"]
    evidence.write_text("Changed")
    assert unresolvable_adjudication_evidence(state, rows)[0]["id"] == "H2"


def test_file_evidence_refuses_unverified_replacement_and_escape(tmp_path):
    from core.kb_file_evidence import file_is_current, pin_project_files, register_file_pin

    state = managed(tmp_path)
    target = state.project_worktree / "dataset.csv"
    target.write_text("sample A")
    outside = tmp_path / "outside"
    outside.write_text("other project")
    (state.project_worktree / "link").symlink_to(outside)
    (state.project_worktree / ".env").write_text("irrelevant")
    pins = pin_project_files(
        state,
        [
            {
                "evidence": [
                    "dataset.csv",
                    "link",
                    ".env",
                    "../outside",
                    ".research/workspace.json",
                    "missing.txt",
                ]
            }
        ],
    )
    assert set(pins) == {"dataset.csv"}
    pin = pins["dataset.csv"]
    assert file_is_current(state, pin)
    target.write_text("sample B")
    assert not file_is_current(state, pin)
    assert not register_file_pin(state, pin)
    assert not state.list_kb("chunks")


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["refuted", "withdrawn"])
async def test_authoritative_change_quarantines_all_read_paths_before_projection(tmp_path, verdict):
    from core.context_engine import _build_user_prompt, _search_kb_for_context
    from core.harness import NodeHarness
    from core.loop_hooks import HookContext
    from core.loop_hooks_builtin import _kb_delta_on_turn_start
    from nodes.analysis.tools.research_state import _update_research_state
    from shared.tools.library.kb import (
        _create_concept,
        _get_kb_record,
        _search_kb,
        project_research_state_to_kb,
    )

    state = managed(tmp_path)
    state.workspace_records_dir = state.project_worktree / "plan"
    state.workspace_records_dir.mkdir()
    evidence = state.workspace_records_dir / "sample.txt"
    evidence.write_text("237 observations")
    hypothesis = {
        "id": "H1",
        "status": "supported",
        "proposition": "AsterLake sample size equals 237.",
        "scope_dimensions": {"season": "spring"},
        "evidence": ["plan/sample.txt"],
    }
    await _update_research_state(state, verdict="continue", hypotheses=[hypothesis])
    first = state.read_artifact("research_state__research_state")
    outcome = await project_research_state_to_kb(state, first)
    parent = outcome[0]["claim_id"]
    child = claim(state, "AsterLake derived speed", sources=[parent])
    sibling = claim(state, "Independent AsterLake bird count")
    concept = await _create_concept(
        state, "AsterLake sample", "dataset", "Reported 237", source_claim_ids=[child["id"]]
    )
    assert {r["id"] for r in retrieve(state, "claims", "AsterLake")["records"]} == {
        parent,
        child["id"],
        sibling["id"],
    }
    assert retrieve(state, "concepts", "AsterLake")["records"]
    harness = NodeHarness(node_type="analysis", kb_query="general knowledge")
    ctx = HookContext(harness, state, [], 1)
    assert not _kb_delta_on_turn_start(ctx)
    before = state._kb_path("claims", "project").read_bytes()
    # No claim write, no curator, no index rebuild.
    revised = {
        **hypothesis,
        "status": verdict,
        "note": "Measured 168",
        "withdrawn_reason": "Wrong count",
    }
    result = await _update_research_state(
        state, verdict="continue", change_reason="Recount", hypotheses=[revised]
    )
    assert result["status"] == "success", result
    assert state._kb_path("claims", "project").read_bytes() == before
    assert [r["id"] for r in retrieve(state, "claims", "AsterLake")["records"]] == [sibling["id"]]
    assert not retrieve(state, "concepts", "AsterLake")["records"]
    assert [r["id"] for r in _search_kb_for_context(state, "AsterLake")["claims"]] == [
        sibling["id"]
    ]
    opening = _build_user_prompt(harness, state, {"task": "AsterLake"})
    assert "Measured 168" in opening and f"research_judgment={verdict}" in opening
    assert "derived speed" not in opening and "sample size equals 237" not in opening
    normal = await _search_kb(state, entity_type="claims", query="AsterLake")
    assert [r["id"] for r in normal["records"]] == [sibling["id"]]
    historical = await _search_kb(
        state, entity_type="claims", query="AsterLake", include_invalid=True
    )
    items = {r["id"]: r for r in historical["records"]}
    assert items[parent]["research_judgment"]["status"] == verdict
    assert items[child["id"]]["restricted_by"] == [parent]
    overview = await _search_kb(state)
    assert not any(r["id"] == parent for r in overview["recent"]["claims"])
    direct = await _get_kb_record(state, "claims", parent, limit=256)
    assert (
        not direct["current_use"]["allowed"] and "Measured 168" in direct["current_use"]["judgment"]
    )
    assert (await _get_kb_record(state, "concepts", concept["id"]))["current_use"][
        "allowed"
    ] is False
    delta = _kb_delta_on_turn_start(HookContext(harness, state, [], 2))
    assert parent in delta[0].content and "Measured 168" in delta[0].content
    assert child["id"] in delta[0].content and concept["id"] in delta[0].content
    assert not _kb_delta_on_turn_start(HookContext(harness, state, [], 3))


@pytest.mark.asyncio
async def test_downgraded_refutation_keeps_verdict_and_reason(tmp_path):
    from nodes.analysis.tools.research_state import _update_research_state
    from shared.tools.library.kb import _search_kb, project_research_state_to_kb

    state = managed(tmp_path)
    state.workspace_records_dir = state.project_worktree / "plan"
    state.workspace_records_dir.mkdir()
    row = {
        "id": "H1",
        "status": "refuted",
        "proposition": "AsterLake sample size equals 237.",
        "evidence": ["plan/missing.txt"],
        "note": "Measured 168",
    }
    await _update_research_state(state, verdict="continue", hypotheses=[row])
    result = await project_research_state_to_kb(
        state, state.read_artifact("research_state__research_state")
    )
    assert result[0]["landed_status"] == "provisional", result
    assert not (await _search_kb(state, entity_type="claims", query="AsterLake"))["records"]
    records = (
        await _search_kb(state, entity_type="claims", query="AsterLake", include_invalid=True)
    )["records"]
    assert records[0]["status"] == "provisional"
    assert records[0]["research_judgment"]["status"] == "refuted"
    assert records[0]["research_judgment"]["note"] == "Measured 168"
    negative = await _search_kb(state, query="AsterLake", purpose="counterevidence")
    assert negative["records"] == records and "不能作为正向依据" in negative["use"]


@pytest.mark.asyncio
async def test_file_mutation_blocks_support_even_with_no_new_ledger_line(tmp_path):
    from core.harness import NodeHarness
    from core.loop_hooks import HookContext
    from core.loop_hooks_builtin import _kb_delta_on_turn_start
    from nodes.analysis.tools.research_state import _update_research_state
    from shared.tools.library.kb import project_research_state_to_kb

    state = managed(tmp_path)
    state.workspace_records_dir = state.project_worktree / "plan"
    state.workspace_records_dir.mkdir()
    target = state.workspace_records_dir / "sample.txt"
    target.write_text("237 observations")
    hypothesis = {
        "id": "H1",
        "status": "supported",
        "proposition": "AsterLake sample size equals 237.",
        "evidence": ["plan/sample.txt"],
    }
    await _update_research_state(state, verdict="continue", hypotheses=[hypothesis])
    source = state.read_artifact("research_state__research_state")
    parent = (await project_research_state_to_kb(state, source))[0]["claim_id"]
    assert retrieve(state, "claims", "AsterLake")["records"]
    ctx = HookContext(NodeHarness(node_type="analysis"), state, [], 1)
    assert not _kb_delta_on_turn_start(ctx)
    assert not _kb_delta_on_turn_start(ctx)
    target.write_text("168 observations")
    assert not retrieve(state, "claims", "AsterLake")["records"]
    assert not retrieve(state, "chunks", "sample")["records"]
    await _update_research_state(state, verdict="continue", change_reason="Plan only")
    carried = state.read_artifact("research_state__research_state")
    assert carried["metadata"]["file_evidence_pins"] == source["metadata"]["file_evidence_pins"]
    assert not retrieve(state, "claims", "AsterLake")["records"]
    delta = _kb_delta_on_turn_start(ctx)
    assert parent in delta[0].content and "file_changed_or_unavailable" in delta[0].content


def test_typed_dependencies_cannot_cross_workspace_and_cycles_terminate(tmp_path):
    from core.kb_edges import add_edge, list_edges

    a, b = managed(tmp_path), managed(tmp_path, "B")
    first = claim(a, "AsterLake experiment")
    second = claim(a, "AsterLake report")
    add_edge(a, second["id"], first["id"], "depends_on")
    add_edge(a, first["id"], second["id"], "depends_on")
    assert not list_edges(b)
    assert len(retrieve(a, "claims", "AsterLake")["records"]) == 2
    a.update_lifecycle(
        "claims", first["id"], status_change={"to_status": "needs_review"}, reasoning="Retested"
    )
    assert not retrieve(a, "claims", "AsterLake")["records"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["manual_edit", "new_version", "removed"])
async def test_artifact_changed_before_projection_cannot_supply_original_evidence(tmp_path, change):
    from nodes.analysis.tools.research_state import _update_research_state
    from shared.tools.library.kb import project_research_state_to_kb

    state = managed(tmp_path)
    state.workspace_records_dir = state.project_worktree / "plan"
    state.workspace_records_dir.mkdir()
    artifact = state.save_artifact(
        "experiment_log", "long_identity_for_revisions", "237 observations"
    )
    path = state.project_worktree / state.artifact_head(artifact["id"]).path
    row = {
        "id": "H1",
        "status": "supported",
        "proposition": "AsterLake sample size equals 237.",
        "evidence": [artifact["id"]],
    }
    await _update_research_state(state, verdict="continue", hypotheses=[row])
    source = state.read_artifact("research_state__research_state")
    assert source["metadata"]["artifact_evidence_pins"][artifact["id"]]["version"] == 1
    if change == "manual_edit":
        path.write_text("168 observations")
    elif change == "removed":
        path.unlink()
    else:
        state.save_artifact("experiment_log", "long_identity_for_revisions", "168 observations")
    result = await project_research_state_to_kb(state, source)
    assert result[0]["landed_status"] == "provisional"
    assert not retrieve(state, "claims", "AsterLake")["records"]
    assert not state.list_kb("chunks")


def test_ten_thousand_sources_read_once_and_unchanged_turns_do_not_rescan(tmp_path, monkeypatch):
    from collections import Counter

    from core.context_engine import _build_user_prompt
    from core.harness import NodeHarness
    from core.loop_hooks import HookContext
    from core.loop_hooks_builtin import _kb_delta_on_turn_start

    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    state = managed(tmp_path)
    # Bulk-load a controlled existing library. Every matched claim has a
    # different source, so per-result JSONL rescans would be obvious.
    chunks = state._kb_path("chunks", "project")
    claims = state._kb_path("claims", "project")
    with chunks.open("w") as source, claims.open("w") as rows:
        for i in range(10_000):
            sid = f"chunk_{i:012d}"
            print(json.dumps({"id": sid, "scope": "project", "text": f"Source {i}"}), file=source)
            print(
                json.dumps(
                    {
                        "id": f"claim_{i:012d}",
                        "scope": "project",
                        "claim_type": "empirical",
                        "claim_text": f"CoralGrid sample {i}",
                        "sources": [sid],
                    }
                ),
                file=rows,
            )
    reads = Counter()
    original = state._read_kb_records

    def counted(path):
        reads[path] += 1
        return original(path)

    monkeypatch.setattr(state, "_read_kb_records", counted)
    harness = NodeHarness(node_type="analysis")
    opening = _build_user_prompt(harness, state, {"task": "CoralGrid"})
    assert reads[claims] == reads[chunks] == 1
    assert "10000 claim" in opening and 0 < opening.count("cited_sources=") <= 8
    assert len(opening.encode()) < 12_000
    ctx = HookContext(harness, state, [], 1)
    assert not _kb_delta_on_turn_start(ctx)
    state.hook_state = json.loads(json.dumps(state.hook_state))
    reads.clear()
    for _ in range(100):
        assert not _kb_delta_on_turn_start(ctx)
    assert not reads
