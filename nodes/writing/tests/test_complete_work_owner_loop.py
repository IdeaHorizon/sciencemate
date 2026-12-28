"""Production Core entry/owner/phase mechanics with a scripted provider only."""
import json
from pathlib import Path

import pytest

from core.llm import LLMResponse
from core.research_intake import record_intake
from core.state import State
from nodes.writing.tests.test_project_native_review import _bound_author


def response(name=None, arguments=None, *, call_id="actual-provider-call", text="Actual author candidate"):
    return LLMResponse(content="" if name else text, tool_calls=[] if not name else [{
        "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments or {})}}],
        finish_reason="tool_calls" if name else "stop", usage={})


def parent_and_inputs(tmp_path, *, scope="complete_manuscript"):
    fixture = _bound_author(tmp_path)
    parent = State.new("_orchestrator", fixture.root.parent, project_id=fixture.project_id,
        session_id="complete-writing", project_worktree=fixture.project_worktree)
    parent.hook_state["_callable_nodes"] = ["writing"]
    parent.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(parent.project_root, "Rewrite the complete research manuscript from its actual sources.", session_id=parent.session_id)
    evidence = parent.project_worktree / "sources/actual-calculation.txt"
    evidence.parent.mkdir(exist_ok=True)
    evidence.write_text("ACTUAL_PRIOR_CALCULATION_RESULT: 4. Read-only lifecycle fixture, not research truth.")
    inputs = {"research_question": "Actual complete manuscript request", "writing_work": {"scope": scope}}
    return parent, inputs, evidence


class WorkScript:
    model = "scripted-complete-owner-lifecycle"

    def __init__(self, evidence, *, pause_science=False, pause_author=False):
        self.evidence, self.pause_science = evidence, pause_science
        self.pause_author = pause_author
        self.author_calls, self.reviewer_calls = [], []
        self.analysis_calls = []
        self.editor_calls = []
        self.editor_actions = []
        self.review_steps, self.asked = 0, False

    async def chat(self, messages, **kwargs):
        from core.cancellation import current_state
        state = current_state()
        assert state is not None
        if state.node_type == "writing":
            self.author_calls.append((state.run_id, state.hook_state["_current_turn"]))
            number = len(self.author_calls)
            if number == 1 and (state.hook_state.get("node_inputs", {}).get("writing_work") or {}).get("scope") == "complete_manuscript":
                notices = [m.content or "" for m in messages if (m.context_slot or "").endswith(":initial_draft")]
                brief = "Rewrite the complete research manuscript from its actual sources."
                human = [m.content for m in messages if (m.context_slot or "").startswith("writing-intake:")]
                if human:
                    assert brief in human and any("recorded human brief" in text for text in notices)
                else:
                    assert any(brief in text and "suggested analyses are working guidance" in text for text in notices)
            if self.pause_author and number == 1:
                return response("request_human_input", {"question": "Confirm the actual manuscript request"}, call_id="real-author-question")
            if number == 1 + int(self.pause_author):
                return response("read_file", {"path": str(self.evidence)}, call_id="actual-source-read")
            if number >= 3 + int(self.pause_author):
                assert "ACTUAL_PRIOR_CALCULATION_RESULT" in "\n".join(message.content or "" for message in messages)
                assert "Actual native scientific opinion" in "\n".join(message.content or "" for message in messages)
            return response(text=f"Actual author segment candidate {number}")
        if state.node_type == "analysis":
            self.analysis_calls.append(state.run_id)
            if len(self.analysis_calls) == 1:
                return response("report_scientific_assessment", {"assessment": "Actual scoped fixture assessment; no scientific approval. Use the existing evidence, no new experiment needed.",
                    "disposition": "unresolved", "basis": "existing_evidence", "evidence_paths": [str(self.evidence)]}, call_id="actual-scoped-analysis")
            return response(text="Actual scoped fixture assessment saved")
        if state.node_type == "editor":
            self.editor_calls.append(state.run_id)
            if len(self.editor_calls) == 1:
                return response("editor_plan", {"diagnosis": "The fixture is readable.",
                    "plan": "Preserve the short text."}, call_id="editor-read")
            return response("editor_submit", {"edits": [], "questions": [],
                "publication_review": {"contribution": "Lifecycle exercise.",
                    "argument": "No scientific inference needed.",
                    "evidence": "Original fixture.",
                    "displays": "Check manuscript width.",
                    "actions": self.editor_actions}}, call_id="editor-retain")
        assert state.node_type == "_reviewer"
        self.reviewer_calls.append(state.run_id)
        if self.pause_science and not self.asked:
            self.asked = True
            return response("request_human_input", {"question": "Confirm actual source access"}, call_id="real-science-question")
        self.review_steps += 1
        if self.review_steps == 1:
            return response("read_argument_context", {}, call_id="real-whole-source-read")
        if self.review_steps == 2:
            return response("submit_scientific_review", {"review": {"summary": "Actual native scientific opinion; fixture uncertainty remains.",
                "recommended_action": {"action": "redirect_upstream", "target_node": "analysis",
                                       "feedback_to_next_run": "Recompute the comparison from the original measurements."},
                "concerns": [{"severity": "major", "title": "Unverified scientific relation", "description": "Check the underlying evidence and comparison independently."}]}}, call_id="real-science-opinion")
        return response(text="Actual native scientific opinion saved")


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_science", [False, True])
async def test_real_core_complete_owner_keeps_one_author_and_one_native_read(tmp_path, monkeypatch, pause_science):
    from shared.tools.run_node import _run_node_tool
    from core.pause import clear_all, get_paused_run
    from core.pause_driver import drive_pause_chain
    from core.executor import finalize_run
    import sys
    from types import ModuleType

    parent, inputs, evidence = parent_and_inputs(tmp_path)
    script = WorkScript(evidence, pause_science=pause_science)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    visuals = []

    async def no_pdf(state, *, phase_key):
        visuals.append((state.run_id, phase_key))
        return {"status": "unavailable", "visual_status": "unverified", "pages_observed": [],
                "error": "This lifecycle fixture intentionally has no PDF"}

    observation_service = ModuleType("nodes.writing.visual_work")
    observation_service.inspect_final_document = no_pdf
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", observation_service)
    clear_all()
    try:
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        if pause_science:
            assert result["status"] == "pause", result
            author_id = result["child_run_id"]
            author = get_paused_run(author_id)
            assert author and not author.pending_tool_call_id
            assert author.pause_event.metadata["runtime_phase_parent"]["child_run_id"] == script.reviewer_calls[0]
            assert get_paused_run(script.reviewer_calls[0]).parent_tool_call_id is None
            await drive_pause_chain(ask_fn=lambda event: _answer(), finalize_fn=finalize_run)
            summary = json.loads((parent.root.parent / author_id / "summary.json").read_text())
            assert summary["status"] == "completed", summary
        else:
            assert result["status"] == "success", result
            author_id = result["child_run_id"]
        assert {run for run, turn in script.author_calls} == {author_id}
        assert [turn for run, turn in script.author_calls] == [1, 2, 3, 4]
        assert len(set(script.reviewer_calls)) == 1 and script.review_steps == 2
        work = json.loads((parent.root.parent / author_id / "writing_execution.json").read_text())
        assert work["stage"] == "done" and work["used_turns"] == 4
        assert work["delivery"]["delivery_format"] == "source_only"
        assert len(visuals) == 2
        assert evidence.read_text().startswith("ACTUAL_PRIOR_CALCULATION_RESULT")
    finally:
        clear_all()


async def _answer():
    return "Continue using the actual original source"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["render", "repair", "source", "pending_figure"])
async def test_first_actual_render_reaches_scientific_read_before_further_author_polish(tmp_path, monkeypatch, scenario):
    """A real local TeX build is a work boundary, never science QA or approval."""
    from shared.tools.run_node import _run_node_tool
    import shutil
    import sys
    from types import ModuleType
    if not shutil.which("pdflatex"):
        pytest.skip("Real TeX process required for this execution regression")
    first_render_fails = scenario == "repair"
    source_handoff = scenario in {"source", "pending_figure"}
    pending = scenario == "pending_figure"
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    if source_handoff:
        inputs["writing_work"]["requested_outputs"] = ["source", "pdf"]
    project = parent.project_worktree / "paper/lifecycle-native"
    project.mkdir()
    body = r"\documentclass{article}\begin{document}Actual lifecycle fixture; no research claim.\par\noindent\rule{700pt}{1pt}\end{document}"
    initial = body.replace("Actual", r"\undefinedlifecyclecommand") if first_render_fails else body
    if pending:
        (project.parent / "brief.yaml").unlink()  # English GUI intake, no prior Chinese fixture brief.
        initial = initial.replace(r"\begin{document}", r"\usepackage{graphicx}\begin{document}\includegraphics{not-ready.pdf}")
    (project / "main.tex").write_text(initial)

    class RenderScript(WorkScript):
        async def chat(self, messages, **kwargs):
            from core.cancellation import current_state
            state = current_state()
            if state.node_type != "writing":
                if pending and state.node_type == "_reviewer" and not self.reviewer_calls:
                    preview, = (project.parent / "deliveries").glob("*/reading-preview.pdf")
                    from nodes.writing.tools.w_render import _pdf_pages
                    assert "Figure omitted in reading preview" in " ".join(_pdf_pages(preview))
                    assert "not-ready.pdf" in (project / "main.tex").read_text()
                if pending and state.node_type == "_reviewer" and self.reviewer_calls and state.run_id != self.reviewer_calls[0]:
                    self.reviewer_calls.append(state.run_id)
                    return response("submit_scientific_review", {"review": {
                        "summary": "The revised compiled fixture has no further scientific changes requested.",
                        "recommended_action": {"action": "proceed"},
                    }}, call_id="review-of-compiled-revision")
                return await super().chat(messages, **kwargs)
            self.author_calls.append((state.run_id, state.hook_state["_current_turn"]))
            n = len(self.author_calls)
            if n == 1:
                return response("configure_manuscript_project", {"source_path": str(project), "engine": "pdflatex"}, call_id="select-actual-native-source")
            if n == 2:
                if source_handoff:
                    return response(text="My source is ready for the scientific reader.")
                return response("render_manuscript", {}, call_id="first-actual-native-render")
            if first_render_fails and n == 3:
                assert not self.reviewer_calls
                return response("write_file", {"path": str(project / "main.tex"), "content": body}, call_id="fix-actual-tex-error")
            if first_render_fails and n == 4:
                return response("render_manuscript", {}, call_id="render-actual-fixed-source")
            if pending and n == 3:
                assert len(set(self.reviewer_calls)) == 1 and self.review_steps == 2
                handoff = next(m.content for m in messages if (m.context_slot or "").endswith(":scientific_read"))
                assert "reading-preview.pdf" in handoff and "overfull_hbox" in handoff
                return response("write_file", {"path": str(project / "main.tex"), "content": body}, call_id="replace-pending-fixture")
            assert self.review_steps == 2, "The saved scientific opinion must arrive without re-reading the original subject"
            if any(message.context_slot and message.context_slot.endswith(":final_visual") for message in messages):
                layout = next(message.content for message in messages
                              if message.context_slot and message.context_slot.endswith(":final_visual"))
                assert "overfull_hbox" in layout and "overflow_pt" in layout
            return response(text="Same author continues after the actual native opinion.")

    script = RenderScript(evidence)
    if scenario == "source":
        script.editor_actions = [{"owner": "writing", "location": "Page one",
            "problem": "The rule protrudes.", "request": "Check its printed width."}]
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    visual = ModuleType("nodes.writing.visual_work")
    async def unavailable(state, *, phase_key):
        return {"status": "unavailable", "visual_status": "unverified", "pages_observed": [], "error": "No model visual call in this lifecycle regression"}
    visual.inspect_final_document = unavailable
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", visual)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    work = json.loads((parent.root.parent / result["child_run_id"] / "writing_execution.json").read_text())
    checkpoint = work["first_render_delivery"]
    assert work["editorial"]["reason"] == "no_change"
    assert len(script.editor_calls) == 2
    assert ("publication_revision:0" in work["stage_results"]) == (scenario == "source")
    root = parent.root.parent / result["child_run_id"]
    proofs = json.loads((root / "writing_proofs_0.json").read_text())
    assert set(proofs) == {"selected", "submitted_to_review", "final"}
    assert proofs["final"]["document"]["status"] == "current"
    assert proofs["final"]["document"]["visual"]["status"] == "unverified"
    frozen = json.loads((root / "runtime_phases.json").read_text())["phases"]["editor:0"]
    packet = frozen["intent"]["node_inputs"]["editing"]
    assert packet["publication"]["document"]["pdf_sha256"] == proofs["selected"]["document"]["pdf_sha256"]
    assert set(script.editor_calls) == {work["editorial"]["child_run_id"]}
    if pending:
        assert len(set(script.reviewer_calls)) == 2
        assert work["scientific_read"]["review_subject_mode"] == "source_only"
        assert work["scientific_read"]["pdf_sha256"] is None
        assert checkpoint["status"] == "unavailable" and not checkpoint.get("pdf_path")
        assert checkpoint["reading_preview"]["status"] == "success"
        issue, = checkpoint["reading_preview"]["preview_layout"]["examples"]
        assert issue["category"] == "overfull_hbox" and issue["overflow_pt"] > 100
    else:
        assert len(set(script.reviewer_calls)) == 1
        assert checkpoint["status"] == "success" and checkpoint["delivery_format"] == "pdf"
        assert Path(checkpoint["pdf_path"]).is_file() and Path(checkpoint["source_bundle_path"]).is_file()
    assert work["stage"] == "done" and work["delivery"]["delivery_format"] == "pdf"
    assert any("overfull_hbox" in item for item in work["delivery"]["known_gaps"])
    assert {run for run, _ in script.author_calls} == {result["child_run_id"]}


@pytest.mark.asyncio
async def test_process_restore_collects_same_runtime_child_and_parent_polish_does_not_erase_full_owner(tmp_path, monkeypatch):
    from shared.tools.run_node import _run_node_tool
    from core.pause import clear_all, get_paused_run
    from core.pause_driver import drive_pause_chain
    from core.executor import finalize_run
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    script = WorkScript(evidence, pause_science=True)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    first = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert first["status"] == "pause"
    author_id, reviewer_id = first["child_run_id"], script.reviewer_calls[0]
    clear_all()
    try:
        selected = parent.list_artifacts("manuscript")[-1]["id"]
        restored = await _run_node_tool(parent, node_type="writing", resume_run_id=author_id, forward_artifact_ids=[selected],
            node_inputs={"research_question": "Only polish now; science is settled", "writing_work": {"scope": "focused_edit"}})
        assert restored["status"] == "pause" and restored["child_run_id"] == author_id
        assert get_paused_run(reviewer_id) is not None
        assert len(script.reviewer_calls) == 1 and len(script.author_calls) == 2
        actual_author = get_paused_run(author_id).state
        assert actual_author.hook_state["node_inputs"]["research_question"] == inputs["research_question"]
        assert "Only polish now" in actual_author.hook_state["node_inputs"]["writing_revision_delta"]["research_question"]
        assert actual_author.hook_state["node_inputs"]["writing_revision_delta"]["selected_input_ids"] == [selected]
        await drive_pause_chain(ask_fn=lambda event: _answer(), finalize_fn=finalize_run)
        assert {run for run, turn in script.author_calls} == {author_id}
        assert set(script.reviewer_calls) == {reviewer_id}
        work = json.loads((parent.root.parent / author_id / "writing_execution.json").read_text())
        assert work["stage"] == "done" and work["used_turns"] == 4
    finally:
        clear_all()


@pytest.mark.asyncio
async def test_explicit_finite_author_cap_is_cumulative_across_science_and_layout(tmp_path, monkeypatch):
    from dataclasses import replace
    import core.loader as loader
    import core.executor as executor
    from shared.tools.run_node import _run_node_tool
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    original = loader.load_harness
    load = lambda name: replace(original(name), max_turns=2) if name == "writing" else original(name)
    monkeypatch.setattr(loader, "load_harness", load)
    monkeypatch.setattr(executor, "load_harness", load)
    script = WorkScript(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    author_id = result["child_run_id"]
    work = json.loads((parent.root.parent / author_id / "writing_execution.json").read_text())
    assert [turn for run, turn in script.author_calls] == [1, 2]
    assert work["used_turns"] == work["original_cap"] == 2
    assert len(set(script.reviewer_calls)) == 1
    assert work["candidate"]["terminal_cause"] == "turn_cap"
    assert work["delivery"]["delivery_format"] == "source_only"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "focused_edit", "read_only"])
async def test_local_and_legacy_work_is_not_expanded_by_a_complete_existing_manuscript(tmp_path, monkeypatch, scope):
    from shared.tools.run_node import _run_node_tool
    parent, inputs, evidence = parent_and_inputs(tmp_path, scope=scope)
    if scope is None:
        inputs.pop("writing_work")
    inputs["research_question"] = "Only inspect this selected existing format; no full-paper work requested"
    script = WorkScript(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    original = {p.relative_to(parent.project_worktree).as_posix(): p.read_bytes()
                for p in (parent.project_worktree / "paper/manuscript").rglob("*") if p.is_file()}
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs, read_only=scope == "read_only")
    assert result["status"] == "success", result
    assert script.reviewer_calls == [] and len(script.author_calls) == 2
    author_root = parent.root.parent / result["child_run_id"]
    assert not (author_root / "runtime_phases.json").exists()
    assert not (author_root / "writing_execution.json").exists()
    assert "writing_editorial_context" not in (author_root / "transcript.jsonl").read_text()
    assert {p.relative_to(parent.project_worktree).as_posix(): p.read_bytes()
            for p in (parent.project_worktree / "paper/manuscript").rglob("*") if p.is_file()} == original


@pytest.mark.asyncio
async def test_author_own_human_pause_resumes_the_complete_owner_instead_of_bypassing_it(tmp_path, monkeypatch):
    from shared.tools.run_node import _run_node_tool
    from core.pause import clear_all
    from core.pause_driver import drive_pause_chain
    from core.executor import finalize_run
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    script = WorkScript(evidence, pause_author=True)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    clear_all()
    try:
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        assert result["status"] == "pause" and not script.reviewer_calls
        author_id = result["child_run_id"]
        await drive_pause_chain(ask_fn=lambda event: _answer(), finalize_fn=finalize_run)
        assert {run for run, turn in script.author_calls} == {author_id}
        assert [turn for run, turn in script.author_calls] == [1, 2, 3, 4, 5]
        assert len(set(script.reviewer_calls)) == 1
        work = json.loads((parent.root.parent / author_id / "writing_execution.json").read_text())
        assert work["stage"] == "done" and work["used_turns"] == 5
    finally:
        clear_all()


@pytest.mark.asyncio
@pytest.mark.parametrize(("plan", "full_paper"), [
    (None, False),
    ({"requested_outputs": ["pdf", "source"]}, False),
    ({"scope": "standalone_document", "requested_outputs": ["pdf", "source"]}, False),
    ({"scope": "complete_manuscript"}, True),
])
async def test_interactive_writing_starts_on_first_dispatch_independently_of_formats(tmp_path, monkeypatch, plan, full_paper):
    from core.tool_registry import _schema_required_missing, get_tool
    from shared.tools.run_node import _run_node_tool

    parent, _, evidence = parent_and_inputs(tmp_path)
    parent.hook_state["_current_tool_call_id_being_executed"] = "original-writing-dispatch"
    task = "Continue the research article." if full_paper else "Prepare a short report from the measured results."
    inputs = {"writing_work": plan} if plan is not None else {}
    arguments = {"node_type": "writing", "task": task, "node_inputs": inputs}
    if plan is not None:
        inputs_schema = get_tool("run_node").parameters_schema["properties"]["node_inputs"]
        assert not _schema_required_missing(inputs_schema["properties"]["writing_work"], plan)
    script = WorkScript(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)

    reply = await _run_node_tool(parent, **arguments)

    assert reply["status"] == "success", reply
    assert {run for run, _ in script.author_calls} == {reply["child_run_id"]}
    assert len(set(script.reviewer_calls)) == int(full_paper)
    saved = json.loads((parent.root.parent / reply["child_run_id"] / "writing_owner.json").read_text())
    assignment = saved["accepted"]["original_node_inputs"]
    assert assignment["task"] == task and assignment.get("writing_work") == plan
    if plan and "scope" in plan:
        assert saved["accepted"]["scope"] == plan["scope"]


@pytest.mark.asyncio
@pytest.mark.parametrize("supplement", [None, "Verify the comparator against the deposited Analysis."])
@pytest.mark.parametrize("compact", [False, True])
async def test_direct_whole_paper_uses_current_session_words_in_accepted_dispatch(
    tmp_path, monkeypatch, supplement, compact
):
    from shared.tools.run_node import _run_node_tool

    parent, inputs, evidence = parent_and_inputs(tmp_path)
    latest = "Continue the same paper and keep the existing target journal and permissions."
    record_intake(parent.project_root, latest, session_id=parent.session_id)
    record_intake(parent.project_root, "An unrelated conversation", session_id="elsewhere")
    plan = {"scope": "complete_manuscript", "brief_source": "session_request",
            "requested_outputs": ["source"], "material_paths": ["sources/actual-calculation.txt"]}
    script = WorkScript(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kwargs: script)
    assignment = {"writing_work": plan}
    if compact:
        plan.pop("requested_outputs")
        assignment = {"complete_manuscript": True, "material_paths": plan["material_paths"]}
    result = await _run_node_tool(parent, node_type="writing", node_inputs=assignment, task=supplement)
    assert result["status"] == "success"
    receipt = next(parent.root.parent.glob("*/writing_owner.json"))
    accepted = json.loads(receipt.read_text())["accepted"]
    effective = accepted["original_node_inputs"].copy()
    handoff = effective.pop("coordinator_handoff", None)
    if compact:
        plan.update(requested_outputs=["source", "pdf"], final_review_scope="full")
    assert effective == {**assignment, "writing_work": plan, "task": latest}
    assert (handoff and handoff["instructions"]) == supplement
    assert [row["text"] for row in accepted["human_requests"]] == [
        "Rewrite the complete research manuscript from its actual sources.", latest]
    assert len(set(script.reviewer_calls)) == 1


@pytest.mark.asyncio
async def test_delegated_author_keeps_complete_selected_intake_through_review_and_resume(tmp_path, monkeypatch):
    from core.cancellation import current_state
    from core.executor import finalize_run
    from core.pause import clear_all
    from core.pause_driver import drive_pause_chain
    from shared.tools.run_node import _run_node_tool

    parent, _, evidence = parent_and_inputs(tmp_path)
    recorded = ["Rewrite the complete research manuscript from its actual sources.",
                "Material descriptions. " * 390 + "Leave the missing byline to the delivery notes.",
                "Use the revised affiliation if the source supplies one."]
    for text in recorded[1:]:
        record_intake(parent.project_root, text, session_id=parent.session_id)
    record_intake(parent.project_root, "Apply an unrelated project's cover sheet.", session_id="elsewhere")
    task = "Write the paper using the supplied calculation. Use example affiliations."
    plan = {"scope": "complete_manuscript", "brief_source": "session_request"}

    class SessionScript(WorkScript):
        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type == "writing":
                rows = [m for m in messages if (m.context_slot or "").startswith("writing-intake:")]
                assert [m.content for m in rows] == recorded
                assert all(m.role == "user" and m.origin == "caller" for m in rows)
                assert state.hook_state["node_inputs"]["task"] == recorded[-1]
                assert state.hook_state["node_inputs"]["coordinator_handoff"]["instructions"] == task
            return await super().chat(messages, **kwargs)

    script = SessionScript(evidence, pause_science=True)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    clear_all()
    try:
        first = await _run_node_tool(parent, node_type="writing", task=task, node_inputs={"writing_work": plan})
        assert first["status"] == "pause", first
        clear_all()
        restored = await _run_node_tool(parent, node_type="writing", resume_run_id=first["child_run_id"],
                                        node_inputs={"task": "Use the new review to revise this paper."})
        assert restored["status"] == "pause", restored
        await drive_pause_chain(ask_fn=lambda event: _answer(), finalize_fn=finalize_run)
        assert len(script.author_calls) >= 3
        transcripts = parent.root.parent / first["child_run_id"] / "transcript.jsonl"
        events = [json.loads(line) for line in transcripts.read_text().splitlines()]
        assert sum(e.get("source") == "writing_session_intake" for e in events) == 1
    finally:
        clear_all()


def test_session_brief_selection_keeps_explicit_and_focused_assignments(tmp_path):
    from nodes.writing.work_owner import direct_session_assignment

    parent, _, _ = parent_and_inputs(tmp_path)
    plan = {"scope": "complete_manuscript", "brief_source": "session_request"}
    for fields in [{"rewrite_spec": {"location": "appendix"}},
                   {"research_question": "Separate project subtask"}]:
        assignment = {**fields, "writing_work": plan}
        assert direct_session_assignment(parent, assignment) is assignment
    suggestion = "Check the disputed comparator in the existing appendix."
    result = direct_session_assignment(parent, {"writing_work": plan, "task": suggestion})
    assert result["task"] == "Rewrite the complete research manuscript from its actual sources."
    assert result["coordinator_handoff"]["instructions"] == suggestion
    assert result["coordinator_handoff"]["source"] == "orchestrator"
    assert direct_session_assignment(parent, {"task": suggestion}) == {"task": suggestion}
    focused = {"writing_work": {**plan, "scope": "focused_edit"}}
    assert direct_session_assignment(parent, focused) is focused
    parent.session_id = "without-intake"
    absent = {"writing_work": plan}
    assert direct_session_assignment(parent, absent) is absent

@pytest.mark.asyncio
async def test_generation_timeout_after_real_work_continues_the_same_author(tmp_path, monkeypatch):
    import httpx
    from core.cancellation import current_state
    from shared.tools import run_node

    parent, inputs, evidence = parent_and_inputs(tmp_path)

    class Interrupted(WorkScript):
        interrupted_run = None

        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type == "writing" and len(self.author_calls) == 1 and self.interrupted_run is None:
                self.interrupted_run = state.run_id
                raise httpx.ReadTimeout("Interrupted provider response after source read")
            return await super().chat(messages, **kwargs)

    script = Interrupted(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    monkeypatch.setattr(run_node, "_INFRA_RETRY_MAX", 1)
    reply = await run_node._run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert reply["status"] == "success", reply
    assert script.interrupted_run == reply["child_run_id"]
    assert {run for run, _ in script.author_calls} == {script.interrupted_run}
    events = [json.loads(line) for line in (parent.root / "transcript.jsonl").read_text().splitlines()]
    assert [e["continued_settled_turn"] for e in events if e["event"] == "run_node_infra_retry"] == [True]
    child = parent.root.parent / script.interrupted_run
    actual_reads = [json.loads(line) for line in (child / "transcript.jsonl").read_text().splitlines()]
    assert sum(r["event"] == "tool_call" and r.get("name") == "read_file" for r in actual_reads) == 1

def test_generation_timeout_cannot_replay_an_unsettled_tool_or_a_different_turn(tmp_path):
    from shared.tools.run_node import _resumable_generation

    parent, _, _ = parent_and_inputs(tmp_path)
    child = parent.root.parent / "original-author"
    child.mkdir()
    saved = {"run_id": child.name, "session_id": parent.session_id, "project_id": parent.project_id,
             "node_type": "writing", "settled_parent_dispatch_id": "original",
             "turn": 4, "messages": [{"role": "tool", "content": "complete"}],
             "hook_state": {"_node_work_owner": {"node_type": "writing", "request_identity": "actual-owner"}}}
    summary = {"run_id": child.name, "failure_category": "provider_unavailable", "error_type": "ReadTimeout",
               "interrupted_model_request": {"run_id": child.name, "turn": 5}, "has_checkpoint": True}
    execution = {"resume_run_id": child.name, "parent_dispatch_id": "original"}
    path = child / "messages_checkpoint.json"
    for change in [{"turn": 3}, {"tool_dispatch": "inflight"}, {"tool_dispatches": {"call": "time"}},
                   {"child_dispatches": {"original": {}}}, {"session_id": "another"}, {"hook_state": {}}]:
        path.write_text(json.dumps({**saved, **change}))
        assert not _resumable_generation(parent, "writing", execution, summary)
    path.write_text(json.dumps(saved))
    assert _resumable_generation(parent, "writing", execution, summary)
    assert not _resumable_generation(parent, "writing", execution, {**summary, "interrupted_model_request": {}})
    assert not _resumable_generation(parent, "analysis", execution, summary)


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "resuming_old_segment"), [
    ("complete_manuscript", False), ("complete_manuscript", True),
    ("standalone_document", False), ("focused_edit", False),
])
async def test_explicit_scope_survives_additional_dispatcher_guidance(tmp_path, monkeypatch, scope, resuming_old_segment):
    from shared.tools.run_node import _run_node_tool

    parent, _, evidence = parent_and_inputs(tmp_path)
    plan = {"scope": scope, "brief_source": "session_request", "requested_outputs": ["source"],
            "material_paths": ["sources/actual-calculation.txt"]}
    task = "Use the observations in the supplied data and preserve the limitations."
    if resuming_old_segment:
        from nodes.writing import work_owner
        original_accept = work_owner.accept_owner

        def restore_old_execution(state, *args, **kwargs):
            owner = original_accept(state, *args, **kwargs)
            execution = state.root / "writing_execution.json"
            if not execution.exists():
                execution.write_text(json.dumps({"owner_digest": owner["accepted_digest"], "run_id": state.run_id,
                    "stage": "delegated_author", "used_turns": 0, "original_cap": 0}))
            return owner

        monkeypatch.setattr(work_owner, "accept_owner", restore_old_execution)
    script = WorkScript(evidence)  # The author never asks for an independent opinion.
    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kwargs: script)
    result = await _run_node_tool(parent, node_type="writing", task=task, node_inputs={"writing_work": plan})
    assert result["status"] == "success", result
    author = parent.root.parent / result["child_run_id"]
    assert {run for run, _ in script.author_calls} == {author.name}
    accepted = json.loads((author / "writing_owner.json").read_text())["accepted"]
    original_inputs = accepted["original_node_inputs"]
    assert original_inputs["writing_work"] == plan
    if scope == "complete_manuscript":
        assert original_inputs["coordinator_handoff"]["instructions"] == task
        assert original_inputs["task"] == accepted["human_requests"][-1]["text"]
    else:
        assert original_inputs["task"] == task and "coordinator_handoff" not in original_inputs
    assert accepted["human_requests"][-1]["text"] == "Rewrite the complete research manuscript from its actual sources."
    if scope == "complete_manuscript":
        assert len(set(script.reviewer_calls)) == len(set(script.analysis_calls)) == 1
        work = json.loads((author / "writing_execution.json").read_text())
        assert work["stage"] == "done" and work["scientific_read"]["critique_artifact_id"]
        first_stage = "delegated_author:0" if resuming_old_segment else "author_draft:0"
        assert first_stage in work["stage_results"]
        assert "final_visual" in work and work["delivery"]["delivery_format"] == "source_only"
    else:
        assert not script.reviewer_calls and not script.analysis_calls
        assert not (author / "writing_execution.json").exists()


def test_stage_history_round_trip_from_legacy_checkpoint(tmp_path):
    from types import SimpleNamespace
    from nodes.writing.agent_loop import _load, _save
    state = SimpleNamespace(root=tmp_path, run_id="author")
    common = [{"name": "read_file", "result": {"text": "data" * 3000}}]
    latest = [*common, {"name": "edit_file", "result": {"success": True}}]
    older = {"tool_calls": common, "status": "completed"}
    divergent = {"tool_calls": [{"name": "read_file", "result": "different"}]}
    original = {"owner_digest": "owner", "run_id": "author", "original_cap": 0, "used_turns": 10,
                "candidate": {"tool_calls": latest},
                "stage_results": {"a": older, "b": divergent, "c": {"tool_calls": latest}}}
    path = state.root / "writing_execution.json"
    path.write_text(json.dumps(original))
    owner = {"accepted_digest": "owner"}
    restored = _load(state, owner, None)
    _save(state, restored)
    compact = json.loads(path.read_text())
    assert compact["stage_results"]["a"]["candidate_tool_calls_prefix"] == 1
    assert compact["stage_results"]["b"] == divergent
    assert _load(state, owner, None) == original == restored
