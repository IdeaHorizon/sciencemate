"""Two native review rounds with the actual App-length research session ID."""
import asyncio
import pytest

from core.ledger import sha256_text
from core.loader import load_harness
from core.review_revision import native_critique
from core.state import State
from nodes.writing.tests.test_author_delivery import _rendered, _native_reviewer
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tools import w_referee
from nodes.writing.tools.w_common import manuscript_dir


def test_revision_keeps_prior_subject_bytes_readable_by_a_new_native_reviewer(tmp_path, monkeypatch):
    import chat
    fixture = _bound_author(tmp_path/"fixture", "research")
    monkeypatch.setattr(chat, "_project_root", lambda _: tmp_path/"project-state")
    author = chat._make_or_load_orchestrator_state("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", tmp_path/"sessions",
        session_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", project_worktree=fixture.project_worktree)
    author.hook_state["_callable_nodes"] = list(load_harness("research").callable_nodes)
    assert len(author.run_id) > 60
    _rendered(author)
    _native_reviewer(author, monkeypatch, child_id="actual-first-reviewer", critique_name="first-review",
                     score=None, visual=False)
    first = asyncio.run(w_referee._referee_review(author, focus="Initial independent review"))
    assert first["status"] == "success", first
    original = author.read_artifact(first["subject_artifact_id"])
    path = manuscript_dir(author)/"sections/results.tex"
    path.write_text(path.read_text()+"\nActual revised argument and scope.\n")
    _rendered(author)
    _native_reviewer(author, monkeypatch, child_id="actual-second-reviewer", critique_name="second-review",
                     score=None, visual=False)
    second = asyncio.run(w_referee._referee_review(author, focus="Verify the actual revision"))
    assert second["status"] == "success", second
    assert first["subject_artifact_id"] != second["subject_artifact_id"]
    reader = State.new("_reviewer", author.root.parent, project_id=author.project_id,
                       project_worktree=author.project_worktree)
    prior_record, prior_native = native_critique(reader, first["critique_artifact_id"])
    assert prior_native["review_subject"]["content_hash"] == sha256_text(original["content"])
    assert reader.read_artifact(first["subject_artifact_id"])["content"] == original["content"]
    assert reader.read_artifact(second["subject_artifact_id"])["version"] == 1
