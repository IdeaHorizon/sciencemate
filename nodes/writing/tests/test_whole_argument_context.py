"""Real source/snapshot/scope contracts; not scientific-quality evaluation."""
import asyncio
import hashlib
import json
import pytest

from nodes.writing.tests.test_claim_context import _state
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_rebuttable_review import _reviewer
from nodes.writing.tools.w_argument_context import _read_argument_context
from nodes.writing.tools.w_claims import build_final_claim_targets, read_claim_context
from nodes.writing.tools.w_review_scope import build_review_request
from shared.tools.builtin import _read_artifact


def test_whole_context_keeps_methods_and_paginates_exact_source_without_claim_duplication(tmp_path):
    state, _, manuscript = _state(tmp_path)
    path = manuscript / "main.tex"
    original = path.read_text().replace("\\end{document}",
        "\\section{Methods}\nAn independent unit is a batch, not its repeated measurements.\n"
        "The estimator uses the same denominator in both groups.\n" + "remaining methods\n" * 200 + "\\end{document}")
    path.write_text(original)
    pieces, offset = [], 0
    while True:
        result = asyncio.run(_read_argument_context(state, offset=offset, max_chars=1000))
        assert result["status"] == "success"
        pieces.extend(item["content"] for item in result["manuscript"])
        for item, observation in zip(result["manuscript"], result["_source_observations"]):
            assert observation["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
            assert original[item["offset"]:item["offset"] + len(item["content"])] == item["content"]
            assert observation["role"] == "manuscript"
        if result["next_offset"] is None:
            break
        assert result["next_offset"] > offset
        offset = result["next_offset"]
    assert "".join(pieces) == original
    assert any(h["heading"] == "Methods" for h in result["sources"][0]["headings"])
    assert state.hook_state["writing_argument_navigation"]["next_offset"] is None


def test_reviewer_reads_exact_frozen_argument_after_working_source_changes(tmp_path):
    author = _bound_author(tmp_path)
    frozen = "\\section{Methods}\nThe original estimator.\n\\section{Results}\nThe original observation.\n"
    context = {"prior_concerns": [{"title": "Check estimator denominator"}]}
    subject = author.save_artifact("manuscript", "whole_argument", frozen,
                                   metadata={"deliverable": False, "revision_context": context})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"]}
    live = author.project_worktree / "paper/manuscript/sections/results.tex"
    live.write_text("A later result must not replace the frozen review subject.")
    result = asyncio.run(_read_argument_context(reviewer))
    assert result["status"] == "success"
    assert "".join(item["content"] for item in result["manuscript"]) == frozen
    actual = author.read_artifact(subject["id"])
    assert result["subject"]["content_hash"] == actual["content_hash"]
    assert result["subject"]["version"] == actual["version"]
    prior = asyncio.run(_read_artifact(reviewer, **result["subject"]["revision_context_locator"]))
    assert json.loads(prior["content"]) == context
    assert "later result" not in str(result)


def test_analyst_reads_same_selected_multifile_project_from_its_own_workspace(tmp_path):
    from core.loader import load_harness
    from core.project_workspace import resolve_tool_path, ProjectWorkspaceError
    from core.state import State
    from core.tool_registry import execute
    from nodes.writing.tools.w_project import _configure_manuscript_project

    author, paper, scaffold = _state(tmp_path)
    original = author.project_worktree / "sources/article"
    original.mkdir()
    main = original / "letter.tex"
    main.write_text(r"\documentclass{article}\begin{document}\input{methods}\end{document}")
    methods = "\\section{Methods}\n" + "An observation is a batch.\n" * 130
    (original / "methods.tex").write_text(methods)
    selected = asyncio.run(_configure_manuscript_project(author, source_path=str(original)))
    assert selected["status"] == "success"
    analyst = State(run_id="analyst", node_type="analysis", root=author.root.parent / "analyst",
                    project_worktree=author.project_worktree, workspace_root=author.project_worktree / "plan")
    assert "read_argument_context" in load_harness("analysis").tools
    one = asyncio.run(execute("read_argument_context", analyst, max_chars=1000))
    assert one["status"] == "success" and one["next_offset"] == 1000
    rest = asyncio.run(execute("read_argument_context", analyst, offset=1000, expected_revision=one["revision"]))
    assert rest["revision"] == asyncio.run(_read_argument_context(author))["revision"]
    content = "".join(row["content"] for result in [one, rest] for row in result["manuscript"])
    assert content == main.read_text() + methods
    assert read_claim_context(analyst)["targets"] == build_final_claim_targets(author)
    assert read_claim_context(analyst)["working_argument"]["content"] == (paper / "argument.md").read_text()
    assert (scaffold / "main.tex").exists()
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(analyst, one["subject"]["main_entry"], write=True)


def test_reviewer_default_passages_come_from_its_assigned_version(tmp_path):
    author = _bound_author(tmp_path)
    frozen = build_final_claim_targets(author)
    assert frozen
    subject = author.save_artifact("manuscript", "selected_claims", "Joined manuscript at review.",
                                   metadata={"quality_status": "review_snapshot", "final_claim_targets": frozen})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"]}
    live = author.project_worktree / frozen[0]["location"]["path"]
    live.write_text("Later wording during another revision.")
    (author.project_worktree / "paper/argument.md").write_text("Another author's current decision.")
    default = read_claim_context(reviewer)
    assert default["targets"] == frozen
    assert default["review_subject"]["content_hash"] == author.read_artifact(subject["id"])["content_hash"]
    assert "working_argument" not in default
    explicit = read_claim_context(reviewer, targets=[str(live)])["targets"][0]
    assert explicit["content"] == live.read_text() and explicit["selection"] == "explicit_project_file"


def test_initial_auto_priority_is_whole_argument_but_explicit_focused_stays_local(tmp_path):
    state, paper, _ = _state(tmp_path)
    arguments = dict(focus="Which inference is most vulnerable?", paths=["paper/manuscript/main.tex"],
        target_ids=None, targets=[], render={}, evidence={}, revision_context=None,
        snapshot_dir=paper / "review_snapshots", content="Current fixture manuscript")
    assert build_review_request(state, scope="auto", **arguments)["kind"] == "full"
    assert build_review_request(state, scope="focused", **arguments)["kind"] == "focused"


def test_no_fake_argument_is_created_before_an_actual_manuscript_exists(tmp_path):
    state, _, manuscript = _state(tmp_path)
    (manuscript / "main.tex").unlink()
    result = asyncio.run(_read_argument_context(state))
    assert result["manuscript"] == [] and result["total_chars"] == 0
    assert not list(manuscript.glob("*.tex"))


def test_pagination_detects_edited_text_instead_of_mixing_manuscript_versions(tmp_path):
    state, _, manuscript = _state(tmp_path)
    first = asyncio.run(_read_argument_context(state, max_chars=1000))
    path = manuscript / "main.tex"
    path.write_text(path.read_text() + "\nA later revised Methods definition.\n")
    second = asyncio.run(_read_argument_context(state, offset=1000, expected_revision=first["revision"]))
    assert second["status"] == "changed" and second["revision"] != first["revision"]
    assert "manuscript" not in second


@pytest.mark.parametrize("late_methods", [False, True])
def test_reviewer_whole_argument_and_methods_survive_real_compaction(tmp_path, late_methods):
    from dataclasses import replace
    from core import summarizer
    from core.llm import LLMMessage, framework_notice_body
    from core.loader import load_harness
    from core.loop_hooks import HookContext, get_loop_hook, run_on_turn_start, run_on_turn_end
    from nodes.writing.tests.test_source_context_compaction import _append_read, ArithmeticOnlySummary

    author = _bound_author(tmp_path)
    methods = "\\section{Methods}\nThe independent unit is one batch; repeats are not new units.\n"
    results = "\\section{Results}\nThe comparison has an explicitly conditional interpretation.\n"
    frozen = (results + "An uninterpreted earlier paragraph.\n\n" * 600 + methods
              if late_methods else methods + results)
    subject = author.save_artifact("manuscript", "preserved_whole_argument", frozen,
                                   metadata={"deliverable": False})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"]}
    harness = load_harness("_reviewer")
    harness.max_context_tokens, harness.max_output_tokens = 12000, 1000
    harness.summarizer = replace(harness.summarizer, strategy="llm", keep_last_n_turns=2)
    hooks = [get_loop_hook("writing_source_context")]
    messages = [LLMMessage(role="user", content="Review the actual whole argument.")]
    result = asyncio.run(_read_argument_context(reviewer))
    _append_read(reviewer, messages, result, tool="read_argument_context", args={"offset": 0})
    asyncio.run(run_on_turn_end(hooks, HookContext(harness, reviewer, messages, 1)))
    for i in range(10):
        messages.append(LLMMessage(role="assistant", content=f"Later check{i}: " + "Review arithmetic. " * 1800))
    messages.extend(asyncio.run(run_on_turn_start(hooks, HookContext(harness, reviewer, messages, 11))))
    compacted = asyncio.run(summarizer.run_summarizer(harness, reviewer, messages,
        ArithmeticOnlySummary(), 11, summarizer.estimate_tokens(messages)))
    retained = "\n".join(framework_notice_body(m) for m in compacted if m.context_slot == "writing_source_context")
    assert "The independent unit is one batch; repeats are not new units." in retained
    assert "The comparison has an explicitly conditional interpretation." in retained, [(row["offset"], row["content"][:120]) for row in json.loads(retained.partition("\n")[2])["source_excerpts"]]
    assert '"role": "manuscript_read"' in retained
    assert len(compacted) < len(messages)
