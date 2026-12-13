"""Native ledger, submission and review fixtures. No remote model or journal services."""

import asyncio

import pytest

from core.ledger import workspace_store
from core.research_intake import record_human_input
from core.science_evidence import collect_science_evidence
from core.state import State
from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
from nodes.writing.tests.test_author_delivery import _native_reviewer, _rendered
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tools import w_deliver, w_referee
from nodes.writing.work_owner import accept_owner


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    author = _bound_author(tmp_path)
    author.session_id = "research"
    common = dict(
        project_id=author.project_id,
        session_id=author.session_id,
        project_worktree=author.project_worktree,
    )
    coordinator = State.new("_orchestrator", tmp_path / "runs", **common)
    analysis = State.new("analysis", tmp_path / "runs", **common)
    return coordinator, author, analysis


def _write(author, monkeypatch, *, data=True, review=True, focused=False, **review_args):
    table = author.project_worktree / "paper" / "analysis" / "results.csv"
    if data:
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text("condition,difference\ntreatment,0\n", encoding="utf-8")
    _rendered(author)
    if review:
        _native_reviewer(author, monkeypatch, **review_args)
        scope = {"scope": "focused", "focus": "Check the abstract only."} if focused else {}
        opinion = asyncio.run(w_referee._referee_review(author, **scope))
        assert opinion["status"] == "success", opinion
    result = asyncio.run(w_deliver._submit_manuscript(author))
    assert result["status"] == "success", result
    return result["artifact"]["id"], table


def test_current_native_submission_with_null_outcome_and_low_score(project, monkeypatch):
    state, author, _ = project
    aid, _ = _write(author, monkeypatch, score=1)
    facts = collect_science_evidence(state)
    assert facts["ready"] and not facts["gaps"], facts
    assert facts["manuscript_id"] == aid
    assert facts["review_id"] == "review_critique__fixture_review"
    assert facts["binding"] and facts["fingerprint"] and facts["plan"] == {}
    assert len(facts["summary"]) <= 6000
    for label in (
        aid,
        "main.tex",
        "manuscript.pdf",
        "results.csv",
        "treatment,0",
        facts["review_id"],
    ):
        assert label in facts["summary"]
    assert collect_science_evidence(state, manuscript_id=aid) == facts


def test_goal_follows_actual_plan_revision_and_finishes_with_registered_paper(
    project, monkeypatch, tmp_path
):
    from core.science_goal import ScienceGoal
    from tests.test_platform_runtime import _FakeLLM
    from tests.test_science_goal import BRIEF, READY, START, policy, reply

    state, author, analysis = project
    analysis.save_artifact("research_plan", "main", "Compare conditions")
    llm = _FakeLLM([reply(START)])
    goal = ScienceGoal(state, llm, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    asyncio.run(goal.prepare(BRIEF))
    analysis.save_artifact("clean_results", "paired", "sample 1 effect 0")
    llm.responses.append(reply(dict(
        decision="revise_plan", plan="Compare paired samples against a control",
        reason="The observed difference is zero", evidence="paired, sample 1",
        next_step="Check the control and write up the null finding",
    )))
    assert asyncio.run(goal.next_action("No difference")).kind == "prompt"
    analysis.save_artifact(
        "research_plan", "main", goal.data["plan"],
        plan_change={"kind": "design", "reason": "Add a control"},
    )
    aid, _ = _write(author, monkeypatch, score=1)
    llm.responses.append(reply(dict(READY, manuscript_id=aid)))
    assert asyncio.run(goal.next_action("Full manuscript delivered")).kind == "stop"
    assert goal.data["status"] == "completed"
    assert goal.data["history"][-1]["formal_plan"]["version"] == 2
    assert goal.data["review_id"] == "review_critique__fixture_review"


def test_explicit_manuscript_never_falls_back_to_a_different_session_or_id(project, monkeypatch):
    state, author, _ = project
    aid, _ = _write(author, monkeypatch)
    assert not collect_science_evidence(state, manuscript_id="manuscript__old")["ready"]
    state.session_id = "next"
    assert not collect_science_evidence(state)["manuscript_id"]
    assert collect_science_evidence(state, manuscript_id=aid)["ready"]


def test_source_only_is_not_a_reviewable_submission(project):
    state, author, _ = project
    _rendered(author)
    saved = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    assert saved["status"] == "success", saved
    facts = collect_science_evidence(state)
    assert not facts["ready"] and "PDF" in " ".join(facts["gaps"])


def test_focused_edit_does_not_certify_an_entire_paper(project, monkeypatch):
    state, author, _ = project
    author.project_root = author.project_worktree
    record_human_input(author, "Only edit the axis labels.")
    accept_owner(author, {"writing_work": {"scope": "focused_edit"}})
    _write(author, monkeypatch)
    facts = collect_science_evidence(state)
    assert not facts["ready"] and "完整科研论文" in facts["summary"], facts


@pytest.mark.parametrize("damage", ["review", "data", "source", "pdf", "working"])
def test_freshness_rechecked_from_current_disk_bytes(project, monkeypatch, damage):
    state, author, _ = project
    aid, table = _write(author, monkeypatch)
    facts = collect_science_evidence(state)
    assert facts["ready"]
    meta = state.read_artifact(aid)["metadata"]
    store = workspace_store(state.project_worktree)
    target = {
        "data": table,
        "review": store.abs_path(store.head(facts["review_id"])),
        "source": state.project_worktree / meta["source_path"],
        "pdf": state.project_worktree / meta["pdf_path"],
        "working": state.project_worktree / "paper/manuscript/sections/abstract.tex",
    }[damage]
    target.write_text("substituted", encoding="utf-8")
    changed = collect_science_evidence(state)
    assert not changed["ready"] and changed["gaps"], changed


@pytest.mark.parametrize(
    ("options", "gap"),
    [
        ({"data": False}, "研究依据"),
        ({"review": False}, "独审"),
        ({"focused": True}, "整稿独审未完成"),
        ({"concern": "major"}, "重大异议"),
        ({"unverified": ["No source for measured effect"]}, "未核验"),
    ],
)
def test_scores_and_self_reports_cannot_replace_evidence(project, monkeypatch, options, gap):
    state, author, _ = project
    _write(author, monkeypatch, score=5, **options)
    (state.project_worktree / "paper/referee_report.json").write_text('{"verdict":"approve"}')
    facts = collect_science_evidence(state)
    assert not facts["ready"] and gap in facts["summary"], facts
    if options.get("concern"):
        assert "Unsupported claim" in facts["summary"]


def test_old_review_cannot_sign_off_on_new_submission(project, monkeypatch):
    state, author, _ = project
    aid, _ = _write(author, monkeypatch)
    assert collect_science_evidence(state)["ready"]
    abstract = author.project_worktree / "paper/manuscript/sections/abstract.tex"
    abstract.write_text("Revised conclusion.", encoding="utf-8")
    _rendered(author)
    saved = asyncio.run(w_deliver._submit_manuscript(author))
    assert saved["status"] == "success" and saved["artifact"]["id"] == aid
    facts = collect_science_evidence(state, manuscript_id=aid)
    assert not facts["ready"] and not facts["review_id"], facts


def test_plan_versions_and_repeated_prose_are_not_research_progress(project):
    state, _, analysis = project
    initial = collect_science_evidence(state)
    analysis.save_artifact("research_plan", "main", "Compare A and B")
    revision = analysis.save_artifact(
        "research_plan",
        "main",
        "Compare A, B and C",
        plan_change={"kind": "design", "reason": "Add a control"},
    )
    analysis.save_artifact("analysis_report", "claims", "Ready for publication")
    analysis.save_artifact("tool_output_log", "wrapper", "A new run has started")
    revised = collect_science_evidence(state)
    assert initial["fingerprint"] == revised["fingerprint"]
    assert revised["plan"]["version"] == 2 and revised["plan"]["kind"] == "design"
    assert revised["plan"]["content_hash"] == revision["content_hash"]
    first = analysis.save_artifact("clean_results", "trial", "sample 1 effect 0")
    observed = collect_science_evidence(state)
    assert observed["fingerprint"] != initial["fingerprint"] and first["id"] in observed["summary"]
    analysis.save_artifact("clean_results", "duplicate", " sample  1 effect 0\n")
    assert collect_science_evidence(state)["fingerprint"] == observed["fingerprint"]
    analysis.save_artifact("clean_results", "trial2", "sample 2 effect -3")
    assert collect_science_evidence(state)["fingerprint"] != observed["fingerprint"]


def test_newest_plan_by_creation_time_wins_across_ids(project):
    state, _, analysis = project
    first = analysis.save_artifact("research_plan", "first", "Initial design")
    second = analysis.save_artifact("research_plan", "second", "Alternative design")
    assert collect_science_evidence(state)["plan"]["artifact_id"] == second["id"]
    revised = analysis.save_artifact("research_plan", "first", "Adopt a different control")
    facts = collect_science_evidence(state)
    assert facts["plan"]["artifact_id"] == first["id"]
    assert facts["plan"]["version"] == revised["version"] == 2
    assert second["id"] not in facts["summary"]
    (state.project_worktree / revised["path"]).write_text("unregistered edit")
    facts = collect_science_evidence(state)
    assert not facts["plan"] and "正式研究计划无法核验" in facts["summary"]


def test_analysis_observations_require_live_content_and_exclude_goal_files(project):
    state, _, analysis = project
    initial = collect_science_evidence(state)
    log = state.project_worktree / "science_goal.json"
    log.write_text('{"round": 5}')
    data = state.project_worktree / "observations.csv"
    data.write_text("test,delta\na,-2\n")
    for source in (log, data):
        result = asyncio.run(
            _report_scientific_assessment(
                analysis, finding="Negative effect", evidence_paths=[str(source)]
            )
        )
        assert result["status"] == "success", result
        current = collect_science_evidence(state)
        assert (current["fingerprint"] == initial["fingerprint"]) == (source == log)
    assert "observations.csv" in current["summary"] and "Negative effect" in current["summary"]
    data.write_text("test,delta\na,0\n")
    assert collect_science_evidence(state)["fingerprint"] == initial["fingerprint"]
