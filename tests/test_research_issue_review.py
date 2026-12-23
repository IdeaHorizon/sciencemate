"""Issue-specific evidence survives unrelated work, but never conflicting evidence."""

import json

import pytest

from core import continuous_research, issue_review, manuscript_evidence, research_issues
from core.agent_loop import run_loop
from core.conversation_store import restore_snapshot, state_snapshot
from core.llm import LLMMessage
from core.loader import load_harness
from core.research_intake import record_human_input
from core.study_feedback import available_goal_digest
from nodes.analysis.tools.research_state import _update_research_state
from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
from nodes.writing.tests.test_complete_work_owner_loop import response
from tests import test_research_followup as followup
from tests.test_manuscript_evidence import PAPER, attempt
from tests.test_research_followup import LEAD, QUESTION
from tests.test_study_feedback import _run

owner = followup.owner
project = followup.project

CLAIM = "The boundary term cancels."
CASE = dict(
    claim=CLAIM,
    supported_question_ids=["H2"],
    contribution="A cancellation criterion.",
    critical_tests="Boundary integral.",
    remaining_limits="Only smooth kernels.",
)
PROOF = "proof.txt"
H2 = dict(id="H2", status="supported", proposition=CLAIM, evidence=[PROOF])


async def setup_issues(owner):
    owner.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True)
    analysis = _run(owner, "analysis")
    analysis.hook_state["continuous_research_context"] = True
    (owner.project_worktree / PROOF).write_text("Boundary contribution is zero by odd symmetry.")
    result = await _update_research_state(
        analysis,
        verdict="continue",
        hypotheses=[H2],
        issue_updates=[
            dict(
                id="primary",
                claim=CLAIM,
                question="What happens at the boundary?",
                role="critical",
                question_id="H2",
            ),
            dict(
                id="auxiliary",
                claim=CLAIM,
                question="Can we generalize to the half line?",
                role="open",
                question_id="H2",
            ),
        ],
    )
    assert result["status"] == "success", result
    return analysis


def issue_status(owner):
    return issue_review.statuses(owner, research_issues.current(owner)["issues"])


def judgment(action="addressed", key="primary"):
    return dict(
        issue_id=key,
        disposition=action,
        basis="The integral is odd on this interval.",
        evidence_refs=[PROOF],
    )


def payload(*reviews, case=CASE, **options):
    return (
        dict(
            assessment="Tested the boundary by symmetry.",
            evidence_paths=[PROOF],
            disposition="retain",
            basis="existing_evidence",
            direction_choice=dict(LEAD, action="continue"),
            manuscript_case=case,
            issue_reviews=list(reviews),
        )
        | options
    )


async def submit(owner, options, *, epoch=None):
    child = _run(owner, "analysis")
    child.parent_dispatch_id = "d-" + child.run_id
    child.parent_run_id = owner.run_id
    child.hook_state["continuous_research_context"] = True
    saved = await _report_scientific_assessment(child, **options)
    assert saved["status"] == "success", saved
    record = child.read_artifact(saved["id"])
    result = dict(
        child_status="completed",
        child_run_id=child.run_id,
        returned_assessment=dict(
            artifact_id=saved["id"], version=record["version"], content_hash=record["content_hash"]
        ),
    )
    goal = available_goal_digest(owner)
    launch = dict(
        dispatch_id=child.parent_dispatch_id,
        study_goal_digest=goal,
        issue_review_epoch=owner.hook_state.get("_issue_review_epoch", 0)
        if epoch is None
        else epoch,
    )
    if options.get("manuscript_case"):
        launch["manuscript_evidence"] = []
    issue_review.note_assessment(owner, launch, result)
    manuscript_evidence.record_review(owner, launch, result, goal)
    return launch, result


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["primary", "auxiliary"])
async def test_whole_draft_needs_exact_issue_even_after_successful_later_derivation(
    owner, monkeypatch, key
):
    await setup_issues(owner)
    attempt(owner)
    attempt(owner, status="completed")

    class Analyst:
        model = "scripted"
        reported = False

        async def chat(self, messages, **kwargs):
            if not self.reported:
                self.reported = True
                return response("report_scientific_assessment", payload(judgment(key=key)))
            return response(text=CLAIM)

    class Coordinator:
        called = False

        async def chat(self, messages, **kwargs):
            if not self.called:
                self.called = True
                return response(
                    "run_node",
                    {"node_type": "analysis", "node_inputs": {"reconsider_direction": True}},
                    call_id="review",
                )
            return response(text=CLAIM)

    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kw: Analyst())
    result = await run_loop(
        load_harness("_orchestrator"),
        owner,
        [LLMMessage(role="user", content=QUESTION)],
        Coordinator(),
    )
    report = result.tool_calls[0]["result"]["returned_assessment"]
    assert "primary" in owner.read_artifact(report["artifact_id"])["metadata"]["question"]
    assert issue_status(owner)[key] == "addressed"
    draft = dict(PAPER)
    hold = manuscript_evidence.before_manuscript(owner, draft)
    if key == "auxiliary":
        assert [g["issue_id"] for g in hold["issue_gaps"]] == ["primary"]
    else:
        assert not hold
        assert draft["scientific_assessment_refs"][0]["artifact_id"] == report["artifact_id"]


@pytest.mark.asyncio
async def test_inline_theory_can_support_an_article_until_evidence_changes(owner):
    await setup_issues(owner)
    _, reviewed = await submit(owner, payload(judgment(), case=None))
    assert issue_status(owner) == {"primary": "addressed", "auxiliary": "open"}
    await submit(owner, payload())
    draft = dict(PAPER)
    assert not manuscript_evidence.before_manuscript(owner, draft)
    assert reviewed["returned_assessment"] in draft["scientific_assessment_refs"]
    (owner.project_worktree / PROOF).write_text("The calculation needs correction.")
    assert issue_status(owner)["primary"] == "stale"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))["child_started"] is False


@pytest.mark.asyncio
async def test_exclusion_applies_only_to_revised_claim_and_current_opinion(owner):
    await setup_issues(owner)
    narrower = dict(CASE, claim="A finite grid gives a bounded integral.")
    exclusion = dict(
        issue_id="primary",
        disposition="irrelevant",
        basis="The new claim is restricted to finite grids.",
    )
    await submit(owner, payload(exclusion, case=narrower))
    assert not manuscript_evidence.before_manuscript(owner, dict(PAPER))
    assert issue_status(owner)["primary"] == "open"
    await submit(owner, payload())
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))
    await submit(owner, payload(exclusion, case=narrower))
    await submit(owner, payload(judgment("challenged"), case=None))
    assert issue_status(owner)["primary"] == "challenged"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))
    await submit(owner, payload(exclusion, case=narrower), epoch=0)
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))
    await submit(owner, payload(exclusion, case=narrower))
    assert not manuscript_evidence.before_manuscript(owner, dict(PAPER))


@pytest.mark.asyncio
async def test_late_positive_review_cannot_erase_a_new_contradiction(owner):
    await setup_issues(owner)
    first = await submit(owner, payload(judgment("challenged"), case=None))
    issue_review.note_assessment(owner, *first)
    assert owner.hook_state["_issue_review_epoch"] == 1
    await submit(owner, payload(judgment()), epoch=0)
    assert issue_status(owner)["primary"] == "stale"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))
    await submit(owner, payload(judgment()))
    assert not manuscript_evidence.before_manuscript(owner, dict(PAPER))
    record_human_input(owner, "Look at a different experiment.")
    assert issue_status(owner)["primary"] == "open"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))


@pytest.mark.asyncio
async def test_review_survives_checkpoint_and_non_scientific_changes(owner):
    analysis = await setup_issues(owner)
    await submit(owner, payload(judgment()))
    saved = json.loads(json.dumps(state_snapshot(owner)))
    owner.hook_state.clear()
    restore_snapshot(owner, saved)
    result = await _update_research_state(
        analysis,
        verdict="continue",
        change_reason="Record a promising boundary.",
        direction_updates=[dict(id="boundary", question="Compare two domains.")],
    )
    assert result["status"] == "success"
    assert not manuscript_evidence.before_manuscript(owner, dict(PAPER))
    result = await _update_research_state(
        analysis,
        verdict="continue",
        change_reason="The boundary breaks symmetry.",
        hypotheses=[dict(H2, limitations=["Counterexample on unbounded domains."])],
    )
    assert result["status"] == "success"
    assert issue_status(owner)["primary"] == "stale"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))


@pytest.mark.asyncio
async def test_invalid_unbound_or_provisional_issues_cannot_release_a_draft(owner):
    analysis = await setup_issues(owner)
    for row in [
        dict(judgment(), issue_id="nonexistent"),
        dict(judgment(), evidence_refs=[]),
        dict(judgment(), evidence_refs=["unreported.txt"]),
        dict(judgment(), basis=" "),
        dict(judgment(), dispatch_id="fake"),
        judgment("irrelevant"),
    ]:
        result = await _report_scientific_assessment(analysis, **payload(row))
        assert result["status"] == "error", result
    await submit(owner, payload(judgment(), provisional=True))
    assert issue_status(owner)["primary"] == "open"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))
    owner.hook_state["autonomy_mode"] = "unattended"
    assert not manuscript_evidence.before_manuscript(owner, dict(PAPER))


@pytest.mark.asyncio
async def test_direct_artifact_needs_current_original_bytes_and_cannot_be_a_plan(owner):
    analysis = await setup_issues(owner)
    plan = analysis.save_artifact("research_plan", "expand", "One day we will check the boundary.")
    attempt_data = payload(
        dict(judgment(), evidence_refs=[plan["id"]]), artifact_ids=[plan["id"]], case=None
    )
    result = await _report_scientific_assessment(analysis, **attempt_data)
    assert result["status"] == "error"
    proof = _run(owner, "derivation").save_artifact(
        "derivation_log", "lemma", "The projected integral over a symmetric interval vanishes."
    )
    await submit(
        owner,
        payload(
            dict(judgment(), evidence_refs=[proof["id"]]), artifact_ids=[proof["id"]], case=None
        ),
    )
    assert issue_status(owner)["primary"] == "addressed"
    await submit(owner, payload())
    assert not manuscript_evidence.before_manuscript(owner, dict(PAPER))
    _run(owner, "derivation").save_artifact("derivation_log", "lemma", "Correction.")
    assert issue_status(owner)["primary"] == "stale"
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))
