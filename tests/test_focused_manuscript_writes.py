"""A focused excerpt is a byte witness for a local edit, not a full draft read."""

import pytest

from core.harness import NodeHarness
from core.loop_hooks import HookContext
from nodes.writing import revision_progress
from nodes.writing.tests.test_revision_progress import BEFORE, _copy
from shared.tools import builtin


def _focus(state):
    ctx = HookContext(NodeHarness(node_type="writing"), state, [], 1)
    return revision_progress.begin(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_whole_file_replacement_uses_a_read_of_the_selected_draft(tmp_path, ambiguous):
    state, path = _copy(tmp_path)
    if ambiguous:
        path.write_text(path.read_text() + BEFORE)
    original = path.read_text()
    assert _focus(state)
    assert not state.hook_state.get("_conversation_workspace")

    refused = await builtin._write_file(state, str(path), "blank replacement")
    assert refused["status"] == "error" and "read_file" in refused["error"]
    assert path.read_text() == original

    assert (await builtin._read_file(state, str(path)))["status"] == "success"
    changed = original + "\nIndependent revision.\n"
    path.write_text(changed)
    stale = await builtin._write_file(state, str(path), "stale replacement")
    assert stale["status"] == "error" and "version conflict" in stale["error"]
    assert path.read_text() == changed

    assert _focus(state)
    assert (await builtin._read_file(state, str(path)))["status"] == "success"
    merged = changed + "\nApproved revision.\n"
    assert (await builtin._write_file(state, str(path), merged))["status"] == "success"
    assert path.read_text() == merged


@pytest.mark.asyncio
async def test_only_the_selected_repair_is_affected(tmp_path):
    state, path = _copy(tmp_path)
    assert _focus(state)
    other = path.with_name("notes.md")
    other.write_text("earlier notes")
    assert (await builtin._write_file(state, str(other), "new notes"))["status"] == "success"
    assert (await builtin._write_file(state, str(path), "unread draft"))["status"] == "error"
    state.hook_state["node_inputs"] = {}
    _focus(state)
    assert (await builtin._write_file(state, str(path), "ordinary draft"))["status"] == "success"
