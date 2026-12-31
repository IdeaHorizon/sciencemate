"""Failure, compatibility and scientific-evidence regressions on public storage."""
from concurrent.futures import ThreadPoolExecutor
import json

import numpy as np
import pytest

from core.harness import NodeHarness
from core.knowledge_retrieval import compare_conditions, evidence_view, retrieve
from core.loop_hooks import HookContext
from core.loop_hooks_builtin import _memory_delta_on_turn_start, _memory_onboarding_on_turn_start
from core import memory as M
from core.org_delivery import org_orientation
from core.state import State, StateContractError


@pytest.fixture
def state(tmp_path):
    result = State.new("analysis", tmp_path / "runs", project_id="science")
    result.project_worktree = tmp_path / "workspace"
    result.project_worktree.mkdir()
    return result


def claim(state, text="Numerical integration failed at high density", **kw):
    if kw.get("scope") == "org":
        kw["promoted_from"] = {"project_id": "fixture_source", "source_id": "claim_source",
                               "approved_by": "regression", "at": "2026-11-26T00:00:00Z"}
    return state.write_kb("claims", {"claim_text": text, "claim_type": "empirical",
        "orphan_reason": "Controlled regression", "scope": "project", "sources": [], **kw},
        skip_semantic_dedup=True)[0]


class Client:
    model_id = "regression:2"
    dim = 2

    def embed(self, texts):
        return np.tile(np.array([1., 0.], dtype=np.float32), (len(texts), 1))


@pytest.mark.parametrize("damage", ["vectors", "ids", "manifest", "source"])
def test_index_recovers_even_when_count_and_signature_look_valid(state, damage):
    from core import kb_vector_index as index
    record = claim(state)
    client = Client()
    index.rebuild_scope("project", state.project_id, client=client)
    assert not index.should_rebuild("project", state.project_id, client=client)
    if damage == "vectors":
        index._vectors_path("claims", "project", state.project_id).write_bytes(b"incomplete")
    elif damage == "ids":
        index._ids_path("claims", "project", state.project_id).write_text('["claim_wrong"]')
    elif damage == "manifest":
        index._manifest_path("project", state.project_id).write_text("null")
    else:
        claim(state, "Independent finite size analysis")
    assert index.should_rebuild("project", state.project_id, client=client)
    assert index.rebuild_if_needed("project", state.project_id, client=client)
    assert not index.should_rebuild("project", state.project_id, client=client)
    assert record["id"] in index.load_index("claims", "project", state.project_id)[1]


def test_missing_project_index_does_not_hide_healthy_org(state, monkeypatch):
    from core import kb_vector_index as index
    org = claim(state, "Unrelated literal wording", scope="org")
    client = Client()
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "0")
    monkeypatch.setattr("core.embeddings.get_default_embedding_client", lambda: client)
    index.rebuild_scope("org", client=client)
    original = index.rebuild_if_needed
    def fail_project(scope, *args, **kwargs):
        if scope == "project":
            raise OSError("injected project index failure")
        return original(scope, *args, **kwargs)
    monkeypatch.setattr(index, "rebuild_if_needed", fail_project)
    found = retrieve(state, "claims", "semantic question without literal overlap")
    assert org["id"] in {r["id"] for r in found["records"]}
    assert found["health"]["scopes"]["project"] == "OSError"
    assert found["health"]["scopes"]["org"] == "ready"


def test_model_failure_keeps_natural_language_lexical_retrieval(state, monkeypatch):
    record = claim(state)
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "0")
    monkeypatch.setattr("core.embeddings.get_default_embedding_client", lambda: (_ for _ in ()).throw(RuntimeError("missing model")))
    found = retrieve(state, "claims", "Why did the integrator fail at high density?")
    assert found["records"][0]["id"] == record["id"]
    assert found["health"]["semantic"] == "unavailable"


def test_condition_conflict_and_missing_are_not_wildcards(state):
    low = claim(state, scope_dimensions={"density": "low", "dt": .005})
    high = claim(state, scope_dimensions={"density": "high", "dt": .0005})
    unknown = claim(state)
    found = retrieve(state, "claims", "Numerical integration", conditions={"density": "high", "dt": .0005})
    assert found["records"][0]["id"] == high["id"]
    statuses = {r["id"]: r["retrieval"]["condition_match"]["status"] for r in found["records"]}
    assert statuses[low["id"]] == "conflict" and statuses[unknown["id"]] == "unknown"
    assert compare_conditions({"dt": "5 ms"}, {"dt": .005})["status"] == "conflict"
    assert compare_conditions({"dt": None}, {"dt": .005})["status"] == "unknown"
    assert compare_conditions({"enabled": False}, {"enabled": 0})["status"] == "conflict"


def test_derived_updates_do_not_reembed_but_content_changes_do(state):
    from core import kb_vector_index as index
    record = claim(state)
    client = Client()
    index.rebuild_scope("project", state.project_id, client=client)
    state.patch_derived("claims", record["id"], {"usage_count": 12})
    assert not index.should_rebuild("project", state.project_id, client=client)
    claim(state, "A new scientific observation")
    assert index.should_rebuild("project", state.project_id, client=client)


def test_late_embedding_cannot_overwrite_a_newer_record_or_certify_other_stale_rows(state):
    from core import kb_vector_index as index
    from core.kb_embedding_text import claim_to_embed_text
    first = claim(state, sources=["doi:first"])
    other = claim(state, "A second numerical finding")
    client = Client()
    index.rebuild_scope("project", state.project_id, client=client)
    generation = index._source_fingerprints("project", state.project_id)
    claim(state, sources=["doi:second"])
    # Late A cannot overwrite B's vector or mark B covered.
    index.append_one("claims", first["id"], np.array([0., 1.], dtype=np.float32), "project", state.project_id,
                     embedding_text=claim_to_embed_text(first, concept_lookup=lambda _: None),
                     expected_record=first, expected_source=generation)
    vectors, ids = index.load_index("claims", "project", state.project_id)
    assert vectors[ids.index(first["id"])][0] == 1
    # Equal ID counts cannot certify another row whose embedding inputs changed.
    path = state._kb_path("claims", "project")
    rows = state._read_kb_records(path)
    for row in rows:
        if row["id"] == other["id"]:
            row["claim_text"] = "Corrected scientific finding"
    state._write_kb_records(path, rows)
    current = state.get_kb_record("claims", first["id"])
    index.append_one("claims", first["id"], np.array([1., 0.], dtype=np.float32), "project", state.project_id,
                     embedding_text=claim_to_embed_text(current, concept_lookup=lambda _: None),
                     expected_record=current, expected_source=index._source_fingerprints("project", state.project_id))
    assert index.should_rebuild("project", state.project_id, client=client)


def test_all_mutations_have_reachable_history_after_restart(state):
    first = claim(state, sources=["doi:first"])
    second = claim(state, sources=["doi:second"])
    assert second["id"] == first["id"] and second["revision"] == 2
    assert state.get_kb_record("claims", first["id"], revision=1)["sources"] == ["doi:first"]
    assert state.get_kb_record("claims", first["id"], revision=2)["sources"] == ["doi:first", "doi:second"]
    state.patch_derived("claims", first["id"], {"review_note": "condition remains uncertain"})
    assert state.get_kb_record("claims", first["id"])["revision"] == 3
    assert state.get_kb_record("claims", first["id"], revision=8) is None


def test_interrupted_commit_cannot_expose_uncommitted_history(state, monkeypatch):
    import core.kb_history as history
    first = claim(state, sources=["doi:first"])
    original = history.atomic_write
    def interrupted(path, data):
        if path.suffix == ".jsonl":
            raise OSError("simulated interruption before head replacement")
        return original(path, data)
    monkeypatch.setattr(history, "atomic_write", interrupted)
    with pytest.raises(OSError):
        claim(state, sources=["doi:uncommitted"])
    assert state.get_kb_record("claims", first["id"])["revision"] == 1
    assert state.get_kb_record("claims", first["id"], revision=2) is None


def test_corrupt_kb_cannot_be_silently_overwritten(state):
    claim(state)
    path = state._kb_path("claims", "project")
    with path.open("a") as stream:
        stream.write('{"id": "partial')
    before = path.read_bytes()
    with pytest.raises(StateContractError, match="Corrupt KB"):
        claim(state, "A second assertion")
    assert path.read_bytes() == before


def test_legacy_ids_and_unknown_conditions_survive_update(state):
    old = claim(state, scope_dimensions={"dt": .005})
    path = state._kb_path("claims", "project")
    legacy = {**old, "id": "claim_legacy_reference"}
    for key in ("revision", "_history_hash", "_previous_hash"):
        legacy.pop(key, None)
    path.write_text(json.dumps(legacy) + "\n")
    new = claim(state, scope_dimensions={"dt": .005}, sources=["doi:new"])
    assert new["id"] == legacy["id"]
    assert len(state.list_kb("claims", scope_filter="project")) == 1
    assert state.get_kb_record("claims", legacy["id"], revision=0)["sources"] == []
    assert claim(state, scope_dimensions={"dt": .0005})["id"] != legacy["id"]


def test_citation_pins_original_artifact_and_reports_later_changes(state):
    artifact = state.save_artifact("analysis_report", "numerics", "Measured drift: 0.01")
    chunk, _ = state.write_kb("chunks", {"text": "Measured drift: 0.01", "source": "doi:fixture",
        "origin_artifact_id": artifact["id"], "origin_artifact_version": 1, "scope": "project"})
    record = claim(state, sources=[chunk["id"]], scope_dimensions={"dt": .005})
    assert record["evidence_links"][0]["origin_artifact_version"] == 1
    state.save_artifact("analysis_report", "numerics", "Corrected drift: 0.10", amendment_reason="Correct normalization")
    read = evidence_view(state, record)
    assert read["needs_review"] and chunk["id"] in read["outdated_sources"]
    assert state.get_kb_record("claims", record["id"])["status"] == record["status"]
    again = claim(state, sources=[chunk["id"]], scope_dimensions={"dt": .005})
    assert again["evidence_links"][0]["origin_artifact_version"] == 1


def test_unchanged_manual_does_not_drain_its_backlog_across_turns(state, monkeypatch):
    # Pin the chronology. Without a query the latest peer is preferred, but a
    # later task can still retrieve an older item outside the opening budget.
    times = iter(f"2026-02-01T12:00:{i:02d}+00:00" for i in range(12))
    monkeypatch.setattr(M, "_now", lambda: next(times))
    for i in range(12):
        M.append_manual(state, section=M.SECTION_PITFALL, text=f"Observation {i}: " + "必须保留条件" * 110, nodes=["analysis"], tools=[], run_id=state.run_id)
    harness = NodeHarness(node_type="analysis", tools=[])
    _memory_delta_on_turn_start(HookContext(harness, state, [], 1))
    first = _memory_onboarding_on_turn_start(HookContext(harness, state, [], 1))
    assert len(first[0].content.encode()) <= 4400  # includes framework attribution
    assert first[0].context_slot == "memory_manual"
    assert "Observation 11:" in first[0].content
    assert "Observation 10:" not in first[0].content
    for turn in range(2, 20):
        assert _memory_delta_on_turn_start(HookContext(harness, state, first, turn)) is None
        state.hook_state = json.loads(json.dumps(state.hook_state))
    assert len(M.manual_entries(state)) == 12
    assert "_memory_manual_versions" not in state.hook_state
    assert len(first) == 1
    state.hook_state["node_inputs"] = {"task": "Observation 10"}
    updated = _memory_delta_on_turn_start(HookContext(harness, state, first, 20))
    assert updated and "Observation 10:" in updated[0].content
    assert first == []  # previous frame expired


def test_changed_user_law_refreshes_the_actual_existing_messages(state):
    from core.context_engine import build_messages
    M.append_law(state, text="Retain original numerical units", derived_from=["original user quote"])
    harness = NodeHarness(node_type="analysis", tools=[], system_prompt="Research carefully")
    messages = build_messages(harness, state, {})
    assert "Retain original numerical units" in messages[0].content
    _memory_delta_on_turn_start(HookContext(harness, state, messages, 1))
    M.append_law(state, text="Never replace unknown uncertainties by zero", derived_from=["new user quote"])
    _memory_delta_on_turn_start(HookContext(harness, state, messages, 2))
    assert "Never replace unknown uncertainties by zero" in messages[0].content


def test_concurrent_writers_preserve_all_notes_and_sources(state):
    def write(i):
        M.append_manual(state, section=M.SECTION_PITFALL, text=f"Independent observation {i}", nodes=["analysis"], tools=[], run_id=state.run_id)
        claim(state, sources=[f"doi:source-{i}"])
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(write, range(20)))
    assert len(M.manual_entries(state)) == 20
    records = state.list_kb("claims", scope_filter="project")
    assert len(records) == 1 and len(records[0]["sources"]) == 20
    assert records[0]["revision"] == 20


def test_manual_maintenance_preserves_provenance_and_concurrent_observations(state, monkeypatch):
    import threading
    import time
    from core import memory_forget as forget
    M.append_manual(state, section=M.SECTION_PITFALL, text="First measured integration failure", nodes=["analysis"], run_id="run_first")
    M.append_manual(state, section=M.SECTION_PITFALL, text="Second measured density failure", nodes=["experiment"], run_id="run_second")
    resolved, release = threading.Event(), threading.Event()
    original = M.resolve_manual_references
    def delay_resolution(entries, references, *, for_edit):
        assert for_edit is True
        result = original(entries, references, for_edit=for_edit)
        resolved.set()
        assert release.wait(5)
        return result
    monkeypatch.setattr(M, "resolve_manual_references", delay_resolution)
    with ThreadPoolExecutor(max_workers=2) as pool:
        maintenance = pool.submit(forget.merge_entries, state, ["First measured", "Second measured"],
                                  "Check the measured density before choosing the integrator")
        assert resolved.wait(5)
        writer = pool.submit(M.append_manual, state, section=M.SECTION_PITFALL,
                             text="A newly discovered future-relevant boundary condition", nodes=["analysis"], run_id="run_new")
        try:
            time.sleep(.05)
            assert not writer.done(), "Maintenance must hold the same file lock while resolving"
        finally:
            release.set()
        result = maintenance.result(timeout=5)
        writer.result(timeout=5)
    assert result["status"] == "success"
    assert set(result["entry"]["evidence_runs"]) == {"run_first", "run_second"}
    assert set(result["entry"]["nodes"]) == {"analysis", "experiment"}
    assert any("future-relevant" in e.text for e in M.manual_entries(state))


def test_empty_manual_merge_cannot_delete_lessons_and_maintenance_accepts_stable_ids(state):
    from core.memory_forget import merge_entries
    for text in ("First scientific boundary condition", "Second scientific boundary condition"):
        M.append_manual(state, section=M.SECTION_PITFALL, text=text, nodes=["analysis"], run_id=state.run_id)
    entries = M.manual_entries(state)
    assert merge_entries(state, [e.entry_id for e in entries], "")["status"] == "error"
    assert len(M.manual_entries(state)) == 2
    assert merge_entries(state, [e.entry_id for e in entries], "Retain both measured boundary conditions")["merged_count"] == 2


def test_org_uses_task_and_exposes_legacy_without_promoting_it(state):
    claim(state, "Medieval paintings", scope="org")
    relevant = claim(state, "Ising Wolff cluster exceeded the two hour budget", scope="org")
    retired = claim(state, "Ising misleading old result", scope="org")
    path = state._kb_path("claims", "org")
    rows = state._read_kb_records(path)
    for row in rows:
        if row["id"] == retired["id"]:
            row["status"] = "superseded"
    state._write_kb_records(path, rows)
    state.hook_state["node_inputs"] = {"research_question": "How should we budget an Ising Wolff cluster study?"}
    rendered = org_orientation(state)
    assert relevant["id"] in rendered and retired["id"] not in rendered
    assert "待复核" in rendered and "**验证结论**" not in rendered


@pytest.mark.asyncio
async def test_recall_returns_knowledge_and_large_records_can_be_reassembled(state):
    from shared.tools.library.memory_tools import _memory_recall
    from shared.tools.library.kb import _get_kb_record
    claim(state, "High density integration instability", claim_type="dead_end",
                   dont_repeat_reason="Energy drift", scope_dimensions={"density": "high", "dt": .005})
    response = await _memory_recall(state, "high density")
    assert response["kb_experience"]["active_dead_ends"][0]["scope_dimensions"]["dt"] == .005
    huge = claim(state, "大条目" * 10000)
    offset, pages = 0, []
    while True:
        page = await _get_kb_record(state, "claims", huge["id"], offset=offset, limit=1024,
                                   revision=huge["revision"])
        pages.append(page["record_json_page"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert json.loads("".join(pages))["claim_text"] == huge["claim_text"]


@pytest.mark.asyncio
async def test_paged_read_remains_one_revision_across_concurrent_updates(state):
    from shared.tools.library.kb import _get_kb_record
    original = claim(state, "Scientific observation " * 200, sources=["doi:original"])
    first = await _get_kb_record(state, "claims", original["id"], limit=512)
    claim(state, "Scientific observation " * 200, sources=["doi:later"])
    pages, page = [first["record_json_page"]], first
    while page["read_ref"]:
        page = await _get_kb_record(state, **page["read_ref"])
        pages.append(page["record_json_page"])
    restored = json.loads("".join(pages))
    assert restored["revision"] == 1 and restored["sources"] == ["doi:original"]
    assert (await _get_kb_record(state, "claims", original["id"], offset=512))["status"] == "error"
