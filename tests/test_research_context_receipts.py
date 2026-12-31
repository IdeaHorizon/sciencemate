"""A session can return to a prior research context without mixing its receipts."""

import json
from types import SimpleNamespace

import pytest

import chat
from core import child_dispatch, context_view
from core.agent_loop import _persist_messages_checkpoint
from core.conversation_store import conversation_path, restore_recorded_tool_results
from core.ledger import LEDGER_RELATIVE
from core.llm import LLMMessage
from core.paths import research_scope
from shared.tools.library.tool_results import read_tool_result


@pytest.fixture
def focus(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))

    def open_study(key):
        state = chat._make_or_load_orchestrator_state("project", tmp_path / "runs", session_id="chat")
        if key:
            state.project_worktree = tmp_path / key
            marker = state.project_worktree / ".research/workspace.json"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"version": 1, "project_id": "project", "workspace_id": key}))
            state.hook_state["_conversation_workspace"] = key
        return state

    return open_study


def archive(state, text):
    view = context_view.get(state)
    view.note_result(tool_name="read_file", args={"path": "data.csv"}, tool_call_id="read",
                     content=text, turn=1, replayable=True)
    original = view.entries["read"]["result_ref"]
    archive_ref = view.archive_history([LLMMessage(role="user", content=text)], turn=1)
    index = view.history_index_ref()
    assert original and archive_ref and index
    assert json.loads(view.read_result(index)["content"]) == [
        {"turn": 1, "result_ref": archive_ref, "total_chars": view.read_result(archive_ref)["total_chars"]}
    ]
    return original, archive_ref, index


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_study_receipts_and_compression_index_survive_only_their_own_restart(focus, version, monkeypatch):
    monkeypatch.setattr(context_view.ContextView, "_reference_version", lambda self: version)
    legacy = focus(None)
    prior = archive(legacy, "legacy")
    a = focus("A")
    first = archive(a, "study-A")
    b = focus("B")
    second = archive(b, "study-B")
    assert a.root == b.root == legacy.root
    assert (a.root / "tool_results.jsonl").exists()
    assert (conversation_path(a).parent / "tool_results.jsonl").exists()
    for key, expected, foreign in [("B", second, [*prior, *first]), ("A", first, [*second, *prior]),
                                   (None, prior, [*first, *second])]:
        state = focus(key)
        view = context_view.get(state)
        assert view.history_index_ref() == expected[-1]
        content = f"study-{key}" if key else "legacy"
        assert view.recover("read_file", {"path": "data.csv"}) == content
        assert (await read_tool_result(state, expected[0]))["content"] == content
        assert content in (await read_tool_result(state, expected[1]))["content"]
        for ref in foreign:
            assert (await read_tool_result(state, ref))["status"] == "error"
        # The older dynamic catalogue interface must enforce the same boundary.
        locator = ":".join(foreign[0].split(":")[:2])
        assert (await read_tool_result(state, f"history:{locator}"))["status"] == "error"


@pytest.mark.asyncio
async def test_switch_invalidates_live_receipts_even_if_a_state_object_is_reused(focus):
    state = focus("A")
    ref = archive(state, "same")[0]
    state.hook_state["_conversation_workspace"] = "B"
    state.project_worktree = focus("B").project_worktree
    assert not context_view.get(state).entries
    assert (await read_tool_result(state, ref))["status"] == "error"
    # Identical output at identical offsets must still be different receipts.
    assert archive(state, "same")[0] != ref


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect", ["directory", "symlink", "hardlink"])
async def test_redirected_study_logs_are_rejected(focus, redirect):
    a, b = focus("A"), focus("B")
    ref = archive(a, "study-A")[0]
    source = conversation_path(a).parent / "tool_results.jsonl"
    target = conversation_path(b).parent / "tool_results.jsonl"
    try:
        if redirect == "directory":
            target.parent.symlink_to(source.parent, target_is_directory=True)
        else:
            target.parent.mkdir()
            if redirect == "symlink":
                target.symlink_to(source)
            else:
                target.hardlink_to(source)
    except PermissionError as exc:
        pytest.skip(f"Link creation not permitted on this host: {exc}")
    assert (await read_tool_result(b, ref))["status"] == "error"
    with pytest.raises(ValueError, match="redirected"):
        context_view.get(b).history_index_ref()


@pytest.mark.parametrize("event", ["tool_result", "tool_result_recovered"])
def test_crash_recovery_matches_study_even_when_call_ids_repeat(focus, event):
    def restore(key):
        messages = [LLMMessage(role="assistant", content="", tool_calls=[
            {"id": "repeated", "function": {"name": "read_file", "arguments": "{}"}}
        ])]
        restore_recorded_tool_results(focus(key), messages, turn=1)
        return [m.content for m in messages if m.role == "tool"]

    for key in (None, "A", "B"):
        focus(key).append_transcript(event, name="read_file", tool_call_id="repeated", content=str(key))
    assert restore("C") == []
    assert restore("A") == ["A"]
    assert restore("B") == ["B"]
    assert restore(None) == ["None"]


@pytest.mark.asyncio
async def test_interrupted_decisions_keep_their_own_child_and_authorization(focus, monkeypatch):
    from shared.tools.library.decision_package import _recover_decision_dispatch

    arguments = {"action": "revise", "producing_run_id": "producer"}
    messages = [LLMMessage(role="assistant", tool_calls=[{
        "id": "call", "type": "function", "function": {
            "name": "present_decision_package", "arguments": json.dumps(arguments),
        },
    }])]
    for key in (None, "A", "B"):
        state = focus(key)
        state.hook_state["_current_tool_call_id_being_executed"] = "call"
        _persist_messages_checkpoint(state, messages, turn=1)
        child_dispatch.prepare(state, {
            "dispatch_id": f"dispatch-{key}", "node_type": "observation", "requested_inputs": {},
        })
        child = SimpleNamespace(node_type="observation", run_id=f"child-{key}")
        child_dispatch.bind(state, f"dispatch-{key}", child)

    async def resume(payload, **kwargs):
        return {"result": {"status": "pause", "dispatch": payload["_resume_dispatch_id"]}}

    monkeypatch.setattr("shared.tools.run_node._recover_run_node", resume)
    for key in ("B", "A", None):
        state = focus(key)
        assert child_dispatch.load(state, "call")[0]["child_run_id"] == f"child-{key}"
        # The other study's authorization was recorded later than this checkpoint.
        assert await _recover_decision_dispatch(arguments, state=state, tool_call_id="call") is None
        state.append_transcript("decision_action_authorized", producing_run_id="producer",
                                chosen_action="revise", authorized_target_node="observation")
        result = await _recover_decision_dispatch(arguments, state=state, tool_call_id="call")
        assert result["result"]["dispatch"] == f"dispatch-{key}"


@pytest.mark.parametrize("children", [False, True])
def test_progress_counts_only_current_study_runs_and_ledger(focus, children):
    a, b = focus("A"), focus("B")

    def progress():
        return chat._continuous_progress_fingerprint(b, include_children=children)

    def summary(study, name):
        directory = study.root.parent / name
        directory.mkdir()
        if scope := research_scope(study):
            (directory / ".research-scope").write_text(scope)
        (directory / "summary.json").write_text(json.dumps({
            "project_id": study.project_id, "parent_run_id": study.run_id,
            "node_type": "experiment", "status": "completed",
        }))

    before = progress()
    summary(a, "other-study")
    summary(focus(None), "legacy")
    b.project_root.mkdir(parents=True, exist_ok=True)
    (b.project_root / "research_ledger.jsonl").write_text("{}")
    (b.root / "records.jsonl").write_text("{}")
    assert progress() == before
    summary(b, "this-study")
    own = progress()
    assert own != before
    ledger = b.project_worktree / LEDGER_RELATIVE
    ledger.parent.mkdir(parents=True)
    ledger.write_text("{}")
    assert progress() != own


def test_deep_study_snapshots_and_receipts_share_the_native_io_root(tmp_path, monkeypatch):
    """Exercise the Windows default layout even on hosts without MAX_PATH."""
    from hashlib import sha256
    from uuid import uuid4

    from core.agent_loop import load_messages_checkpoint
    from core.conversation_store import checkpoint_path, load_conversation, save_conversation
    from core.state import State
    from shared.lib import filesystem

    project, session = str(uuid4()), str(uuid4())
    run_id = f"orchestrator__{project}__session__{session}"
    root = (tmp_path / "AppData/Local/afs/project-worktrees" / project[:12]
            / "runtime" / session[:12] / "runs" / run_id)
    scope = "research-1"
    relative = "contexts/" + sha256(scope.encode()).hexdigest()
    assert len(str(root / relative / "messages_checkpoint.json")) > 260

    # Emulate native path conversion with an alternate root on non-Windows.
    # Windows uses the real extended path, even when long paths are disabled.
    native = filesystem.io_path(root)
    if native == root:
        native = tmp_path / "native"
        monkeypatch.setattr(filesystem, "io_path", lambda path: native / path.relative_to(root))
    else:
        assert str(native).startswith("\\\\?\\")

    def reopen():
        state = State(run_id=run_id, node_type="_orchestrator", root=root, project_id=project)
        state.hook_state["_conversation_workspace"] = scope
        return state

    state = reopen()
    messages = [LLMMessage(role="user", origin="caller", content="study")]
    save_conversation(state, messages)
    assert conversation_path(state).parent == native / relative
    assert load_conversation(reopen())[0].content == "study"
    _persist_messages_checkpoint(state, messages, turn=3)
    assert checkpoint_path(state).parent == native / relative
    assert load_messages_checkpoint(reopen())[1] == 3
    archive(state, "result")
    assert context_view.get(reopen()).recover("read_file", {"path": "data.csv"}) == "result"
    assert (native / relative / "tool_results.jsonl").exists()


@pytest.mark.parametrize(("native", "identity"), [
    (r"\\?\C:\研究\tool_results.jsonl", r"C:\研究\tool_results.jsonl"),
    (r"\\?\UNC\host\share\tool_results.jsonl", r"\\host\share\tool_results.jsonl"),
])
def test_windows_io_prefix_does_not_change_existing_receipt_identity(monkeypatch, native, identity):
    from shared.lib import filesystem

    monkeypatch.setattr(filesystem, "_WINDOWS", True)
    assert filesystem.resolved_path(SimpleNamespace(resolve=lambda: native)) == identity
