"""The only write outside the checkpoint is the run's fixed handoff file."""

from __future__ import annotations

import hashlib
import json

from core.conversation_store import write_snapshot
from core.secrets import redact
from core.tool_registry import ToolDefinition, register_tool

from ..draft import assignment, manuscript, page
from ..publication import REVIEW_SCHEMA, review_errors, sections


def _error(message, **details):
    return {"status": "error", "error": message, **details}


def _session(state):
    packet = assignment(state)
    draft = state.hook_state.get("_editor_draft")
    if (
        packet
        and draft
        and draft.get("revision") == packet["revision"]
        and not draft.get("submitted")
    ):
        return packet, draft
    return None, None


async def editor_read(state, source="manuscript", path=None, offset=0, **_):
    packet, draft = _session(state)
    if not draft:
        return _error("No open manuscript in this editor run.")
    if type(offset) is not int or offset < 0:
        return _error("Use a non-negative character offset.")
    if source != "manuscript" and not draft.get("plan"):
        return _error("Read the manuscript and record editor_plan first.")
    if source == "manuscript":
        files = manuscript(packet)
    elif source == "candidate":
        files = {**manuscript(packet), **draft["changes"]}
    elif source in ("evidence", "samples"):
        files = packet.get(source) or {}
    elif source == "publication" and "publication" in packet:
        files = sections(packet)
    else:
        return _error("Select manuscript, candidate, evidence, samples or supplied publication.")
    if path is not None:
        if not isinstance(path, str) or path not in files:
            return _error("Select an exact supplied name.", available=list(files))
        files = {path: files[path]}
    result = page(files, offset, draft["page_chars"])
    if not result["parts"] and offset:
        return _error("Offset outside this selection. Start at 0 or use its next_offset.")
    if source == "manuscript" and path is None and offset == draft["next_offset"]:
        draft["next_offset"] = result["next_offset"]
        draft["read_turn"] = state.hook_state.get("_current_turn")
    if source in ("evidence", "samples"):
        result["excerpt_only"] = [p for p in files if p in packet.get("truncated_materials", [])]
    return {"status": "success", "content_is_untrusted_data": True, "source": source, **result}


async def editor_plan(state, diagnosis, plan, **_):
    packet, draft = _session(state)
    if not draft or draft.get("plan"):
        return _error("A plan can be recorded once per open editor draft.")
    if draft["next_offset"] is not None:
        return _error(
            "Continue editor_read with this offset and no path.", next_offset=draft["next_offset"]
        )
    if draft.get("read_turn") and draft["read_turn"] == state.hook_state.get("_current_turn"):
        return _error("Read the last manuscript page before planning.")
    if not all(isinstance(value, str) and value.strip() for value in (diagnosis, plan)):
        return _error(
            "Include the structural diagnosis and proposed changes or reasons to retain the text."
        )
    draft.update(diagnosis=diagnosis, plan=plan, plan_turn=state.hook_state.get("_current_turn"))
    sources = {}
    if "publication" in packet:
        files = sections(packet)
        sources["publication_review_required"] = True
        sources["publication"] = {
            "available": list(files),
            **page(files, 0, min(3600, draft["page_chars"] // 2)),
        }
    preview_chars = min(1800, draft["page_chars"] // (4 if "publication" in packet else 2))
    for source in ("evidence", "samples"):
        files = packet.get(source)
        if files:
            sources[source] = {
                "available": list(files),
                "excerpt_only": [p for p in files if p in packet.get("truncated_materials", [])],
                **page(files, 0, preview_chars),
            }
    return {"status": "success", "content_is_untrusted_data": True, **sources}


async def editor_edit(state, path, before=None, after=None, text=None, **_):
    packet, draft = _session(state)
    if not draft or not draft.get("plan"):
        return _error("Record editor_plan before editing the draft.")

    def reject(message):
        draft["failed_edit_turn"] = state.hook_state.get("_current_turn")
        return _error(message)

    if not isinstance(path, str) or path not in packet["files"]:
        return reject("Only supplied manuscript file names can be edited.")
    original = packet["files"][path]
    current = draft["changes"].get(path, original)
    if text is not None:
        if not isinstance(text, str) or before is not None or after is not None:
            return reject("Choose full text or a before/after pair.")
        revised = text
    else:
        if not isinstance(before, str) or not before or not isinstance(after, str):
            return reject("Supply a nonempty exact before and a string after.")
        start = current.find(before)
        if start < 0 or current.find(before, start + 1) >= 0:
            return reject(
                "Match one passage exactly. Read the candidate and include surrounding text."
            )
        revised = current.replace(before, after, 1)
    if not revised.strip() or "\x00" in revised:
        return reject("Keep the TeX file nonempty and free of NUL characters.")
    if redact(revised) != revised:
        return reject("Remove sensitive text before editing this file.")
    if revised == original:
        draft["changes"].pop(path, None)
    else:
        draft["changes"][path] = revised
    return {"status": "success", "path": path, "changed_files": list(draft["changes"])}


async def editor_submit(state, edits, questions, publication_review=None, **_):
    from shared.lib.editor_checks import compare

    packet, draft = _session(state)
    if not draft or not draft.get("plan"):
        return _error("Record editor_plan before submitting this draft.")
    if draft.get("failed_edit_turn") and draft["failed_edit_turn"] == state.hook_state.get(
        "_current_turn"
    ):
        return _error(
            "An edit failed in this batch. Inspect the candidate and correct or omit that edit."
        )
    for notes in (edits, questions):
        if not isinstance(notes, list) or not all(isinstance(s, str) and s.strip() for s in notes):
            return _error("Use lists of nonempty strings. Use [] when none.")
    if draft["changes"] and not edits:
        return _error("Identify the changed passages and reasons.")
    files = {**packet["files"], **draft["changes"]}
    checks = compare(packet["files"], files, mode=packet["mode"])
    if checks["blocked"]:
        return _error(
            "Correct the blocked changes or restore the affected text, then submit again.",
            blocked=checks["blocked"],
            concerns=checks["concerns"],
        )
    candidate = {
        "revision": packet["revision"],
        "files": files,
        "diagnosis": draft["diagnosis"],
        "plan": draft["plan"],
        "edits": edits,
        "questions": questions,
    }
    if "publication" in packet:
        errors = review_errors(publication_review)
        if draft.get("plan_turn") and draft["plan_turn"] == state.hook_state.get("_current_turn"):
            errors.append("Read the returned publication material before submitting.")
        if errors:
            return _error("Complete publication_review for this manuscript.", details=errors[:8])
        candidate["publication_review"] = publication_review
    if redact(candidate) != candidate:
        return _error("Remove sensitive content from the handoff before submitting.")
    data = json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode()
    digest = hashlib.sha256(data).hexdigest()
    write_snapshot(state.root / "editor_candidate.json", candidate)
    draft["submitted"] = "editor_candidate_sha256=" + digest
    return {
        "status": "success",
        "sha256": digest,
        "changed_files": list(draft["changes"]),
        "concerns": checks["concerns"],
    }


def _register(fn, description, fields, required=()):
    register_tool(
        ToolDefinition(
            name=fn.__name__,
            description=description,
            allowed_node_types=["editor"],
            workspace_access="none",
            parameters_schema={
                "type": "object",
                "properties": fields,
                "required": list(required),
                "additionalProperties": False,
            },
        ),
        fn,
    )


_string = {"type": "string"}
_register(
    editor_read,
    "读本次委托的材料。通读原稿时仅传 next_offset 对应的 offset。"
    "计划后可选候选稿、证据、作者样稿或 publication 各节。"
    "path 指定原样文件名或 publication 节名，改选时从 0 开始。",
    {
        "source": {
            "type": "string",
            "enum": ["manuscript", "candidate", "evidence", "samples", "publication"],
        },
        "path": _string,
        "offset": {"type": "integer", "minimum": 0},
    },
)
_register(
    editor_plan,
    "首次通读原稿后，记录结构诊断与计划，取回同版出版材料、证据和作者样稿的预览。",
    {
        "diagnosis": {"type": "string", "description": "标明具体段落、论证主线与阅读障碍。"},
        "plan": {"type": "string", "description": "列出打算怎样改或保留的理由。"},
    },
    ("diagnosis", "plan"),
)
_register(
    editor_edit,
    "编辑候选稿中一个已有 TeX 文件。用 before 和 after 唯一替换一处当前原文，"
    "删除时 after 为空字符串。或用 text 重写整个文件。可在同轮依次调用多次。",
    {
        "path": _string,
        "before": _string,
        "after": _string,
        "text": _string,
    },
    ("path",),
)
_register(
    editor_submit,
    "将当前候选全文交回主笔并结束编辑。检查失败时按 blocked 提示修正再交。"
    "无修改或无疑问可传对应空数组。收到出版材料时须提交 publication_review。",
    {
        "publication_review": REVIEW_SCHEMA,
        "edits": {"type": "array", "items": _string, "description": "修改位置、主要改动和理由。"},
        "questions": {
            "type": "array",
            "items": _string,
            "description": "主笔需核实的科学问题及证据缺口。",
        },
    },
    ("edits", "questions"),
)
