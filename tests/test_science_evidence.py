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


def test_report_identifies_unchecked_claims_separately_from_reviewer_limits(project, monkeypatch):
    state, author, _ = project
    _write(author, monkeypatch, claims=False, unverified=["No page images available"])
    facts = collect_science_evidence(state)
    assert not facts["ready"] and facts["review"]["verdict"] == "approve"
    gaps = " ".join(facts["gaps"])
    assert "final_claim_targets" in gaps and "unverified_checks" in gaps
    assert "送审快照 manuscript__" in gaps
    assert "unbound_observations" not in gaps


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


@pytest.mark.parametrize("damage", ["none", "after", "before", "stale", "unrelated", "amendment"])
def test_actual_author_return_carries_only_the_verified_current_paper(project, monkeypatch, damage):
    import json
    from core.study_feedback import available_goal_digest
    from shared.tools.run_node import _child_delivery_view, _compact_run_node_result
    from tests.test_science_goal import legacy_worker, policy

    state, author, analysis = project
    record_human_input(state, "Revise the complete manuscript.")
    analysis.save_artifact("research_plan", "main", "Compare conditions")
    analysis.save_artifact("research_plan", "main", "Compare paired samples against a control",
                           plan_change={"kind": "design", "reason": "Add a control"})
    aid, table = _write(author, monkeypatch, score=1)
    papers = [r for r in author.list_artifacts(own_only=True) if r["id"] == aid]
    assert len(papers) == 1
    summary = {"run_id": author.run_id, "state_dir": str(author.root), "artifacts": papers}
    if damage == "before":
        table.write_text("changed")
    elif damage == "stale":
        papers[0]["version"] -= 1
    elif damage == "unrelated":
        state.session_id = "other"
    items, _ = _child_delivery_view(state, summary, [])
    reports = [row["manuscript_evidence"] for row in items if row.get("manuscript_evidence")]
    if damage in {"stale", "unrelated"}:
        assert not reports
        return
    report, = reports
    assert report["manuscript"]["artifact_id"] == aid
    assert report["plan"]["version"] == 2
    assert report["checks_complete"] == (damage != "before")
    payload = {"current_delivery": {"manuscript_evidence": reports}}
    compact = json.loads(_compact_run_node_result(json.dumps(payload)).split("\n", 1)[1])
    assert compact["current_delivery"] == payload["current_delivery"]
    if damage == "before":
        assert report["gaps"]
        return
    assert report["review"]["scope"] == "full"
    assert report["review"]["artifact_id"] == "review_critique__fixture_review"
    goal = legacy_worker(state, state.root.parent)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    from core import research_followup
    research_followup.consider(state, {"child_node_type": "writing", "child_run_id": "first"}, {"edit_target": "main.tex"})
    assert not research_followup.consider(state, dict(payload, child_node_type="writing", child_run_id=author.run_id),
                                          {"writing_work": {"scope": "complete_manuscript"}})
    assert goal.delivery["scope"] == available_goal_digest(state)
    if damage == "after":
        table.write_text("changed")
    if damage == "amendment":
        goal.note_input("Change population.")
    result = {"status": "completed"}
    goal.finish(result, bounded=False)
    assert (result["status"] == goal.data["status"] == "completed") == (damage == "none")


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


def _bind_study(state):
    state.hook_state["_conversation_workspace"] = "study-A"
    marker = state.project_worktree / ".research/workspace.json"
    marker.parent.mkdir(exist_ok=True)
    marker.write_text('{"version":1,"workspace_id":"study-A"}')


@pytest.fixture
def pending_article(project):
    from core.paths import research_scope

    state, author, _ = project
    _bind_study(state)
    (author.root / ".research-scope").write_text(research_scope(state))
    record_human_input(state, "Prepare the manuscript.")
    author.append_transcript("run_start", node_type="writing", parent_run_id=state.run_id,
                             session_id=state.session_id)
    _rendered(author)
    saved = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    assert saved["status"] == "success"
    record_human_input(state, "请生成 PDF 版的论文。")
    return state, author


@pytest.mark.asyncio
async def test_pdf_request_returns_proposed_experiment_and_rejects_an_unregistered_copy(
        pending_article, monkeypatch):
    from types import SimpleNamespace

    from core import coordinator_turn
    from core.research_alignment import before_dispatch, settle
    from tests.test_research_alignment import Review

    state, author = pending_article
    llm = Review('"article_pdf"', "aligned")
    proposed = {"node_type": "experiment", "task": "Use Python to draw a substitute PDF."}
    hold = await before_dispatch(state, llm, "run_node", proposed)
    assert hold["executed"] is False
    suggestion = hold["suggested_dispatch"]
    assert suggestion["node_type"] == "writing" and suggestion["resume_run_id"] == author.run_id
    assert suggestion["node_inputs"]["edit_target"] == "paper/manuscript"
    assert llm.prompts == [{"human": ["Prepare the manuscript.", "请生成 PDF 版的论文。"]}]
    assert hold == await before_dispatch(state, llm, "run_nodes_parallel", {"jobs": [proposed]})
    assert await before_dispatch(state, llm, "run_node", suggestion) is None
    assert await before_dispatch(state, llm, "run_node", dict(proposed, read_only=True)) is None
    path = state.project_worktree / "experiments/runtime/approximation.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"unregistered bytes")
    monkeypatch.setattr("core.research_alignment._read", lambda *_: "Correct topic.")
    result = SimpleNamespace(status="completed", terminal_cause="model_finished")
    coordinator_turn.record(state, result)
    link = "[PDF](experiments/runtime/approximation.pdf)"
    status, reply = await settle(state, llm, "completed", link)
    assert status == "incomplete" and "仅登记了源码" in reply
    assert not coordinator_turn.completed(state)
    assert len(llm.prompts) == 2


@pytest.mark.asyncio
async def test_pdf_only_request_intercepts_an_untyped_experiment_before_child_dispatch(
        pending_article):
    import json

    from core.agent_loop import run_loop
    from core.llm import LLMMessage
    from core.loader import load_harness
    from nodes.writing.tests.test_complete_work_owner_loop import response
    from tests.test_research_alignment import Review

    state, author = pending_article
    state.hook_state["_callable_nodes"] = ["experiment", "writing"]
    checker = Review('"article_pdf"')

    class Coordinator:
        calls = 0

        def spawn_silent(self):
            return checker

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response("run_node", {"node_type": "experiment",
                    "task": "If TeX cannot be installed, redraw it manually."}, call_id="redraw")
            assert self.calls == 2
            result = json.loads(next(m.content for m in messages if m.tool_call_id == "redraw"))
            assert result["executed"] is False
            assert result["suggested_dispatch"]["resume_run_id"] == author.run_id
            return response(text="I will keep the original project.")

    messages = [LLMMessage(role="user", content="请生成 PDF 版的论文。")]
    coordinator = Coordinator()
    await run_loop(load_harness("_orchestrator"), state, messages, coordinator)
    assert coordinator.calls == 2
    assert not getattr(state, "_child_dispatches", None)


@pytest.mark.asyncio
async def test_explicit_preview_or_research_change_does_not_inherit_pdf_only_scope(pending_article):
    from core.research_alignment import before_dispatch
    from tests.test_research_alignment import Review

    state, _ = pending_article
    proposed = {"node_type": "experiment", "task": "Use Python to draw a substitute PDF."}
    llm = Review('"article_pdf"', '"other"', '"other"')
    assert await before_dispatch(state, llm, "run_node", proposed)
    for request in ("可以做一份简易的阅读版。", "重新模拟结果并提供误差图。"):
        record_human_input(state, request)
        assert await before_dispatch(state, llm, "run_node", proposed) is None
        assert llm.prompts[-1]["human"][-1] == request


def test_mismatched_article_never_selects_an_author_by_recency(pending_article):
    from core.science_evidence import uncompiled_article

    state, author = pending_article
    assert uncompiled_article(state)["author"] == author.run_id
    state.session_id = "different"
    assert uncompiled_article(state) is None
    state.session_id = author.session_id
    (author.project_worktree / "paper/manuscript/main.tex").write_text("replaced")
    assert uncompiled_article(state) is None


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


def _handoff(state, author, aid, **work):
    from core import research_followup
    from shared.tools.run_node import _child_delivery_view

    summary = dict(run_id=author.run_id, state_dir=str(author.root),
                   artifacts=[r for r in author.list_artifacts(own_only=True) if r["id"] == aid])
    items, _ = _child_delivery_view(state, summary, [])
    receipt, = [r["manuscript_evidence"] for r in items if r.get("manuscript_evidence")]
    return research_followup.consider(state, dict(child_run_id=author.run_id, child_node_type="writing",
        current_delivery={"manuscript_evidence": [receipt]}), {"writing_work": dict(scope="complete_manuscript", **work)})


def test_source_fallback_does_not_satisfy_pdf_even_after_narrower_dispatch(project):
    from core import research_followup

    state, author, _ = project
    record_human_input(state, "Send the PDF and sources.")
    _rendered(author)
    saved = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    aid = saved["artifact"]["id"]
    assert not _handoff(state, author, aid, requested_outputs=["source"])
    assert "PDF" in _handoff(state, author, aid, requested_outputs=["source", "pdf"])
    assert "PDF" in _handoff(state, author, aid, requested_outputs=["source"])
    research_followup.resolve(state, author.run_id, "Compiler unavailable.")
    assert research_followup.before_finish(state) == "incomplete"


def test_missing_compiler_survives_source_only_revision_and_settlement(project, monkeypatch):
    from types import SimpleNamespace

    from core import research_followup
    from core.coordinator_turn import identity, record
    from core.research_alignment import settle
    from core.session_driver import present_reply
    from nodes.writing.tools import w_render
    from shared.tools.library import latex
    from tests.test_research_alignment import Review

    state, author, _ = project
    _bind_study(state)
    record_human_input(state, "Send the PDF and sources.")

    async def absent(*args, **kwargs):
        return "spawn_failed", None, b"", b"private-error-details"

    monkeypatch.setattr(latex, "_run_process", absent)
    monkeypatch.setattr(latex, "_texlive_bin_dirs", lambda: ())
    with monkeypatch.context() as patch:
        patch.setenv("PATH", str(author.root))
        render = asyncio.run(w_render._render_manuscript(author))
    assert render["error_code"] == "toolchain_missing"
    saved = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    aid = saved["artifact"]["id"]
    assert "PDF" in _handoff(state, author, aid, requested_outputs=["source", "pdf"])
    entry = author.project_worktree / "paper/manuscript/main.tex"
    entry.write_text(entry.read_text() + "\n% new revision\n")
    revised = asyncio.run(w_deliver._submit_manuscript(author, source_only=True))
    assert revised["artifact"]["id"] == aid
    _handoff(state, author, aid, requested_outputs=["source"])
    research_followup.resolve(state, author.run_id, "PRIVATE")
    assert research_followup.before_finish(state) == "incomplete"
    state.hook_state["coordinator_turn"] = {**identity(state), "cause": "research_unresolved"}
    reply = present_reply(state, "incomplete", "交付了源码。")
    assert "正式 PDF" in reply and "未找到" in reply and "xelatex" in reply and "TeX Live" in reply
    assert "重编" in reply and "private-error-details" not in reply and "PRIVATE" not in reply
    assert present_reply(state, "incomplete", reply) == reply

    # A model can omit the failure even if the last desktop scope check
    # correctly rejects its completion claim. The user must still see why.
    bundle = state.read_artifact(aid)["metadata"]["source_bundle_path"]
    record(state, SimpleNamespace(status="completed", terminal_cause="model_finished"))
    link = f"[源码]({bundle})"
    status, outward = asyncio.run(settle(state, Review("partial"), "completed", link))
    assert status == "incomplete" and "xelatex" in outward and bundle in outward


@pytest.mark.parametrize("mismatch", ["render_run_id", "manuscript_project"])
def test_render_failure_cannot_be_adopted_from_another_author_or_project(project, mismatch):
    from nodes.writing.tools.w_project import project_spec

    state, author, _ = project
    _rendered(author)
    report = dict(status="error", render_failure={"kind": "program", "engine": "xelatex"},
                  render_run_id=author.run_id, manuscript_project=project_spec(author))
    report[mismatch] = "other"
    saved = asyncio.run(w_deliver._submit_manuscript_files(
        author, source_only=True, compiled_report=report))
    assert saved["status"] == "success"
    assert "pdf_diagnosis" not in collect_science_evidence(state)


@pytest.mark.parametrize("changed", [False, True])
def test_late_full_review_settles_only_the_same_returned_revision(project, monkeypatch, changed):
    from core import research_followup

    state, author, _ = project
    record_human_input(state, "Verify the full article.")
    aid, _ = _write(author, monkeypatch, review=False)
    assert _handoff(state, author, aid, final_review_scope="full")
    if changed:
        section = next((author.project_worktree / "paper/manuscript/sections").glob("*.tex"))
        section.write_text(section.read_text() + "\n% revision 2\n")
        newer, _ = _write(author, monkeypatch)
        assert newer == aid and author.read_artifact(aid)["version"] == 2
    else:
        _native_reviewer(author, monkeypatch)
        opinion = asyncio.run(w_referee._referee_review(author))
        assert opinion["status"] == "success", opinion
    assert collect_science_evidence(state, manuscript_id=aid)["ready"]
    assert (research_followup.before_finish(state) is None) is not changed


def test_independent_rebuild_and_full_review_are_separate(project, monkeypatch):
    from core import research_followup

    state, author, _ = project
    record_human_input(state, "Check the paper and rebuild its source archive.")
    aid, _ = _write(author, monkeypatch)
    assert not _handoff(state, author, aid, requested_outputs=["pdf"], final_review_scope="full")
    assert research_followup.before_finish(state) is None
    assert "重编" in _handoff(state, author, aid, requested_outputs=["pdf", "source"])
    assert research_followup.before_finish(state)


@pytest.mark.parametrize("review", [True, False])
def test_current_delivery_rechecked_at_close_without_requiring_unsolicited_review(project, monkeypatch, review):
    from core import research_followup

    state, author, _ = project
    record_human_input(state, "Return the current PDF.")
    aid, table = _write(author, monkeypatch, review=review)
    request = dict(final_review_scope="full") if review else dict(requested_outputs=["pdf"])
    assert not _handoff(state, author, aid, **request)
    assert research_followup.before_finish(state) is None
    target = table if review else state.project_worktree / state.read_artifact(aid)["metadata"]["pdf_path"]
    target.write_text("changed after return")
    assert author.run_id in research_followup.before_finish(state)
    assert research_followup.before_finish(state) == "incomplete"
