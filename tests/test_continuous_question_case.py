"""An inconclusive study can motivate a new discovery, not certify the old claim."""

import pytest

from core import continuous_research, manuscript_evidence, research_claims, research_state_reader
from core.agent_loop import run_loop
from core.llm import LLMMessage
from core.loader import load_harness
from nodes.analysis.tools.research_state import _update_research_state
from nodes.writing.tests.test_complete_work_owner_loop import response
from shared.tools.run_node import _run_node_tool
from tests import test_research_followup as followup
from tests.test_manuscript_evidence import PAPER
from tests.test_study_feedback import _run

owner = followup.owner
project = followup.project

ORIGINAL = [
    {"id": f"Q{i}", "status": "inconclusive", "note": "Insufficient precision."}
    for i in range(1, 4)
] + [
    {
        "id": "Q4",
        "status": "refuted",
        "proposition": "Reversal under every calibration.",
        "evidence": ["control.txt"],
    }
]
NEW_CLAIM = "The sign changes only when the calibration offset is deliberately reversed."
Q5 = {"id": "Q5", "status": "supported", "proposition": NEW_CLAIM, "evidence": ["offset.txt"]}
CASE = {
    "claim": NEW_CLAIM,
    "contribution": "The matched crossover isolates a calibration dependence.",
    "critical_tests": "Offset reversal changes the sign in the matched pairs.",
    "remaining_limits": "No general claim about other instruments.",
    "supported_question_ids": ["Q5"],
    "unresolved_impact": (
        "Q1–Q3 cannot establish an intrinsic reversal. Q4 failed. "
        "The controlled comparison Q5 concerns only the calibration intervention."
    ),
}


async def setup(owner, *, extend):
    owner.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True)
    owner.hook_state["_callable_nodes"].append("writing")
    analyst = _run(owner, "analysis")
    analyst.hook_state["continuous_research_context"] = True
    (owner.project_worktree / "control.txt").write_text("No sign change under matched calibration.")
    initial = await _update_research_state(
        analyst,
        verdict="continue",
        hypotheses=ORIGINAL,
    )
    assert initial["status"] == "success"
    if extend:
        (owner.project_worktree / "offset.txt").write_text("Matched pairs: +2 / -2, +3 / -3.")
        revision = await _update_research_state(
            analyst,
            verdict="continue",
            hypotheses=[*ORIGINAL, Q5],
            change_reason="A controlled offset intervention distinguishes calibration effects.",
        )
        assert revision["status"] == "success"
    return analyst


async def review(owner, monkeypatch, case, path=None, *, artifact_id=None):
    """Only the model is scripted. The host commissions and verifies an actual child report."""

    class Analyst:
        model = "scripted"
        reported = False

        async def chat(self, messages, **kwargs):
            if not self.reported:
                self.reported = True
                return response(
                    "report_scientific_assessment",
                    {
                        "assessment": case["claim"],
                        "disposition": "retain",
                        "basis": "existing_evidence",
                        **(
                            {"artifact_ids": [artifact_id]}
                            if artifact_id
                            else {"evidence_paths": [path]}
                        ),
                        "direction_choice": dict(followup.LEAD, action="continue"),
                        "manuscript_case": case,
                    },
                )
            return response(text=case["claim"])

    class Coordinator:
        called = False

        async def chat(self, messages, **kwargs):
            if not self.called:
                self.called = True
                return response(
                    "run_node",
                    {
                        "node_type": "analysis",
                        "node_inputs": {"reconsider_direction": True},
                    },
                    call_id="reassess",
                )
            return response(text="Reviewed.")

    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kwargs: Analyst())
    result = await run_loop(
        load_harness("_orchestrator"),
        owner,
        [LLMMessage(role="user", content=followup.QUESTION)],
        Coordinator(),
    )
    report = result.tool_calls[0]["result"]["returned_assessment"]
    return report, owner.read_artifact(report["artifact_id"])["metadata"]


@pytest.mark.asyncio
async def test_all_original_questions_unresolved_or_refuted_cannot_commission(owner, monkeypatch):
    await setup(owner, extend=False)
    _, meta = await review(
        owner,
        monkeypatch,
        dict(CASE, claim=ORIGINAL[-1]["proposition"], supported_question_ids=["Q4"]),
        "control.txt",
    )
    assert research_claims.NO_SUPPORT in meta["article_hold"]
    assert all(f"{row['id']} {row['status']}" in meta["question"] for row in ORIGINAL)

    def unexpected(**kwargs):
        pytest.fail("A refuted prediction was turned into drafting permission")

    monkeypatch.setattr("shared.tools.run_node._run_child_dispatch", unexpected)
    blocked = await _run_node_tool(
        owner, "writing", node_inputs=dict(PAPER), task="Write a draft. Mention limitations."
    )
    assert blocked["child_started"] is False
    assert research_claims.NO_SUPPORT in blocked["error"]
    assert continuous_research.enabled(owner) and owner.hook_state["continuous_loop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["wrong_question", "missing_impact", "wrong_source"])
async def test_positive_sibling_cannot_cover_unsupported_claim(owner, monkeypatch, variant):
    await setup(owner, extend=True)
    case = dict(CASE)
    path = "offset.txt"
    if variant == "wrong_question":
        case["supported_question_ids"] = ["Q4", "Q5"]
    elif variant == "missing_impact":
        case.pop("unresolved_impact")
    else:
        path = "control.txt"
    _, meta = await review(owner, monkeypatch, case, path)
    assert meta["article_hold"]
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))["child_started"] is False


@pytest.mark.asyncio
async def test_an_independent_discovery_can_pass_until_sources_or_judgment_change(
    owner, monkeypatch
):
    analyst = await setup(owner, extend=True)
    report, meta = await review(owner, monkeypatch, CASE, "offset.txt")
    assert "article_hold" not in meta
    assert meta["question_binding"]
    draft = dict(PAPER)
    assert manuscript_evidence.before_manuscript(owner, draft) is None
    assert draft["scientific_assessment_refs"][0]["artifact_id"] == report["artifact_id"]

    raw = owner.project_worktree / "offset.txt"
    previous = raw.read_text()
    raw.write_text("Offset reversal cannot be verified.")
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))["child_started"] is False
    raw.write_text(previous)
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER)) is None

    change = await _update_research_state(
        analyst,
        verdict="continue",
        change_reason="The next experiment is under consideration.",
        direction_updates=[{"id": "D1", "question": "Could it generalize?"}],
    )
    assert change["status"] == "success"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER)) is None

    revised = await _update_research_state(
        analyst,
        verdict="continue",
        hypotheses=[*ORIGINAL, dict(Q5, status="inconclusive")],
        change_reason="The calibration assignment is confounded.",
    )
    assert revised["status"] == "success"
    assert research_state_reader.read_for_state(owner)["hypotheses"][:4] == ORIGINAL
    blocked = manuscript_evidence.before_manuscript(owner, dict(PAPER))
    assert blocked["child_started"] is False
    assert research_claims.NO_SUPPORT in blocked["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_before_review", [False, True])
async def test_same_bytes_in_a_new_artifact_revision_need_reassessment(
    owner, monkeypatch, replace_before_review
):
    analyst = await setup(owner, extend=False)
    data = _run(owner, "experiment")

    def save():
        saved = data.save_artifact("clean_results", "matched", "Calibrated signs: +1 -1")
        return {**data.read_artifact(saved["id"]), "id": saved["id"]}

    observed = save()
    judgment = await _update_research_state(
        analyst,
        verdict="continue",
        hypotheses=[*ORIGINAL, dict(Q5, evidence=[observed["id"]])],
        change_reason="The diagnostic comparison isolates an offset.",
    )
    assert judgment["status"] == "success"
    if replace_before_review:
        new = save()
    _, meta = await review(owner, monkeypatch, CASE, artifact_id=observed["id"])
    if replace_before_review:
        assert meta["article_hold"]
    else:
        assert not meta.get("article_hold")
        assert manuscript_evidence.before_manuscript(owner, dict(PAPER)) is None
        new = save()
    assert new["version"] > observed["version"]
    assert new["content_hash"] == observed["content_hash"]
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))["child_started"] is False
