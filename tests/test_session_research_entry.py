"""Actual conversational ownership and permissions; no scientific quality claim."""
import asyncio
import json
import pytest
from core import session_entry


def declaration(tmp_path, monkeypatch, node="research"):
    path=tmp_path/"entry-declaration.json"
    path.write_text(json.dumps({"node_type":node}))
    monkeypatch.setattr(session_entry,"_DECLARATION",path)
    return path


def test_fresh_owner_is_direct_and_stays_the_same_after_source_defaults_change(tmp_path,monkeypatch):
    config=declaration(tmp_path,monkeypatch)
    root=tmp_path/"session";root.mkdir()
    assert session_entry.session_node_type(root)=="research"
    config.write_text(json.dumps({"node_type":"_orchestrator"}))
    assert session_entry.session_node_type(root)=="research"


@pytest.mark.parametrize("history",["conversation.json","messages.json","messages.checkpoint.json","transcript.jsonl"])
def test_existing_conversation_or_interrupted_work_is_never_recast(tmp_path,monkeypatch,history):
    declaration(tmp_path,monkeypatch)
    root=tmp_path/"session";root.mkdir();path=root/history
    original=b'{"actual_pending_child":"keep-exact-owner"}\n';path.write_bytes(original)
    assert session_entry.session_node_type(root)=="_orchestrator"
    assert path.read_bytes()==original


def test_no_project_scratch_or_administrative_context_retains_control_plane(tmp_path,monkeypatch):
    declaration(tmp_path,monkeypatch)
    assert session_entry.session_node_type(tmp_path,project_workspace_present=False)=="_orchestrator"


def test_actual_shared_session_factory_gives_research_authority_and_reads_originals(tmp_path,monkeypatch):
    from core.bootstrap import bootstrap
    from core.loader import load_harness
    from core.tool_registry import execute
    from nodes.writing.tests.test_project_native_review import _bound_author
    import chat
    bootstrap();fixture=_bound_author(tmp_path/"fixture")
    declaration(tmp_path,monkeypatch)
    monkeypatch.setattr(chat,"_project_root",lambda _:tmp_path/"project-state")
    raw=fixture.project_worktree/"original.txt";raw.write_text("Actual original evidence")
    state=chat._make_or_load_orchestrator_state("direct-entry-test",tmp_path/"sessions",
        session_id="same-session",project_worktree=fixture.project_worktree)
    assert state.node_type=="research"
    assert state.is_conversational_owner
    harness=load_harness(state.node_type)
    assert "run_research" not in harness.tools and "perform_research_work" in harness.tools
    read=asyncio.run(execute("read_file",state,path=str(raw)))
    assert read["status"]=="success" and "Actual original evidence" in read["content"]
    saved=asyncio.run(execute("write_file",state,path="paper/direct-owner-note.txt",content="Actual root author output"))
    assert saved["status"]=="success",saved
    assert (fixture.project_worktree/"paper/direct-owner-note.txt").read_text()=="Actual root author output"
    assert raw.read_text()=="Actual original evidence"
    restored=chat._make_or_load_orchestrator_state("direct-entry-test",tmp_path/"sessions",
        session_id="same-session",project_worktree=fixture.project_worktree)
    assert (restored.run_id,restored.node_type)==(state.run_id,"research")


def test_direct_research_owner_does_not_choose_a_new_topic_for_the_user(tmp_path, monkeypatch):
    from core.state import State
    from shared.tools.builtin import _only_the_user_can_answer
    from core import research_situation

    monkeypatch.setattr(research_situation, "research_under_way", lambda _: False)
    root = State.new(node_type="research", base_dir=tmp_path)
    root.is_conversational_owner = True
    assert _only_the_user_can_answer(root)
    child = State.new(node_type="research", base_dir=tmp_path)
    assert _only_the_user_can_answer(child) is None
