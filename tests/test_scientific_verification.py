"""Current, scoped arithmetic and audit-only history must agree across callers."""

import copy
import json

import pytest

from core.context_engine import _format_kb_entry_rich
from core.knowledge_retrieval import read_scope
from core.scientific_questions import claim_use, problems
from core.skill_governance import SkillLibraryError, _check_prerequisites, digest
from shared.tools.library.kb import _create_claim, _get_kb_record, _search_kb
from tests.test_scientific_questions import measured, submit
from tests.test_scientific_questions import workspace as _managed_workspace

workspace = _managed_workspace

CSV = "id,arm,watts\nx,treatment,11.2\ny,control,8.0\nx,control,13.2\ny,treatment,8\n"
TARGET = {"cohort": "winter", "period": "daily"}


def comparison():
    row = measured()
    row.update(
        proposition="paired_mean_difference(watts,arm,treatment,control,id) < 0",
        scope_dimensions=TARGET,
        limitations=["One winter, two paired observations."],
    )
    row["observations"][0].update(
        metric="watts",
        unit="W",
        count_unit="pairs",
        n_used=2,
        contrast="treatment minus control",
        estimate=-1,
        relation="supports",
        uncertainty="Sample average only",
        locator="whole file",
        calculation=dict(
            kind="paired_mean_difference",
            arm_column="arm",
            left="treatment",
            right="control",
            pair_column="id",
            comparison="<",
            threshold=0,
        ),
    )
    return row


async def project(s, row, text=CSV):
    (s.workspace_records_dir / "counts.csv").write_text(text)
    return (await submit(s, [row]))[0]["claim_id"]


def dependency(s, rid):
    return dict(
        contract={},
        applies_to_nodes=["analysis"],
        body_markdown="Check average power",
        tools_used=[],
        guard=TARGET,
        hard_dependencies=[
            dict(entity="claims", id=rid, digest=digest(s.get_kb_record("claims", rid)))
        ],
    )


@pytest.mark.asyncio
async def test_cross_consumer_and_pagination_agree(workspace):
    s = workspace
    rid = await project(s, comparison())
    claim = s.get_kb_record("claims", rid)
    assert claim["status"] == "validated"
    for cond, eligible in [
        (TARGET, True),
        (None, False),
        ({}, False),
        ({"period": "daily"}, False),
        (dict(TARGET, period="weekly"), False),
        (dict(TARGET, extra=1), False),
    ]:
        verdict = claim_use(s, claim, conditions=cond)
        check = verdict["verification"]["checks"][0]
        assert (
            check["estimate"] == "-1" and check["n_used"] == 2 and check["relation"] == "supports"
        )
        assert verdict["allowed"] == eligible
        found = (await _search_kb(s, entity_type="claims", query="watts", conditions=cond))[
            "records"
        ][0]
        assert found["retrieval"]["candidate_only"] and found["question"] == verdict
        assert f"use={verdict['use']}" in found["question_digest"]
        first = await _get_kb_record(s, "claims", rid, conditions=cond, limit=256)
        second = await _get_kb_record(s, **first["read_ref"])
        assert first["current_use"]["allowed"] == second["current_use"]["allowed"] == eligible
        assert first["current_use"]["question"] == verdict
        assert f"use={verdict['use']}" in first["current_use"]["judgment"]
    _check_prerequisites(s, dependency(s, rid))
    no_guard = dependency(s, rid)
    no_guard.pop("guard")
    with pytest.raises(SkillLibraryError, match="unverified_dependency"):
        _check_prerequisites(s, no_guard)
    assert not claim_use(s, "missing", conditions=TARGET)["allowed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,reason",
    [
        (dict(estimate=1), "estimate_mismatch"),
        (dict(n_used=3), "sample_count_mismatch"),
        (dict(contrast="control minus treatment"), "calculation_statement_mismatch"),
        (dict(locator="rows 2 and 3"), "calculation_statement_mismatch"),
    ],
)
async def test_mismatch_never_silently_repaired(workspace, change, reason):
    row = comparison()
    row["observations"][0].update(change)
    rid = await project(workspace, row)
    raw = workspace.get_kb_record("claims", rid)
    assert raw["status"] != "validated"
    verdict = claim_use(workspace, rid, conditions=TARGET)
    assert reason in verdict["blockers"] and not verdict["allowed"]
    direct = await _get_kb_record(workspace, "claims", rid, conditions=TARGET)
    assert direct["record"]["research_judgment"]["observations"] == row["observations"]
    with pytest.raises(SkillLibraryError, match="unverified_dependency"):
        _check_prerequisites(workspace, dependency(workspace, rid))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "csv_text,reason",
    [
        (CSV + "y,treatment,8\n", "duplicate_or_excess_samples"),
        (CSV.replace("y,treatment,8\n", ""), "incomplete_pairs"),
        (CSV.replace("id,", "arm,"), "ambiguous_columns"),
        (CSV.replace("11.2", "NaN"), "invalid_number"),
        (CSV.replace("11.2", "1e999999"), "invalid_number"),
        (CSV.replace("x,treatment", "x,sham"), "unknown_sample_or_arm"),
        (CSV.replace("11.2", "40"), "direction_mismatch"),
    ],
)
async def test_unusable_rows_are_not_discarded(workspace, csv_text, reason):
    rid = await project(workspace, comparison(), csv_text)
    result = claim_use(workspace, rid, conditions=TARGET)
    assert not result["allowed"] and reason in result["blockers"]


@pytest.mark.asyncio
async def test_real_counterevidence_is_separate_and_revocable(workspace):
    s = workspace
    row = comparison()
    row["status"] = "refuted"
    row["observations"][0].update(estimate=0, relation="challenges")
    rid = await project(s, row, CSV.replace("11.2", "13.2"))
    assert not (await _search_kb(s, entity_type="claims", query="watts"))["records"]
    result = claim_use(s, rid, conditions=TARGET)
    assert not result["allowed"] and result["use"] == "counterevidence" and not result["blockers"]
    for cond, expected in [(TARGET, "counterevidence"), (None, "review_only"), ({}, "review_only")]:
        search = await _search_kb(s, query="watts", conditions=cond, purpose="counterevidence")
        assert search["records"][0]["question"]["use"] == expected
    (s.workspace_records_dir / "counts.csv").write_text(CSV)
    assert claim_use(s, rid, conditions=TARGET)["use"] == "review_only"


@pytest.mark.asyncio
async def test_false_counterevidence_never_counts_as_verified(workspace):
    row = comparison()
    row["status"] = "refuted"
    row["observations"][0].update(relation="challenges")
    rid = await project(workspace, row)
    result = claim_use(workspace, rid, conditions=TARGET)
    assert "direction_mismatch" in result["blockers"] and result["use"] == "review_only"


@pytest.mark.asyncio
async def test_projection_with_a_changed_scope_does_not_regrant_old_page(workspace):
    row = comparison()
    rid = await project(workspace, row)
    old = workspace.get_kb_record("claims", rid)
    row["scope_dimensions"] = dict(TARGET, period="weekly")
    assert await project(workspace, row) == rid
    target = row["scope_dimensions"]
    assert claim_use(workspace, rid, conditions=target)["allowed"]
    historical = await _get_kb_record(
        workspace, "claims", rid, revision=old["revision"], conditions=target
    )
    assert not historical["current_use"]["allowed"]
    assert "revision_changed" in historical["current_use"]["question"]["blockers"]
    assert not claim_use(workspace, old, conditions=target)["allowed"]


@pytest.mark.asyncio
async def test_unlinked_legacy_and_missing_conditions_do_not_override_policy(workspace):
    s = workspace
    rid = (
        await _create_claim(
            s,
            claim_text="An old numerical assertion",
            claim_type="empirical",
            orphan_reason="historical",
            scope_dimensions=TARGET,
        )
    )["id"]
    s.update_lifecycle("claims", rid, status_change={"to_status": "validated"}, reasoning="legacy")
    raw = s.get_kb_record("claims", rid)
    assert raw["status"] == "validated"
    direct = await _get_kb_record(s, "claims", rid, conditions=TARGET)
    assert not direct["current_use"]["allowed"]
    with pytest.raises(SkillLibraryError, match="unverified_dependency"):
        _check_prerequisites(s, dependency(s, rid))
    entry = read_scope(s).views("claims", "project")[0]
    assert "review only" in _format_kb_entry_rich("claims", entry)
    forged = copy.deepcopy(raw)
    forged["question"] = json.loads('{"use":"conditional","allowed":true}')
    assert not claim_use(s, forged, conditions=TARGET)["allowed"]


def test_calculation_cannot_accept_code_or_interpret_free_text():
    row = comparison()
    params = row["observations"][0]["calculation"]
    params.update(sql="anything")
    assert problems(row)
    params.pop("sql")
    params.update(comparison="==")
    assert problems(row)


@pytest.mark.asyncio
async def test_bilingual_recall_does_not_change_applicability(workspace, monkeypatch):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    row = comparison()
    row["search_aliases"] = ["配对功率差", "paired electrical demand"]
    rid = await project(workspace, row)
    for query, alternatives in [("功率差", []), ("配对负荷", ["electrical demand"])]:
        found = await _search_kb(
            workspace, entity_type="claims", query=query, alternate_queries=alternatives
        )
        assert found["records"][0]["id"] == rid
        assert found["records"][0]["question"]["use"] == "review_only"
    assert (await _search_kb(workspace, entity_type="claims", alternate_queries=["x"] * 4))[
        "status"
    ] == "error"
    assert problems(dict(row, search_aliases=["x"] * 9))


def test_diversity_only_defers_similar_unreviewed_candidates(workspace):
    from core.knowledge_retrieval import compare_conditions, retrieve

    docs = [
        dict(
            id=f"claim_{n}",
            claim_type="empirical",
            scope="project",
            status="provisional",
            claim_text=f"Trial {n} used wave height from buoys to estimate nearshore variation.",
            scope_dimensions={"site": n},
        )
        for n in range(8)
    ]
    docs.append(
        dict(docs[0], id="claim_extra", claim_text="A wave in a completely separate region.")
    )
    query = "wave height"

    def hits(**kwargs):
        return retrieve(
            workspace,
            "claims",
            query,
            records=docs,
            current_view=True,
            semantic=False,
            limit=10,
            **kwargs,
        )

    result = hits()
    assert result["health"]["similar_candidates_deferred"] == 7
    assert len(result["records"]) == 9
    assert result["records"][1]["id"] == "claim_extra"
    explicit = hits(conditions={"site": 6})
    assert explicit["records"][0]["id"] == "claim_6"
    assert "similar_candidates_deferred" not in explicit["health"]
    assert compare_conditions({"tags": [True]}, {"tags": [1]})["status"] == "conflict"


@pytest.mark.asyncio
async def test_translation_only_edit_does_not_rebind_changed_evidence(workspace):
    row = comparison()
    rid = await project(workspace, row)
    before = claim_use(workspace, rid, conditions=TARGET)
    row["search_aliases"] = ["平均功率"]
    assert not (await submit(workspace, [row]))[0]["changed"]
    assert claim_use(workspace, rid, conditions=TARGET)["fingerprint"] == before["fingerprint"]
    (workspace.workspace_records_dir / "counts.csv").write_text(CSV.replace("11.2", "11.20"))
    row["search_aliases"].append("输出功率")
    assert not (await submit(workspace, [row]))[0]["changed"]
    after = claim_use(workspace, rid, conditions=TARGET)
    assert not after["allowed"] and "file_changed_or_unavailable" in after["blockers"]
