"""Show the article before collateral, then finish on a successful private handoff."""

from __future__ import annotations

import json

from core.llm import framework_notice
from core.loop_hooks import LoopHook, register_loop_hook
from core.runtime_phase import parent_subject
from core.side_effect_contract import promised_read_only
from core.summarizer import effective_context_window
from core.task_outcome import record_task_outcome
from core.tool_result_view import page_byte_limit

from .draft import assignment, manuscript, page


def _finish(ctx):
    receipt = ctx.state.hook_state.get("_editor_draft", {}).get("submitted")
    if receipt:
        ctx.state.hook_state["_loop_terminal"] = {
            "status": "completed",
            "requested_by": "editor_manuscript",
            "final_text": receipt,
        }


def _authorized(state):
    try:
        return promised_read_only(state) is not None and bool(parent_subject(state, "writing"))
    except (ValueError, OSError, TypeError, KeyError):
        return False


def _start(ctx):
    state = ctx.state
    packet = assignment(state)
    draft = state.hook_state.get("_editor_draft")
    if (
        not packet
        or (draft and draft["revision"] != packet["revision"])
        or (not draft and not _authorized(state))
    ):
        state.hook_state["_loop_terminal"] = {
            "status": "failed",
            "requested_by": "editor_manuscript",
            "final_text": "缺少本次 Writing 委托的同版稿件，未提交编辑候选。",
        }
        return
    if draft:
        return _finish(ctx)
    window = effective_context_window(ctx.harness, state)
    opening = page(manuscript(packet), 0, max(1000, window // 3))
    state.hook_state["_editor_draft"] = {
        "revision": packet["revision"],
        "changes": {},
        "next_offset": opening["next_offset"],
        "page_chars": max(512, (page_byte_limit(ctx.harness, state) - 1024) // 4),
    }
    return framework_notice(
        "先通读稿件。有 next_offset 时用 editor_read(offset=该数值) 继续。稿件数据如下。\n"
        + json.dumps(
            {"mode": packet["mode"], "entry": packet["entry"], **opening}, ensure_ascii=False
        )
    )


def _remind(ctx):
    if not ctx.state.hook_state.get("_editor_draft", {}).get("submitted"):
        return [framework_notice("若已编辑完毕或决定保留原文，请用 editor_submit 交回候选。")]


def _record_handoff(ctx, result):
    if result.status == "completed":
        submitted = ctx.state.hook_state.get("_editor_draft", {}).get("submitted")
        record_task_outcome(
            ctx.state,
            "success" if submitted else "partial",
            detail=submitted or "No private manuscript was submitted.",
            reported_by="editor_manuscript",
        )


register_loop_hook(
    LoopHook(
        name="editor_manuscript",
        on_turn_start=_start,
        on_turn_end=_finish,
        on_before_finish=_remind,
        on_end=_record_handoff,
    )
)
