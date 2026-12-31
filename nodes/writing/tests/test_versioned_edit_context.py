"""A revision is prepared from and committed against one live manuscript version."""

from dataclasses import replace
from types import SimpleNamespace
import hashlib
import json

import pytest

from core.decision_context import DecisionContext
from core.llm import framework_notice_body
from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
from nodes.writing.tests.test_revision_progress import AFTER, BEFORE, SLOT, _copy
from shared.tools import builtin


async def _focus(state):
    ctx = HookContext(SimpleNamespace(node_type=state.node_type), state, [], 1)
    messages = await run_on_turn_start(list_hooks([SLOT]), ctx)
    ctx.messages.extend(messages)
    assert len(messages) == 1
    packet = json.loads(framework_notice_body(messages[0]).split("\n", 1)[1])
    return ctx, packet["live_target"]


@pytest.mark.asyncio
async def test_editor_receives_the_exact_current_passage_and_rechecks_the_file(tmp_path):
    author, path = _copy(tmp_path)
    ctx, target = await _focus(author)
    start = target["match_start_in_excerpt"]
    assert target["source_excerpt"][start : start + target["match_chars"]] == BEFORE
    assert target["source_excerpt"] in path.read_text()
    assert target["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "source_excerpt" not in str(author.hook_state["_edit_file_focus"])
    decision = DecisionContext.capture(ctx, [])
    clipped = replace(ctx.messages[0], content=ctx.messages[0].content.replace(BEFORE, ""))
    view, _ = decision.verify([clipped])
    assert BEFORE in view[0].content

    # The literal still matches, but a collaborator changed its conditions.
    changed = path.read_text() + "\nUpdated scope.\n"
    path.write_text(changed)
    assert (
        "version conflict" in (await builtin._edit_file(author, str(path), BEFORE, AFTER))["error"]
    )
    assert path.read_text() == changed
    _, newer = await _focus(author)
    assert newer["sha256"] != target["sha256"]
    assert (await builtin._edit_file(author, str(path), BEFORE, AFTER))["status"] == "success"
    assert path.read_text() == changed.replace(BEFORE, AFTER)


@pytest.mark.asyncio
async def test_read_witness_also_protects_writing_without_conversation_workspace(tmp_path):
    author, path = _copy(tmp_path)
    await builtin._read_file(author, str(path))
    previous = path.read_text() + "\nB.\n"
    path.write_text(previous)
    stale = await builtin._edit_file(author, str(path), BEFORE, AFTER)
    assert "version conflict" in stale["error"]
    assert path.read_text() == previous
    assert (await builtin._read_file(author, str(path)))["status"] == "success"
    assert (await builtin._edit_file(author, str(path), BEFORE, AFTER))["status"] == "success"
    assert previous.replace(BEFORE, AFTER) == path.read_text()


@pytest.mark.asyncio
async def test_changed_during_staging_does_not_overwrite_or_leave_a_temporary_file(
    tmp_path, monkeypatch
):
    import tempfile

    author, path = _copy(tmp_path)
    siblings = set(path.parent.iterdir())
    create = tempfile.NamedTemporaryFile
    collaborator = path.read_text() + "latest change\n"

    def concurrent(**kwargs):
        stream = create(**kwargs)
        path.write_text(collaborator)
        return stream

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", concurrent)
    response = await builtin._edit_file(author, str(path), BEFORE, AFTER)
    assert "version conflict" in response["error"]
    assert collaborator == path.read_text()
    assert siblings == set(path.parent.iterdir())


@pytest.mark.asyncio
async def test_ambiguous_or_inaccessible_target_is_not_quoted(tmp_path):
    author, path = _copy(tmp_path)
    path.write_text(path.read_text() + BEFORE)
    _, target = await _focus(author)
    assert target == {"item": 1, "status": "reread_target"}
    outside = tmp_path / "not-authorized.md"
    outside.write_text("PRIVATE_SENTINEL_71\n" + BEFORE)
    author.hook_state["node_inputs"]["revision_items"][0]["path"] = str(outside)
    ctx, target = await _focus(author)
    assert target == {"item": 1, "status": "reread_target"}
    assert "PRIVATE_SENTINEL_71" not in ctx.messages[0].content
    assert "_edit_file_focus" not in author.hook_state


@pytest.mark.asyncio
async def test_typographical_comment_is_not_an_editable_passage_bom_and_crlf_are_preserved(
    tmp_path,
):
    author, path = _copy(tmp_path)
    path.write_bytes(("% " + BEFORE + "\r\n").encode("utf-8-sig"))
    _, target = await _focus(author)
    assert target == {"item": 1, "status": "reread_target"}
    raw = ("\\% " + BEFORE + "\r\n").encode("utf-8-sig")
    path.write_bytes(raw)
    _, target = await _focus(author)
    assert target["status"] == "current_literal"
    assert target["sha256"] == hashlib.sha256(raw).hexdigest()
    assert (await builtin._edit_file(author, str(path), BEFORE, AFTER))["status"] == "success"
    assert path.read_bytes() == raw.replace(BEFORE.encode(), AFTER.encode())


@pytest.mark.asyncio
async def test_omitting_the_optional_excerpt_keeps_version_checks_and_progress(tmp_path):
    author, path = _copy(tmp_path)
    ctx, _ = await _focus(author)
    ctx.harness.hook_config = {SLOT: {"include_supplement": False}}
    ctx = replace(ctx, turn=2, requirements=[])
    ctx.messages.extend(await run_on_turn_start(list_hooks([SLOT]), ctx))
    (packet,) = ctx.messages
    assert "unverified_count" in packet.content and "live_target" not in packet.content
    assert not ctx.requirements
    path.write_text(path.read_text() + "\nChanged while under review.")
    assert (
        "version conflict" in (await builtin._edit_file(author, str(path), BEFORE, AFTER))["error"]
    )
