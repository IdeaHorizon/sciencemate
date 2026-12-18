"""Regressions from the Sidon, seasonal ocean, and floor-effect archive reviews."""

from __future__ import annotations

import json

import pytest

from core.context_engine import _format_kb_entry_rich
from core.knowledge_retrieval import compare_conditions, read_scope, retrieve
from core.scientific_questions import problems, question_digest, question_view
from core.state import State
from nodes.analysis.tools.analysis_mode import unresolvable_adjudication_evidence
from nodes.analysis.tools.research_state import _update_research_state
from shared.lib.kb_result_budget import summarize_kb_record
from shared.tools.library.kb import _get_kb_record, _search_kb, project_research_state_to_kb


@pytest.fixture
def workspace(tmp_path):
    s = State.new("analysis", tmp_path / "runs", project_id="managed", session_id="branch")
    root = tmp_path / "branch"
    (root / ".research").mkdir(parents=True)
    (root / ".research/workspace.json").write_text(
        json.dumps({"workspace_id": "branch", "project_id": s.project_id})
    )
    s.project_worktree = root
    s.workspace_records_dir = root / "plan"
    s.workspace_records_dir.mkdir()
    (s.workspace_records_dir / "counts.csv").write_text("arm,ncoll\nalgebraic,38\nother,38\n")
    return s


def measured():
    return {
        "id": "H1",
        "status": "supported",
        "proposition": "Sidon algebraic sets have strictly fewer colliding moduli.",
        "evidence": ["plan/counts.csv"],
        "scope_dimensions": {"k": 13, "N": 118, "diameter": 117},
        "limitations": ["Only one matched pair, population comparison unresolved."],
        "observations": [
            {
                "source": "plan/counts.csv",
                "locator": "rows 2 and 3",
                "metric": "ncoll",
                "unit": "moduli",
                "contrast": "algebraic minus other",
                "count_unit": "distinct pairs",
                "n_used": 1,
                "uncertainty": "exact for this pair",
                "estimate": 0,
                "relation": "challenges",
            }
        ],
        "next_test": "Generate unrelated constructions before extending the window.",
    }


def latest(s):
    return s.read_artifact("research_state__research_state")


async def submit(s, rows, *, project=True):
    result = await _update_research_state(
        s, verdict="continue", change_reason="Recompute", hypotheses=rows
    )
    assert result["status"] == "success", result
    if project:
        return await project_research_state_to_kb(s, latest(s))


def heads(s):
    return {r["hypothesis_id"]: r for r in read_scope(s).views("claims", "project")}


@pytest.mark.asyncio
async def test_structured_projection_idempotence_and_conditional_retrieval(workspace):
    s = workspace
    row = measured()
    out = (await submit(s, [row]))[0]
    assert out["changed"], out
    rec = s.get_kb_record("claims", out["claim_id"])
    assert rec["scope_dimensions"] == row["scope_dimensions"]
    assert rec["predicted_outcome"] != rec["claim_text"]
    assert rec["research_judgment"]["observations"] == row["observations"]
    assert (await submit(s, None))[0]["changed"] is False
    assert s.get_kb_record("claims", out["claim_id"]) == rec
    assert len(s.list_kb("chunks")) == 1
    view = heads(s)["H1"]
    q = question_view(view, project_id="p1")
    assert q["question_id"] != question_view(view, project_id="p2")["question_id"]
    assert q["version"] == 2
    assert q["use"] == "review_only" and "mixed_or_unresolved" in q["blockers"]
    assert len(q["distinct_source_hashes"]) == 1
    assert q["predicted_outcome"] is None
    assert "scope_unknown" not in q["blockers"]
    for query in ("ncoll", "unrelated constructions", "population comparison"):
        found = await _search_kb(s, entity_type="claims", query=query)
        summary = found["records"][0]
        assert summary["question"]["use"] == "review_only"
        assert "confidence" not in summary
        for snippet in ("only one matched pair", "n=1 distinct pairs", "challenges", "ncoll"):
            assert snippet in summary["question_digest"].lower()
    rendered = _format_kb_entry_rich("claims", view)
    assert "scope" in rendered and "predicted:" not in rendered
    direct = await _get_kb_record(s, "claims", out["claim_id"])
    assert not direct["current_use"]["allowed"]


@pytest.mark.asyncio
async def test_identical_headline_and_status_cannot_mask_revised_metric(workspace):
    s = workspace
    before = measured()
    first = (await submit(s, [before]))[0]
    old = question_view(heads(s)["H1"])
    child, _ = s.write_kb(
        "claims",
        {
            "claim_text": "Secondary theorem",
            "claim_type": "empirical",
            "orphan_reason": "controlled",
            "sources": [first["claim_id"]],
            "scope": "project",
        },
    )
    assert retrieve(s, "claims", "Secondary theorem")["records"]
    after = measured()
    after["observations"][0]["n_used"] = 2
    await submit(s, [after], project=False)
    changed = next(x for x in read_scope(s).views("claims") if x["id"] == first["claim_id"])
    new = question_view(changed)
    assert old["question_id"] == new["question_id"] and old["fingerprint"] != new["fingerprint"]
    assert new["observations"][0]["n_used"] == 2
    child_view = next(x for x in read_scope(s).views("claims") if x["id"] == child["id"])
    assert child_view["restriction"] == "source_revision_changed"
    assert not retrieve(s, "claims", "Secondary theorem")["records"]
    correction = (await project_research_state_to_kb(s, latest(s)))[0]
    assert correction["changed"] and correction["claim_id"] == first["claim_id"]
    assert not retrieve(s, "claims", "Secondary theorem")["records"]


@pytest.mark.asyncio
async def test_current_scope_removal_and_sibling_uses_own_pins(workspace):
    s = workspace
    left = measured()
    right = {**measured(), "id": "H2", "proposition": "Adjacent windows are concordant."}
    await submit(s, [left, right])
    old = heads(s)["H1"]["research_judgment"]["evidence_pins"]
    (s.workspace_records_dir / "counts.csv").write_text("arm,ncoll\nalgebraic,38\nother,39\n")
    right["scope_dimensions"] = {}
    right["observations"][0]["estimate"] = -1
    await submit(s, [left, right])
    items = heads(s)
    assert items["H1"]["research_judgment"]["evidence_pins"] == old
    assert items["H1"]["restriction"] == "file_changed_or_unavailable"
    assert items["H2"]["research_judgment"]["evidence_pins"] != old
    assert "restriction" not in items["H2"]
    assert items["H2"]["scope_dimensions"] == {}
    assert "scope_unknown" in question_view(items["H2"])["blockers"]
    bad = unresolvable_adjudication_evidence(s, [left, right])
    assert [r["id"] for r in bad] == ["H1"]
    await submit(s, None)
    assert heads(s)["H1"]["restriction"] == "file_changed_or_unavailable"


@pytest.mark.asyncio
async def test_zero_usable_cells_remain_unresolved(workspace):
    row = {**measured(), "status": "inconclusive"}
    obs = row["observations"][0]
    obs.update(relation="untestable", n_used=0)
    obs.pop("estimate")
    assert not problems(row)
    await submit(workspace, [row])
    item = heads(workspace)["H1"]
    assert "n=0" in question_digest(item)
    assert question_view(item)["use"] == "review_only"
    assert not (await _search_kb(workspace, query="Sidon", purpose="counterevidence"))["records"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"source": "elsewhere.csv"},
        {"n_used": True},
        {"n_used": 0},
        {"n_used": -1},
        {"estimate": float("inf")},
        {"estimate": True},
        {"estimate": float("nan")},
        {"count_unit": " "},
        {"relation": "untestable"},
        {"relation": "verified"},
        {"sql": "unsupported"},
    ],
)
@pytest.mark.asyncio
async def test_malformed_observations_never_enter_ledger(workspace, invalid):
    row = measured()
    row["observations"][0].update(invalid)
    result = await _update_research_state(workspace, verdict="continue", hypotheses=[row])
    assert result["status"] == "error" and "observations" in result["problems"][0]
    assert latest(workspace) is None


def test_conditional_use_requires_exact_known_conditions_and_current_validated_evidence():
    row = measured()
    row["observations"][0].update(relation="supports", estimate=-1)
    row["evidence_pins"] = {"plan/counts.csv": "1" * 64}
    claim = {"research_judgment": row, "status": "validated", "_judgment_current": True}
    exact = row["scope_dimensions"]
    # A literal hash in a detached dict is not a host verification receipt.
    assert question_view(claim, conditions=exact)["use"] == "review_only"
    assert "not_recomputed" in question_view(claim, conditions=exact)["blockers"]
    for condition in ({"k": 13}, {**exact, "k": "unknown"}, {**exact, "k": 14}):
        assert question_view(claim, conditions=condition)["use"] == "review_only"
    assert compare_conditions(exact, {"k": 13})["status"] == "unknown"
    scoped = {**claim, "retrieval": {"condition_match": {"status": "conflict"}}}
    assert "review_only" in question_digest(scoped)
    assert (
        question_view({**claim, "restriction": "file_changed_or_unavailable"})["use"]
        == "review_only"
    )


def test_legacy_matched_tie_keeps_caveat_together_and_skips_fake_prediction():
    statement = "Fewer intervals, fewer collisions, smaller maxima."
    note = (
        "Long unmatched table of raw estimates. " * 12
        + "At N=118, 20 vs 22 intervals, 38 vs 38 ncoll, 13 vs 16 maxc. "
        + "The collision advantage VANISHES there, on one pair. "
        + "Table diagnostics. " * 12
    )
    claim = {
        "claim_type": "hypothesis",
        "claim_text": statement,
        "predicted_outcome": statement,
        "research_judgment": {"status": "supported", "version": 4, "note": note},
    }
    for display in [
        _format_kb_entry_rich("claims", claim),
        summarize_kb_record("claims", claim)["question_digest"],
    ]:
        assert "38 vs 38 ncoll" in display and "one pair" in display
        assert "review_only" in display and "predicted:" not in display
    row = measured()
    row["limitations"] = ["X" * 210, "Y" * 230]
    long = question_digest({"research_judgment": row})
    assert len(long) <= 560 and "ncoll" not in long and "omitted" in long


def test_archive_dry_run_namespaces_duplicate_ids_and_surfaces_unindexed_work(tmp_path):
    from scripts.audit_research_questions import audit

    for team in ("first", "second", "missing"):
        project = tmp_path / "runs" / team / "projects" / "study"
        nested = project / "runs" / "trial"
        nested.mkdir(parents=True)
        (nested / "transcript.jsonl").touch()
        if team == "missing":
            folder = project / "sessions/paper/experiments"
            folder.mkdir(parents=True)
            (folder / "CROSSOVER_REPORT.md").write_text("Private result")
            continue
        (project / "kb_claims.jsonl").write_text(
            json.dumps(
                {
                    "id": "claim_same",
                    "hypothesis_id": "Q1",
                    "scope": "project",
                    "research_judgment": {"status": "supported", "note": "Untrusted private quote"},
                }
            )
            + "\n"
        )

    def snapshot():
        return {f: f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()}

    before = snapshot()
    result = audit([tmp_path, tmp_path])
    assert result["projects"] == 3 and result["claims"] == 2
    ids = {r["question_id"] for r in result["records"] if r["kind"] == "review_claim"}
    assert len(ids) == 2
    assert all(not r["eligible"] for r in result["records"])
    assert "private" not in json.dumps(result).lower()
    assert "CROSSOVER_REPORT.md" in json.dumps(result)
    assert "Untrusted private quote" in json.dumps(audit([tmp_path], preview=True))
    assert snapshot() == before


@pytest.mark.asyncio
async def test_current_plan_updates_keep_review_digest_stable_and_dissent_searchable(workspace):
    s = workspace
    row = measured()
    out = (await submit(s, [row]))[0]
    assert out["landed_status"] == "provisional" and "Mixed" in out["authority_note"]
    before = question_digest(heads(s)["H1"])
    negative = await _search_kb(s, query="Sidon", purpose="counterevidence")
    assert negative["records"][0]["id"] == out["claim_id"]
    await submit(s, None)
    assert question_digest(heads(s)["H1"]) == before
    withdrawn = {**row, "status": "withdrawn", "withdrawn_reason": "Treatment assignment was wrong"}
    await submit(s, [withdrawn])
    latest_search = await _search_kb(s, entity_type="claims", query="Sidon")
    assert not latest_search["records"]
    assert "withdrawn" in latest_search["corrections_only"][0]["judgment"]
    assert "Sidon algebraic sets" not in str(latest_search["corrections_only"])
    assert "assignment was wrong" in latest_search["corrections_only"][0]["judgment"]
    assert "ncoll" not in latest_search["corrections_only"][0]["judgment"]
    negative = await _search_kb(s, query="Sidon", purpose="counterevidence")
    assert not negative["records"]


@pytest.mark.asyncio
async def test_same_version_conflict_is_not_a_second_measurement(workspace):
    row = measured()
    await submit(workspace, [row])
    prior = heads(workspace)["H1"]
    replay = json.loads(json.dumps(latest(workspace)))
    replay["metadata"]["hypotheses"][0]["observations"][0]["n_used"] = 44
    rejected = (await project_research_state_to_kb(workspace, replay))[0]
    assert not rejected["changed"] and rejected["reason"] == "same_version_conflict"
    assert heads(workspace)["H1"] == prior
