"""Pinned decisions, actual child outputs and corrections. No network or inference."""

import json

import pytest

from core import continuous_research, research_decisions, research_iteration, study_feedback
from core.research_intake import record_human_input
from core.research_learning import Notebook
from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
from shared.lib.study_comparison import bind_comparison, record_return
from tests import test_research_followup as followup
from tests.test_continuity_memory import read, write
from tests.test_study_feedback import _run

owner = followup.owner
project = followup.project
COURSE = dict(
    followup.LEAD,
    prediction="The gap should narrow.",
    stop_if="Stop if there are no active interventions.",
    reopen_if="Reopen when both interventions are observed.",
)


async def propose(owner, course=COURSE, **fields):
    author = _run(owner, "analysis")
    result = await _report_scientific_assessment(
        author, "Check matched endpoints.", direction_choice=course, **fields
    )
    assert result["status"] == "success", result
    item = author.read_artifact(result["id"])
    pin = dict(artifact_id=result["id"], version=item["version"], content_hash=item["content_hash"])
    report = dict(pin, direction_choice=item["metadata"]["direction_choice"])
    if fields.get("provisional"):
        report["author_declared_provisional"] = True
    research_iteration.note_delivery(
        owner,
        dict(child_status="completed", returned_assessment=report),
        study_feedback.available_goal_digest(owner),
    )
    return author, pin


def reserve(owner, source, *, dispatch="test", **fields):
    design = bind_comparison(
        owner,
        dict(
            source=source,
            decision_rule="Compare final utility.",
            scope_limit="Same controls only.",
            **fields,
        ),
    )
    study_feedback.reserve_dispatch(owner, {"node_type": "experiment"}, dispatch, diagnostic=design)
    return design


def returned(owner, design, *, dispatch="test", status="completed", empty=False):
    child = _run(owner, "experiment")
    if not empty:
        child.save_artifact("clean_results", dispatch, "Gap widened.")
    summary = dict(
        run_id=child.run_id, status=status, artifacts=child.list_artifacts(own_only=True)
    )
    record_return(
        owner, "experiment", dict(study_comparison=design), summary, dispatch, {"clean_results"}
    )
    return child


async def assess(owner, key, *, dispatch="test", outcome="contradicted", **kwargs):
    return await _report_scientific_assessment(
        _run(owner, "analysis"),
        "The prediction was tested.",
        study_dispatch_id=dispatch,
        direction_reviews=[
            dict(
                decision_id=key,
                dispatch_id=dispatch,
                outcome=outcome,
                reason="The recorded contrast increased.",
            )
        ],
        **kwargs,
    )


@pytest.mark.asyncio
async def test_end_to_end_prediction_correction_and_memory(owner):
    owner.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True)
    _, source = await propose(owner)
    (idea,) = research_decisions.snapshot(owner)
    assert idea["status"] == "unresolved" and idea["source"] == source
    key = idea["decision_id"]
    first = await write(owner, decision_id=key)
    assert first["status"] == "success", first
    assert (await read(owner, "project"))["effective"]
    design = reserve(owner, source)
    assert research_decisions.snapshot(owner)[0]["status"] == "pending"
    returned(owner, design)
    assert research_decisions.snapshot(owner)[0]["status"] == "awaiting_analysis"
    pending = study_feedback.pending_study_context(_run(owner, "analysis"))
    assert key in pending and COURSE["prediction"] in pending
    assert (await read(owner, "project"))["stale"] == "direction_review_required"
    assert (await assess(owner, "c" * 64))["status"] == "error"
    result = await assess(owner, key)
    assert result["status"] == "success", result
    (item,) = research_decisions.snapshot(owner)
    assert item["prediction"] == COURSE["prediction"] and item["status"] == "assessed"
    assert item["checks"][0]["review"]["outcome"] == "contradicted"
    assert item["checks"][0]["evidence_use"] == "diagnostic"
    prompt = str(research_iteration.snapshot(owner, study_feedback.available_goal_digest(owner))[0])
    assert key in prompt and "contradicted" in prompt
    assert (await write(owner, decision_id=key, expected_revision=1))["status"] == "success"
    assert (await assess(owner, key, outcome="unresolved"))["status"] == "success"
    revised = research_decisions.snapshot(owner)[0]
    assert revised["prediction"] == COURSE["prediction"]
    assert revised["checks"][0]["review"]["outcome"] == "unresolved"
    assert revised["checks"][0]["corrections"] == 1
    assert "decision" not in (await read(owner, "project"))
    assert Notebook(owner).stats()["settled_forecasts"] == 0


@pytest.mark.asyncio
async def test_multiple_sources_and_dispatches_do_not_assign_credit_by_topic(owner):
    _, source = await propose(owner)
    _, second = await propose(owner, dict(COURSE, prediction="The gap will be stable."))
    design = reserve(owner, source, direction_refs=[second])
    returned(owner, design)
    one, two = research_decisions.snapshot(owner)
    assert one["source"] == source and two["source"] == second
    assert one["decision_id"] != two["decision_id"]
    assert (await assess(owner, one["decision_id"]))["status"] == "success"
    first, second_view = research_decisions.snapshot(owner)
    assert first["checks"][0]["review"]["outcome"] == "contradicted"
    assert second_view["checks"][0]["review"] is None
    new = reserve(owner, second, dispatch="repeat")
    returned(owner, new, dispatch="repeat")
    updated = research_decisions.snapshot(owner, decision_id=two["decision_id"])[0]
    assert updated["check_count"] == 2
    assert (await assess(owner, one["decision_id"], dispatch="repeat"))["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["returned_artifact", "report", "premise", "evidence"])
async def test_changed_dependency_suppresses_previous_reason(owner, change):
    owner.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True)
    file = owner.project_worktree / "indicators.txt"
    file.write_text("baseline")
    ref = dict(path="indicators.txt", start_line=1, end_line=1)
    course = dict(COURSE)
    if change == "premise":
        course.update(decisive_premise=dict(source=ref, interpretation="Equal", if_wrong="Rerun"))
    author, source = await propose(
        owner, course, evidence_paths=["indicators.txt"] if change == "evidence" else []
    )
    child = returned(owner, reserve(owner, source))
    item = research_decisions.snapshot(owner)[0]
    key = item["decision_id"]
    assert (await assess(owner, key))["status"] == "success"
    assert (await write(owner, decision_id=key))["status"] == "success"
    if change == "returned_artifact":
        child.save_artifact("clean_results", "test", "Changed.")
    elif change == "report":
        await _report_scientific_assessment(
            author, "Check matched endpoints.", direction_choice=followup.LEAD
        )
    else:
        file.write_text("new definition")
    item = research_decisions.snapshot(owner)[0]
    assert item["status"] == "review_required" and "prediction" not in item
    assert not (await read(owner, "project"))["effective"]
    prompt = str(research_iteration.snapshot(owner, study_feedback.available_goal_digest(owner))[0])
    assert COURSE["prediction"] not in prompt and COURSE["selected_course"] not in prompt


@pytest.mark.asyncio
async def test_no_credit_for_posthoc_or_failed_and_unforecast_checks(owner):
    _, ref = await propose(owner, provisional=True)
    assert not research_decisions.snapshot(owner)
    with pytest.raises(ValueError, match="non-provisional"):
        reserve(owner, ref, direction_refs=[ref])
    _, source = await propose(owner, followup.LEAD)
    returned(owner, reserve(owner, source))
    key = research_decisions.snapshot(owner)[0]["decision_id"]
    assert (await assess(owner, key))["status"] == "error"
    assert (await assess(owner, key, outcome="unresolved"))["status"] == "success"
    assert not research_decisions.freeze(
        owner, diagnostic=dict(source=source, inferred_after_return=True)
    )
    second = reserve(owner, source, dispatch="failed")
    returned(owner, second, dispatch="failed", empty=True, status="blocked")
    assert research_decisions.snapshot(owner)[0]["status"] == "unresolved"
    assert (await assess(owner, key, dispatch="failed"))["status"] == "error"


@pytest.mark.asyncio
async def test_goal_identity_and_partial_index_failure(owner, monkeypatch):
    with monkeypatch.context() as m:

        def unavailable(*args, **kw):
            raise OSError("index not available")

        m.setattr(Notebook, "_append", unavailable)
        _, source = await propose(owner)
    returned(owner, reserve(owner, source))
    key = research_decisions.snapshot(owner)[0]["decision_id"]
    owner.actor_id = "other"
    assert not research_decisions.snapshot(owner)
    owner.actor_id = None
    assert research_decisions.dependency(owner, key)
    record_human_input(owner, "Use a different research question.")
    assert not research_decisions.snapshot(owner)
    assert not research_decisions.dependency(owner, key)


@pytest.mark.asyncio
async def test_actual_default_coordinator_return_is_indexed(owner, monkeypatch):
    await followup.review(owner, monkeypatch)
    (entry,) = research_decisions.snapshot(owner)
    assert entry["selected_course"] == followup.LEAD["selected_course"]
    with Notebook(owner, read_only=True).transaction() as db:
        (row,) = db.execute("SELECT body FROM events WHERE kind LIKE 'science_direction:%'")
        assert json.loads(row["body"])["source"] == entry["source"]
        assert "calibration" not in row["body"]


@pytest.mark.asyncio
async def test_formal_assignment_uses_exact_proposal_recorded_before_dispatch(project, monkeypatch):
    from core import formal_study
    from nodes.experiment.tools import run_bootstrap
    from tests.test_study_feedback import _observe, _return, _study

    parent = project[0]
    parent.session_id = "same-session"
    record_human_input(parent, followup.QUESTION)
    owner, child, tasks = await _study(project, start=False)
    _, source = await propose(owner)
    binding = formal_study.formal_binding(owner, tasks["gate"])
    selection = dict(
        proposal=binding["proposal"],
        key=binding["task"]["key"],
        test_id=binding["test_id"],
        questions=list(binding["task"]["question_ids"]),
    )
    plan = dict(step="test", source=source, tests=[dict(selection, test_id="different")])
    monkeypatch.setattr(continuous_research, "current_replan", lambda state: plan)
    assert not research_decisions.freeze(owner, binding=binding)
    plan.update(tests=[selection])
    study_feedback.reserve_dispatch(owner, tasks["gate"], "d-1")
    plan.clear()
    await run_bootstrap.establish(child)
    assert _observe(child, 0, 400)["conformance"] == "passed"
    receipt = _return(owner, child)
    assert receipt["comparison"]["source"] != source
    (item,) = research_decisions.snapshot(owner)
    assert item["checks"][0]["dispatch_id"] == "d-1"
    # A passing measurement is not a judgment about the direction.
    assert item["status"] == "awaiting_analysis"
    result = await assess(owner, item["decision_id"], dispatch="d-1", study_action="exploratory")
    assert result["status"] == "success", result
    assert research_decisions.snapshot(owner)[0]["checks"][0]["review"]["outcome"] == "contradicted"


@pytest.mark.asyncio
async def test_same_turn_context_rechecks_raw_source_only_on_change(owner, monkeypatch):
    from tests.test_research_iteration import show

    owner.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True)
    file = owner.project_worktree / "indicators.txt"
    file.write_text("from native source")
    await propose(owner, evidence_paths=["indicators.txt"])
    messages = []
    assert COURSE["prediction"] in show(owner, messages)
    with monkeypatch.context() as m:
        m.setattr(research_decisions, "snapshot", lambda *_args, **_kw: pytest.fail("re-read"))
        assert COURSE["prediction"] in show(owner, messages, first=False)
    file.write_text("changed definition")
    revised = show(owner, messages, first=False)
    assert "需复核" in revised and COURSE["prediction"] not in revised


@pytest.mark.asyncio
async def test_read_only_and_background_preference(owner):
    from core import continuity_memory
    from core.side_effect_contract import declare_read_only

    owner.background_curation = True
    continuity_memory.finish_run(owner, "completed")
    assert any(row["kind"] == "run" for row in continuity_memory.episodes(owner)["items"])
    declare_read_only(owner, "Inspection only.")
    await propose(owner)
    assert not research_decisions.snapshot(owner)


@pytest.mark.asyncio
async def test_inspected_influence_requires_delivery_and_live_version(owner):
    from core.knowledge_delivery import acknowledge
    from core.llm import LLMMessage
    from core.science_actions import execute
    from core.science_graph import Graph
    from nodes.analysis.tools.scientific_assessment import _direction_choice

    state = _run(owner, "analysis")
    graph = Graph(state)
    node = graph.record(
        dict(kind="method", title="Audit paired units", statement="Compare by sample.")
    )
    key = node["id"]
    item = dict(science_id=key, response="modified", reason="Check matching before measuring.")
    proposal = dict(COURSE, history_use=item)
    result = execute(state, "inspect", dict(id=key))
    assert result["status"] == "success"

    def accept(payload):
        message = LLMMessage(
            "tool", json.dumps(payload), name="research_learning", tool_call_id="call"
        )
        acknowledge(state, [message], turn=4, request_digest="accepted")

    # No click-through credit for an issued tool, a truncated page or an old exchange.
    accept(dict(result, view=dict(node=dict(id=key))))
    with pytest.raises(ValueError, match="Inspect"):
        _direction_choice(state, proposal)
    accept(result)
    answer = await _report_scientific_assessment(
        state, "Review the pairing.", direction_choice=proposal
    )
    assert answer["status"] == "success", answer
    item = state.read_artifact(answer["id"])
    metadata = item["metadata"]
    use = metadata["direction_choice"]["history_use"]
    assert use["request_digest"] == "accepted" and use["turn"] == 4
    pin = dict(artifact_id=answer["id"], version=item["version"], content_hash=item["content_hash"])
    research_iteration.note_delivery(
        owner,
        dict(
            child_status="completed",
            returned_assessment=dict(pin, direction_choice=metadata["direction_choice"]),
        ),
        study_feedback.available_goal_digest(owner),
    )
    (decision,) = research_decisions.snapshot(owner)
    assert decision["history_use"] == use
    graph.withdraw(key, expected_digest=node["digest"])
    with pytest.raises(ValueError, match="Inspect"):
        _direction_choice(state, proposal)
    (after,) = research_decisions.snapshot(owner)
    assert after["status"] == "review_required" and "history_use" not in after
    assert research_decisions.dependency(owner, decision["decision_id"]) is None


@pytest.mark.asyncio
async def test_science_inspection_in_the_request_used_by_analysis(owner):
    from core import agent_loop
    from core.context_engine import build_messages
    from core.harness import NodeHarness, SummarizerConfig
    from core.science_graph import Graph
    from nodes.analysis.tools.scientific_assessment import _direction_choice
    from nodes.writing.tests.test_complete_work_owner_loop import response
    from tests.test_decision_context import journal

    state = _run(owner, "analysis")
    graph = Graph(state)
    node = graph.record(
        dict(kind="method", title="Calibration", statement="Compare by paired sample.")
    )
    key = node["id"]
    harness = NodeHarness(
        "analysis",
        tools=["research_learning"],
        max_turns=3,
        summarizer=SummarizerConfig(enabled=False),
    )
    messages = build_messages(harness, state, {})
    seen = []

    class Analyst:
        async def chat(self, messages, **kwargs):
            seen.append(messages.copy())
            if len(seen) == 1:
                return response(
                    "research_learning", dict(operation="inspect", science=dict(id=key))
                )
            return response(text="Check the calibration locally.")

    out = await agent_loop.run_loop(harness, state, messages, Analyst())
    assert out.status == "completed"
    (event,) = journal(state, "science_input_delivered")
    assert event["request_digest"] == agent_loop.digest_messages(seen[1])[1]
    use = dict(science_id=key, response="rejected", reason="The pairing is inapplicable.")
    assert (
        _direction_choice(state, dict(COURSE, history_use=use))["history_use"]["response"]
        == "rejected"
    )
