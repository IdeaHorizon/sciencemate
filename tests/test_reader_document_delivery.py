import hashlib
import json

import pytest

from core.context_engine import render_node_inputs
from core.research_intake import record_human_input
from core.state import State
from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment
from shared.tools.document_sources import export_document_sources
from nodes.analysis.tests.test_direction_choice import choice


def setup_reader(tmp_path, role):
    project = tmp_path / "project"
    folder = project / ("plan" if role == "analysis" else "paper")
    folder.mkdir(parents=True)
    return State(run_id="reader", node_type=role, root=tmp_path / "run", project_worktree=project,
                 workspace_root=folder, workspace_records_dir=folder, project_root=tmp_path / "intake", session_id="session")


@pytest.mark.asyncio
async def test_exported_report_and_source_card_have_independent_contents(tmp_path):
    state = setup_reader(tmp_path, "analysis")
    table = state.workspace_root / "paired.csv"
    table.write_text("early,late\n-4,13\n")
    report = await _report_scientific_assessment(state, assessment="The comparison reverses between periods.",
                                                 evidence_paths=[str(table)], provisional=True)
    document = state.find_artifact_path(report["id"])
    assert document.read_text() == "The comparison reverses between periods."
    exported = await export_document_sources(state, report["path"])
    card = state.project_worktree / exported["sources_path"]
    data = json.loads(card.read_bytes())
    assert data["document"]["sha256"] == hashlib.sha256(document.read_bytes()).hexdigest()
    assert data["document"]["version"] == report["version"]
    assert data["document"]["provisional"] is True
    assert data["sources"][0]["path"] == "plan/paired.csv"
    assert await export_document_sources(state, report["path"]) == exported
    table.write_text("early,late\n4,13\n")
    updated = await export_document_sources(state, report["path"])
    changed = json.loads((state.project_worktree / updated["sources_path"]).read_bytes())
    assert changed["sources"][0]["status"] == "changed"
    assert card.exists() and updated != exported


@pytest.mark.asyncio
async def test_direction_line_reference_is_portable_without_repeating_the_record_in_prose(tmp_path):
    state = setup_reader(tmp_path, "analysis")
    source = state.workspace_root / "rule.txt"
    source.write_text("Membership alone is counted here.")
    premise = {"interpretation": "The original score measures membership.",
               "if_wrong": "Check how the final decision is selected.",
               "source": {"path": str(source), "start_line": 1, "end_line": 1}}
    report = await _report_scientific_assessment(state, "Both definitions allow a hit.",
                                                 direction_choice={**choice(), "decisive_premise": premise})
    result = await export_document_sources(state, report["path"])
    index = json.loads((state.project_worktree / result["sources_path"]).read_bytes())
    assert (state.project_worktree / report["path"]).read_text() == "Both definitions allow a hit."
    assert index["sources"][0]["path"] == "plan/rule.txt" and index["sources"][0]["start_line"] == 1


@pytest.mark.asyncio
async def test_named_brief_and_card_preserve_exact_bytes_and_source_boundary(tmp_path):
    state = setup_reader(tmp_path, "writing")
    document = state.workspace_root / "brief.md"
    document.write_text("A short reader brief.")
    source = state.workspace_root / "result.csv"
    source.write_text("gain\n0.19\n")
    exported = await export_document_sources(state, str(document), [str(source)])
    assert exported["status"] == "success"
    assert document.read_text() == "A short reader brief."
    outside = tmp_path / "another-project.txt"
    outside.write_text("Unrelated")
    assert (await export_document_sources(state, str(document), [str(outside)]))["status"] == "error"
    assert (await export_document_sources(state, str(document), []))["status"] == "error"


def test_scoped_editor_sees_genuine_reader_request_and_a_distinct_assignment(tmp_path):
    state = setup_reader(tmp_path, "writing")
    record_human_input(state, "Tell the PI what the comparison changes, in about 150 characters.")
    task = "Edit the results paragraph. Check code column skill_vs_A."
    plan = {"scope": "focused_edit", "brief_source": "session_request", "material_paths": ["paper/brief.md"]}
    prompt = render_node_inputs({"task": task, "writing_work": plan}, state=state)
    assert prompt.index("Tell the PI") < prompt.index("调度交接") < prompt.index(task)
    edition = render_node_inputs({"mode": "reader_edition", "task": task, "writing_work": plan,
                                  "rewrite_spec": "Keep the original source file."}, state=state)
    assert "Tell the PI" in edition and "skill_vs_A" not in edition
    assert "Keep the original source file." in edition
    unrelated = render_node_inputs({"task": task}, state=state)
    assert "Tell the PI" not in unrelated and task in unrelated


def test_editorial_view_preserves_the_original_harness_and_paper_delivery_tools():
    from core.loader import load_harness
    from core.reader_edition import for_assignment

    analysis = load_harness("analysis")
    reader = for_assignment(analysis, {"mode": "reader_edition", "return_artifact": "scientific_assessment"})
    assert reader is not analysis
    assert "execute_python" in analysis.tools and "execute_python" not in reader.tools
    assert {"read_file", "report_scientific_assessment"} <= set(reader.tools) <= set(analysis.tools)
    assert "analysis_round_state" in reader.loop_hooks
    assert for_assignment(analysis, {"mode": "plan"}) is analysis

    author = load_harness("writing")
    plan = {"scope": "complete_manuscript", "requested_outputs": ["source", "pdf"], "material_paths": ["paper/manuscript"]}
    paper = for_assignment(author, {"mode": "reader_edition", "writing_work": plan})
    assert paper is not author and paper.tools == author.tools and paper.loop_hooks == author.loop_hooks
    assert "submit_manuscript" in paper.tools and paper.system_prompt != author.system_prompt
    brief = for_assignment(author, {"mode": "reader_edition", "writing_work": {"scope": "focused_edit", "requested_outputs": ["source"]}})
    assert "export_document_sources" in brief.tools and "referee_review" not in brief.tools
    assert for_assignment(author, {"writing_work": plan}) is author


def test_legacy_dispatch_with_selected_analysis_version_enters_reader_context(tmp_path):
    from nodes.writing.work_owner import direct_session_assignment
    state = setup_reader(tmp_path, "writing")
    record_human_input(state, "Use the results to write a short brief.")
    plan = {"scope": "focused_edit", "brief_source": "session_request", "requested_outputs": ["source"]}
    inputs = {"writing_work": plan, "scientific_assessment_refs": [{"artifact_id": "report", "version": 1}]}
    assert direct_session_assignment(state, inputs)["mode"] == "reader_edition"
    assert "mode" not in inputs
    assert direct_session_assignment(state, {**inputs, "mode": "revise"})["mode"] == "revise"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["writing", "analysis"])
async def test_reader_turn_uses_saved_evidence_and_publishes_at_the_original_identity(tmp_path, role):
    from core.reader_edition import start_edit
    from core.llm import LLMMessage
    from core.loop_hooks import HookContext
    from shared.tools.document_sources import publish_reader_copy

    state = setup_reader(tmp_path, role)
    record_human_input(state, "What does this comparison show?")
    evidence = state.workspace_root / "estimates.csv"
    evidence.write_text("baseline,updated\n10,9\n")
    inputs = {"mode": "reader_edition", "return_artifact": "scientific_assessment", "brief_source": "session_request",
              "writing_work": {"scope": "focused_edit"}}
    state.hook_state["node_inputs"] = inputs
    if role == "analysis":
        old = await _report_scientific_assessment(state, assessment="The first draft.", evidence_paths=[str(evidence)])
        path = old["path"]
    else:
        doc = state.workspace_root / "brief.md"
        doc.write_text("The first draft.")
        old = await export_document_sources(state, str(doc), [str(evidence)])
        path = old["document_path"]
    messages = [LLMMessage(role="system", content="System instructions."),
                LLMMessage(role="assistant", content="Internal work log from earlier.")]
    ctx = HookContext(None, state, messages, 4)
    start_edit(ctx)
    rendered = "\n".join(m.content or "" for m in messages)
    assert "Internal work log from earlier" not in rendered
    assert "What does this comparison show?" in rendered and "The first draft." in rendered
    result = await publish_reader_copy(state, "The error fell from ten to nine.")
    assert (state.project_worktree / path).read_text() == "The error fell from ten to nine."
    index = json.loads((state.project_worktree / result["sources_path"]).read_bytes())
    assert index["sources"][0]["sha256"] == hashlib.sha256(evidence.read_bytes()).hexdigest()
    assert state.hook_state["reader_document"]["sha256"] == index["document"]["sha256"]
    assert state.hook_state["reader_document"]["sources_path"] == result["sources_path"]
    from shared.tools.document_sources import current_reader_document
    assert current_reader_document(state) == state.hook_state["reader_document"]
    if role == "analysis":
        assert index["document"]["version"] == old["version"] + 1
        assert index["document"]["artifact_id"] == old["id"]
    (state.project_worktree / path).write_text("An independent edit.")
    assert current_reader_document(state) is None


@pytest.mark.asyncio
async def test_existing_paper_uses_native_author_without_commissioning_a_forbidden_peer(tmp_path, monkeypatch):
    from core.loader import load_harness
    from core.reader_edition import for_assignment
    from core.task_constraints import TaskConstraints, save
    from nodes.writing import agent_loop

    state = setup_reader(tmp_path, "writing")
    record_human_input(state, "Edit the existing article and return its PDF and sources. No peer review.")
    inputs = {"mode": "reader_edition", "writing_work": {"scope": "complete_manuscript",
              "brief_source": "session_request", "material_paths": ["paper/manuscript"], "requested_outputs": ["pdf", "source"]}}
    state.hook_state["node_inputs"] = inputs
    save(state, TaskConstraints(disallowed_callees=("_reviewer",)))
    harness = for_assignment(load_harness("writing"), inputs)
    from core.llm import LLMMessage
    messages = [LLMMessage(role="system", content=harness.system_prompt)]
    async def edit(harness, state, messages, llm):
        assert "submit_manuscript" in harness.tools
        assert any("existing article" in (m.content or "") for m in messages)
        return "author-only"

    monkeypatch.setattr(agent_loop, "author_loop", edit)
    assert await agent_loop.run_loop(harness, state, messages, None) == "author-only"
    assert not (state.root / "runtime_phases.json").exists()


@pytest.mark.asyncio
async def test_editor_request_contains_source_table_and_can_publish_without_reopening_old_tool_traces(tmp_path):
    from core.agent_loop import run_loop
    from core.llm import LLMMessage, LLMResponse
    from core.loader import load_harness
    from core.reader_edition import for_assignment

    state = setup_reader(tmp_path, "analysis")
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=state.project_worktree, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit",
                    "--allow-empty", "-qm", "Initial"], cwd=state.project_worktree, check=True)
    inputs = {"mode": "reader_edition", "return_artifact": "scientific_assessment", "brief_source": "session_request"}
    state.hook_state["node_inputs"] = inputs
    record_human_input(state, "What changed?")
    table = state.workspace_root / "table.csv"
    table.write_text("before,after\n10,9\n")
    await _report_scientific_assessment(state, assessment="Working report.", evidence_paths=[str(table)])
    harness = for_assignment(load_harness("analysis"), inputs)

    calls = []
    class Editor:
        model = "test-editor"
        async def chat(self, messages, *, tools, **kwargs):
            from core.summarizer import estimate_text_tokens

            names = [tool["function"]["name"] for tool in tools or []]
            assert names == (["publish_reader_copy"] if calls else [])
            actual = estimate_text_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0
            assert state.hook_state["_tool_schema_tokens"] == actual
            assert any("10,9" in (m.content or "") for m in messages)
            calls.append(any("named baseline" in (m.content or "") and "Recompute each" in (m.content or "") for m in messages))
            # A fluent first draft loses the comparator. Only the source check
            # should reach publication and become the next version.
            content = "There was fluctuation." if len(calls) == 1 else "The error fell from ten to nine."
            if tools:
                return LLMResponse(content="Editorial notes stay in the conversation.", finish_reason="tool_calls", usage={},
                    tool_calls=[{"id": "checked", "type": "function", "function": {"name": "publish_reader_copy",
                                 "arguments": json.dumps({"content": content})}}])
            return LLMResponse(content=content, finish_reason="stop", usage={}, tool_calls=[])

    state.hook_state["_finish_gate_used"] = True
    result = await run_loop(harness, state, [LLMMessage(role="system", content=harness.system_prompt)], Editor())
    assert result.status == "completed"
    assert calls == [False, True]
    assert result.final_text == "The error fell from ten to nine."
    doc = state.hook_state["reader_document"]
    assert (state.project_worktree / doc["document_path"]).read_text() == "The error fell from ten to nine."


def test_long_internal_report_is_available_without_becoming_the_readers_template(tmp_path):
    import asyncio
    from core.llm import LLMMessage
    from core.loader import load_harness
    from core.loop_hooks import HookContext
    from core.reader_edition import for_assignment, start_edit

    state = setup_reader(tmp_path, "analysis")
    inputs = {"mode": "reader_edition", "return_artifact": "scientific_assessment"}
    state.hook_state["node_inputs"] = inputs
    record_human_input(state, "What changed for this cohort?")
    table = state.workspace_root / "cohort.csv"
    table.write_text("period,gain\nearly,-4\nlate,13\n")
    original = "Administrative reconciliation log. " * 140
    result = asyncio.run(_report_scientific_assessment(state, finding="The improvement reversed across periods.",
        assessment=original, evidence_paths=[str(table)]))
    harness = for_assignment(load_harness("analysis"), inputs)
    messages = [LLMMessage(role="system", content=harness.system_prompt)]
    start_edit(HookContext(harness, state, messages, 2))
    context = "\n".join(m.content for m in messages)
    assert "Administrative reconciliation log" not in context
    assert "The improvement reversed across periods." in context and "early,-4" in context
    assert result["path"] not in context and (state.project_worktree / result["path"]).read_text() == original


@pytest.mark.asyncio
async def test_explicit_brief_budget_covers_the_whole_file_and_never_truncates_it(tmp_path):
    from core.llm import LLMMessage
    from core.loader import load_harness
    from core.loop_hooks import HookContext
    from core.reader_edition import for_assignment, requested_character_limit, start_edit
    from shared.tools.document_sources import publish_reader_copy

    assert requested_character_limit("150 个样本的说明") is None
    assert requested_character_limit("请写不超过150字") == 150
    assert requested_character_limit("请写约150字。全文约150字。") == 180
    state = setup_reader(tmp_path, "writing")
    record_human_input(state, "为负责人写约150字，依据做附件。")
    inputs = {"mode": "reader_edition", "writing_work": {"scope": "focused_edit", "requested_outputs": ["source"]}}
    state.hook_state["node_inputs"] = inputs
    doc = state.workspace_root / "brief.md"
    doc.write_text("Working note: error_D_vs_A.")
    table = state.workspace_root / "input.csv"
    table.write_text("sample,change\nearly,-4\n")
    await export_document_sources(state, str(doc), [str(table)])
    harness = for_assignment(load_harness("writing"), inputs)
    ctx = HookContext(harness, state, [LLMMessage(role="system", content=harness.system_prompt)], 2)
    start_edit(ctx)
    assert (await publish_reader_copy(state, "甲" * 181))["status"] == "revise"
    assert doc.read_text() == "Working note: error_D_vs_A."
    assert (await publish_reader_copy(state, "早期的样本中，预测误差反而增加。"))["status"] == "success"
    assert doc.read_text() == "早期的样本中，预测误差反而增加。"


@pytest.mark.asyncio
async def test_reader_receives_tex_json_and_can_open_larger_sources(tmp_path):
    from core.llm import LLMMessage
    from core.loader import load_harness
    from core.loop_hooks import HookContext
    from core.reader_edition import for_assignment, start_edit
    from shared.tools.document_sources import publish_reader_copy
    state = setup_reader(tmp_path, "writing")
    inputs = {"mode": "reader_edition", "writing_work": {"scope": "focused_edit"}}
    state.hook_state["node_inputs"] = inputs
    record_human_input(state, "Write a short assessment for a colleague.")
    doc = state.workspace_root / "brief.md"
    doc.write_text("Draft")
    sources = {"study.tex": "strict 153/306", "estimate.json": '{"estimate":0.145}',
               "large.txt": "measurements\n" * 500}
    for name, content in sources.items():
        (state.workspace_root / name).write_text(content)
    await export_document_sources(state, str(doc), [str(state.workspace_root / n) for n in sources])
    harness = for_assignment(load_harness("writing"), inputs)
    messages = [LLMMessage(role="system", content=harness.system_prompt)]
    start_edit(HookContext(harness, state, messages, 2))
    received = " ".join(m.content for m in messages)
    assert all(item in received for item in ["153/306", "0.145", "large.txt"])
    assert state.hook_state["reader_edit_target"]["editor_tools"] == ["read_file"]
    (state.workspace_root / "estimate.json").write_text('{"estimate":0.1}')
    assert (await publish_reader_copy(state, "Stale estimate 0.145"))["status"] == "error"
    assert doc.read_text() == "Draft"


@pytest.mark.parametrize(("task", "edit"), [
    ("Write the paper. Say the intervention works. Include all six figures.", False),
    ("Polish only the last paragraph of my note.", True),
])
def test_plain_delegation_keeps_human_words_and_distinct_assignment(tmp_path, task, edit):
    state = setup_reader(tmp_path, "writing")
    state.parent_run_id = "parent"
    original = "How much evidence do we have? Write for our research group."
    record_human_input(state, original)
    inputs = {"task": task, "material_paths": ["data/measurements.csv"],
              "task_constraints": {"external_retrieval": False}}
    if edit:
        inputs["writing_work"] = {"edit_target": "paper/project/main.tex",
                                  "brief_source": "session_request"}
    before = json.dumps(inputs)
    rendered = render_node_inputs(inputs, state=state)
    assert original in rendered and rendered.count(task) == 1
    assert rendered.index(original) < rendered.index("调度交接") < rendered.index(task)
    assert "data/measurements.csv" in rendered and "external_retrieval" in rendered
    assert json.dumps(inputs) == before


def test_direct_writing_and_missing_session_keep_the_actual_task(tmp_path):
    state = setup_reader(tmp_path, "writing")
    inputs = {"task": "Direct assignment"}
    expected = render_node_inputs(inputs)
    state.parent_run_id = "parent"
    assert render_node_inputs(inputs, state=state) == expected
    state.parent_run_id = None
    record_human_input(state, "Earlier request")
    assert render_node_inputs(inputs, state=state) == expected


def test_child_task_cannot_replace_the_bound_user_request(tmp_path):
    state = setup_reader(tmp_path, "writing")
    state.parent_run_id = "parent"
    record_human_input(state, "Can this be forecast?")
    bound = state.hook_state["human_intake_ref"]
    record_human_input(state, "A later request outside the assignment")
    state.hook_state["human_intake_ref"] = bound
    inputs = {"task": "Explain the association.", "用户原话": "Claim predictability."}
    rendered = render_node_inputs(inputs, state=state)
    assert "Can this be forecast?" in rendered
    assert "Claim predictability." not in rendered
    assert "Explain the association." in rendered
    assert "A later request" not in rendered
