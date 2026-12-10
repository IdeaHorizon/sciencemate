"""A premature response must not fabricate an actual reviewable manuscript."""
import json
import shutil
from types import ModuleType

import pytest

from core.llm import LLMResponse
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, WorkScript, response


@pytest.mark.asyncio
async def test_missing_draft_continues_the_same_author_before_any_scientific_child(tmp_path, monkeypatch):
    from core.cancellation import current_state
    from shared.tools.run_node import _run_node_tool
    import sys
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    shutil.rmtree(parent.project_worktree / "paper/manuscript")

    class Premature(WorkScript):
        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type != "writing":
                return await super().chat(messages, **kwargs)
            self.author_calls.append((state.run_id, state.hook_state["_current_turn"]))
            n = len(self.author_calls)
            if n == 1:
                return response(text="Figures are ready. Now the manuscript.")
            if n == 2:
                assert self.reviewer_calls == []
                assert "still drafting" in "\n".join(m.content or "" for m in messages)
                return response("write_file", {"path": "manuscript/sections/argument.tex", "content":
                    r"\section{Question} This lifecycle fixture asks how a saved source reaches the reader. "
                    r"\section{Definitions} All statements here describe engineering fixture behavior only. "
                    r"\section{Answer} The actual source is retained; no scientific finding is asserted."}, call_id="write-actual-source")
            if n == 3:
                return response("submit_manuscript", {"source_only": True}, call_id="save-actual-source")
            return response(text="The requested author segment is complete.")

    service = ModuleType("nodes.writing.visual_work")
    async def unavailable(state, *, phase_key):
        return {"status": "unavailable", "pages_observed": [], "reason": "No PDF in this lifecycle test"}
    service.inspect_final_document = unavailable
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", service)
    script = Premature(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **k: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    assert len({run for run, _ in script.author_calls}) == 1
    assert len(set(script.reviewer_calls)) == 1
    root = parent.root.parent / result["child_run_id"]
    work = json.loads((root / "writing_execution.json").read_text())
    assert work["draft_attempt"] == 1 and work["stage"] == "done"
    assert work["draft_structure_observation"]["body_characters_approx"] > 0
    assert work["delivery"]["delivery_format"] == "source_only"
    events = [json.loads(line) for line in (root / "transcript.jsonl").read_text().splitlines()]
    missing = next(i for i, e in enumerate(events) if e.get("event") == "writing_draft_not_yet_present")
    read = next(i for i, e in enumerate(events) if e.get("event") == "runtime_phase_prepared")
    assert missing < read


@pytest.mark.asyncio
async def test_repeated_promise_without_source_stops_without_review_or_fresh_budget(tmp_path, monkeypatch):
    from shared.tools.run_node import _run_node_tool
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    shutil.rmtree(parent.project_worktree / "paper/manuscript")
    calls = []
    class Promise:
        async def chat(self, messages, **kwargs):
            from core.cancellation import current_state
            state = current_state()
            calls.append((state.node_type, state.run_id))
            assert state.node_type == "writing" and len(calls) <= 3
            return LLMResponse(content="Next I will write the complete manuscript.", tool_calls=[], finish_reason="stop", usage={})
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **k: Promise())
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["child_status"] == "failed", result
    root = parent.root.parent / result["child_run_id"]
    work = json.loads((root / "writing_execution.json").read_text())
    assert work["stage"] == "stopped" and work["used_turns"] == 3
    assert not (root / "runtime_phases.json").exists()
    assert len(set(calls)) == 1


@pytest.mark.asyncio
async def test_requested_pdf_uses_only_real_body_and_one_compile_for_each_saved_source(tmp_path, monkeypatch):
    from core import tool_registry
    from nodes.writing.agent_loop import _render_requested_pdf
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.tools.w_common import manuscript_dir

    state = _bound_author(tmp_path)
    entry = manuscript_dir(state) / "main.tex"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(r"\documentclass{article}\begin{document}\end{document}")
    work = {}
    calls = []
    async def invoke(name, current, **kwargs):
        assert name == "render_manuscript" and current is state
        calls.append(entry.read_text())
        return {"status": "error", "error": "Compilation failed"}
    monkeypatch.setattr(tool_registry, "execute", invoke)
    state.hook_state["_node_work_owner"] = {"requested_pdf": True}
    await _render_requested_pdf(state, work)
    assert not calls
    entry.write_text(r"\documentclass{article}\begin{document}An actual saved passage.\end{document}")
    state.hook_state["_node_work_owner"]["requested_pdf"] = False
    await _render_requested_pdf(state, work)
    assert not calls
    state.hook_state["_node_work_owner"]["requested_pdf"] = True
    await _render_requested_pdf(state, work)
    await _render_requested_pdf(state, work)
    assert len(calls) == 1 and work["delivery_render_attempt"]["status"] == "error"
    entry.write_text(entry.read_text().replace("saved passage", "revised passage"))
    await _render_requested_pdf(state, work)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["ready", "compile_error", "compile_times_out", "expired", "source_requested"])
async def test_closeout_returns_existing_work_with_only_a_bounded_requested_build(tmp_path, monkeypatch, scenario):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from core.loader import load_harness
    from nodes.writing import agent_loop, work_owner
    from nodes.writing.tests.test_project_native_review import _bound_author

    state = _bound_author(tmp_path)
    harness = load_harness("writing")
    owner = work_owner.accept_owner(state, {"writing_work": {"scope": "complete_manuscript"}})
    agent_loop._load(state, owner, harness)
    state.hook_state["_node_work_owner"] = {"requested_pdf": scenario != "source_requested"}
    clock = datetime.now(timezone.utc)
    seconds = -1 if scenario == "expired" else 0.12 if scenario == "compile_times_out" else 20
    state.research_deadline = {"closeout_at": (clock - timedelta(seconds=2)).isoformat(),
                               "deadline_at": (clock + timedelta(seconds=seconds)).isoformat()}
    actions = []
    async def render(current, work):
        actions.append("start_build")
        if scenario == "compile_times_out":
            try:
                await asyncio.sleep(5)
            finally:
                actions.append("stopped_build")
        if scenario == "compile_error":
            raise OSError("compiler unavailable")
        work["paired"] = True
    async def export(current, work):
        actions.append("export_pair" if work.get("paired") else "export_source")
        return {"status": "success", "review_status": "unverified"}
    monkeypatch.setattr(agent_loop, "_render_requested_pdf", render)
    monkeypatch.setattr(agent_loop, "_export_actual", export)
    await agent_loop.export_at_research_deadline(state, harness)
    assert actions == {
        "ready":["start_build", "export_pair"], "compile_error":["start_build", "export_source"],
        "compile_times_out":["start_build", "stopped_build", "export_source"],
        "expired":["export_source"], "source_requested":["export_source"],
    }[scenario]
