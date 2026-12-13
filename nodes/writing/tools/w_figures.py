"""派图：传原材料、稿件语言和作者指定的印刷要求。默认版心和字号归图表服务。"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from core.artifact_provenance import hash_file
from core.tool_registry import ToolDefinition, register_tool
from nodes.postprocess.contracts import visual_request_schema

from .w_brief import load_brief, load_outline, mechanical_clauses
from .w_common import clip, worktree_root
from .w_dossier import build_dossier

_RENAME_PAIR = re.compile(r"([A-Za-z0-9_\-]+)\s*(?:→|->|=>|改为|改成|改叫|替换为|重命名为)\s*([^\s,，;；、]+)")


def _figure_sources(state: Any, identities: list[str], dossier: dict, file_paths=()
                    ) -> tuple[list[str], list[dict]]:
    """Dossier aliases are reading locations, not artifact IDs or new evidence."""
    root = worktree_root(state)
    docs = {doc["doc_id"]: doc for doc in dossier.get("docs", []) if doc.get("doc_id")}
    sources, context = [], []
    records = None
    hashes = {}
    # A GUI upload is a project file, not necessarily a ledger artifact. Pass
    # a locator plus the identity of its bytes; never forward a path as an ID.
    _ALLOWED_SOURCE_ROOTS = (
        "sources",
        "experiments",
        "data",
        "analysis",
        "derivation",
        "observation",
        "literature",
        "figures",
    )
    for identity in dict.fromkeys([*file_paths, *identities]):
        norm_id = str(identity).replace("\\", "/")
        looks_like_path = (
            identity in file_paths
            or Path(identity).is_absolute()
            or "/" in norm_id
            or ".." in Path(identity).parts
            or any(norm_id.startswith(f"{prefix}/") for prefix in _ALLOWED_SOURCE_ROOTS)
        )
        if looks_like_path:
            from core.secrets import is_sensitive_path

            if not root:
                raise ValueError("Figure source files require a project workspace")
            if ".." in Path(identity).parts:
                raise ValueError("Figure source paths may not traverse parent directories ('..')")
            root_resolved = root.resolve()
            path = (root_resolved / identity).resolve()
            allowed = any(
                path.is_relative_to(root_resolved / prefix) for prefix in _ALLOWED_SOURCE_ROOTS
            )
            if (not allowed or is_sensitive_path(path)
                    or path.suffix.lower() == ".ref" or not path.is_file()):
                raise ValueError(
                    "Use a project evidence/source file (e.g. under sources/, experiments/, data/, analysis/) or an existing artifact ID"
                )
            context.append({"source_path": path.relative_to(root_resolved).as_posix(),
                            "source_sha256": hash_file(path)[0]})
            continue
        if identity == "user_prompt":
            context.append({"dossier_id": identity,
                            "text": (load_brief(state) or {}).get("source_request", "")})
            continue
        entry = dossier.get("entries", {}).get(identity) or docs.get(identity)
        if not entry:
            sources.append(identity)  # run_node checks real artifact references.
            continue
        path = root / entry["path"] if root else None
        text = entry.get("text")
        if text is None and path and path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
        context.append({"dossier_id": identity, "source_path": str(path) if path else entry["path"],
                        "text": clip(text or "", 30000)})
        # An imported source may already have a real artifact identity. Preserve
        # it and its provenance; never mint writing-owned scientific evidence.
        if records is None:
            records = [(item["id"], state.read_artifact(item["id"]))
                       for item in state.list_artifacts()]
        for artifact_id, record in records:
            if not record or path is None:
                continue
            imported_from = ((record.get("provenance") or {}).get("source_path")
                             or (record.get("metadata") or {}).get("imported_from"))
            if imported_from and Path(imported_from).resolve() == path.resolve():
                # A prior import of a now changed file must not replace the
                # selected dossier text with stale scientific content.
                if path not in hashes:
                    hashes[path] = hash_file(path)[0] if path.is_file() else None
                if hashes[path] == (record.get("provenance") or {}).get("source_sha256"):
                    sources.append(artifact_id)
    return list(dict.fromkeys(sources)), context


def _policy_from_brief(brief: dict) -> dict[str, Any]:
    """简报 → 图表服务要遵守的合同项。"""
    lang = str(((brief.get("language") or {}).get("figures")) or "en")
    forbid: list[str] = []
    rename: dict[str, str] = {}
    for m in brief.get("must_haves") or []:
        for clause in mechanical_clauses(m.get("rule")):
            if clause.startswith("forbid="):
                forbid.append(clause[len("forbid="):])
        for old, new in _RENAME_PAIR.findall(str(m.get("text") or "")):
            rename[old] = new
    return {
        "text_language": lang,
        "formats": ["pdf", "png"],
        "forbid_text": forbid,          # 图内任何文字都不许命中这些正则（用户的硬性要求）
        "rename": rename,               # 旧名 → 新名；图内文字为英文时用英文等价名（拓扑1 → Topology 1）
    }


def _normalize_requests(brief: dict, requests: list[Any]) -> tuple[list[dict], list[str]]:
    policy = _policy_from_brief(brief)
    out: list[dict] = []
    problems: list[str] = []
    for i, r in enumerate(requests or [], start=1):
        if not isinstance(r, dict):
            problems.append(f"第 {i} 条不是对象")
            continue
        req = dict(r)
        intent = str(req.get("intent") or req.get("message") or "").strip()
        if not intent:
            problems.append(f"第 {i} 条缺 intent（这张图要让读者看出什么）")
        req["intent"] = intent
        req.setdefault("asset_kind", "quantitative")
        req.setdefault("purpose", "publication")
        c = req.get("constraints")
        if isinstance(c, str):
            c = {"notes": c}
        elif not isinstance(c, dict):
            c = {}
        c = dict(c)
        # 政策项：简报说了算；模型可以补充，不能改掉
        c["text_language"] = ((brief.get("language") or {}).get("figures")
                              or c.get("text_language") or policy["text_language"])
        if not isinstance(c["text_language"], str):
            problems.append(f"第 {i} 条 text_language 应为语言名称或代码")
        fmts = c.get("formats") or []
        c["formats"] = sorted(set([*(fmts if isinstance(fmts, list) else [fmts]), *policy["formats"]]))
        c.setdefault("aspect", "landscape")
        if policy["forbid_text"]:
            c["forbid_text"] = policy["forbid_text"]
        if policy["rename"]:
            merged = dict(policy["rename"])
            if isinstance(c.get("rename"), dict):
                merged.update(c["rename"])
            c["rename"] = merged
        req["constraints"] = c
        if req["asset_kind"] == "schematic" and not (req.get("spec") or req.get("source_artifact_ids") or req.get("source_paths")):
            problems.append(f"第 {i} 条是示意图但没有 spec（节点与边）：图表服务不该猜结构")
        out.append(req)
    if not out:
        problems.append("没有任何请求")
    return out, problems


async def _request_figures(state: Any, requests: list[Any], reading_language: str | None = None, **_: Any) -> dict:
    brief = load_brief(state) or {}
    normalized, problems = _normalize_requests(brief, requests)
    if problems:
        return {"status": "error", "error": "请求不完整：" + "；".join(problems),
                "policy_applied": _policy_from_brief(brief)}
    outline = load_outline(state) or {}
    planned = {str(figure.get("key")): figure for figure in outline.get("figures") or []}
    focus = outline.get("editorial_focus") or {}
    dossier = build_dossier(state)
    forwarded = []
    for request in normalized:
        figure = planned.get(str(request.pop("figure_key", ""))) or {}
        context = {key: figure[key]
                   for key in ("claim", "comparison", "reader_takeaway", "evidence")
                   if figure.get(key)}
        if isinstance(focus, dict):
            context.update({key: focus[key]
                            for key in ("main_question", "main_finding") if focus.get(key)})
        identities = [*(request.get("source_artifact_ids") or []), *(figure.get("evidence") or [])]
        try:
            sources, evidence = _figure_sources(state, identities, dossier, request.pop("source_paths", []))
        except (OSError, ValueError) as exc:
            return {"status": "error", "error": str(exc)}
        if sources:
            request["source_artifact_ids"] = sources
            forwarded.extend(sources)
        else:
            request.pop("source_artifact_ids", None)
        if request["asset_kind"] in {"quantitative", "composite"}:
            # A proposed trend is not a rendering constraint. The downstream
            # contract keeps source bytes/IDs separate from the author's words.
            proposed = request["intent"]
            constraints = request["constraints"]
            constraints.pop("source_material", None)
            if evidence:
                constraints["source_material"] = evidence
            comparison = str(context.get("comparison") or proposed)
            identity = json.dumps([proposed, comparison, sources, constraints, request.get("spec")],
                                  ensure_ascii=False, sort_keys=True).encode()
            request.setdefault("request_id", "data-" + hashlib.sha256(identity).hexdigest()[:16])
            request["intent"] = (
                "Plot the observed values by group. Comparison to check, not an expected result: "
                + comparison)
            if comparison != proposed:
                request["intent"] += "\nAuthor's request (not evidence): " + proposed
        elif context or evidence:
            if evidence:
                context["source_material"] = evidence
            request["intent"] += (
                "\n本稿已选定的主张与比较目标（据此服务读者，不新增研究问题）：\n"
                + json.dumps(context, ensure_ascii=False))
    policy = _policy_from_brief(brief)
    languages = {r["constraints"]["text_language"] for r in normalized}
    policy["text_language"] = next(iter(languages)) if len(languages) == 1 else "per_request"
    from .w_reading_copy import preview_before_figure_wait
    try:
        preview = await preview_before_figure_wait(state, reading_language)
    except (OSError, ValueError) as exc:
        preview = {"status": "error", "error": str(exc)}
    if preview and (preview.get("status") in {"needs_draft", "cancelled", "unknown", "pause"}
                    or preview.get("outcome") == "unknown" or preview.get("do_not_resubmit")):
        return {**preview, "dispatched": False}
    from shared.tools.run_node import _run_node_tool
    result = await _run_node_tool(
        state, node_type="postprocess", node_inputs={"visual_requests": normalized},
        forward_artifact_ids=list(dict.fromkeys(forwarded)))
    try:
        state.append_transcript("writing_figures_requested", n=len(normalized),
                                schematics=sum(1 for r in normalized if r.get("asset_kind") == "schematic"),
                                text_language=policy["text_language"])
    except Exception:  # noqa: BLE001
        pass
    return _figure_receipt(result, policy, preview)


def _figure_receipt(result: dict, policy: dict, preview=None) -> dict:
    if not isinstance(result, dict):
        return result
    return {**result, "policy_applied": policy, **({"reading_preview": preview} if preview else {}),
            "next": "用返回的图文件路径（必要时 read_dossier 查找）调用 copy_source_figure(path=...)，由 Writing 原样拷入选定模板，在原文引用返回的 project_path；不重新派节点做复制。"}


async def _recover_figure_receipt(arguments: dict, *, state: Any, tool_call_id: str) -> dict | None:
    """Complete the existing figure child using the policy in its original pause receipt."""
    from core import child_dispatch
    from core.tool_registry import get_tool

    saved = child_dispatch.checkpoint(state) or {}
    message = next((message for message in reversed(saved.get("messages") or [])
                    if message.get("role") == "tool" and message.get("tool_call_id") == tool_call_id), {})
    try:
        paused = json.loads(message.get("content") or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(paused, dict) or not isinstance(paused.get("policy_applied"), dict):
        return None
    records = [record for record in child_dispatch.load(state, tool_call_id)
               if record.get("node_type") == "postprocess"
               and record.get("child_run_id") == paused.get("child_run_id")]
    if len(records) != 1:
        return None
    _, summary = child_dispatch.child_facts(state, records[0])
    if summary is None:
        return None
    recovery = await get_tool("run_node").interrupted_recovery(
        {"_resume_dispatch_id": records[0]["dispatch_id"]}, state=state, tool_call_id=tool_call_id)
    if isinstance(recovery, dict) and isinstance(recovery.get("result"), dict):
        return {"result": _figure_receipt(recovery["result"], paused["policy_applied"], paused.get("reading_preview"))}
    return None


register_tool(
    ToolDefinition(
        name="request_figures",
        description=(
            "把图的需求交给图表服务（postprocess）。intent 写要比较的变量、分组和单位，不指定必须出现的结论；asset_kind"
            "（quantitative / schematic / composite）。上传原件用 source_paths（如 sources/results.csv），"
            "已有成果 ID 用 source_artifact_ids；示意图用 spec（节点与边）。不需要先建简报。"
            "按实际图位填 constraints.width；材料指定图中文字的最低印刷字号时填 constraints.min_font_pt。"
            "未指定的尺寸由图表服务决定。稿件语言、pdf+png 和简报中的禁用词、改名自动带上。"
            "figure_key 可对应持久提纲中的图，框架带上该图的主张、比较目标、读者所得信息。"
            "卷宗证据解析为可读原文和路径，已有artifact身份通过source_artifact_ids转发。"
            "是否制图由论证需要决定，证明/反例/表格无需逐题配图；多面板 ≤4 且横向。"
            "返回图表服务的结果与实际带上的政策。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "reading_language": {"type": "string", "enum": ["en", "zh", "none"],
                                     "description": "Reading-copy label language; omit for the manuscript language. Use none for a figure-only/source-only request."},
                "requests": {
                    "type": "array",
                    "description": "Send all ready independent figures in one call, one item per figure. A later dependent figure can be requested after its input exists.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "intent": {"type": "string", "description": "What to compare or depict; for data plots name variables and groups, not a trend to prove."},
                            "figure_key": {
                                "type": "string",
                                "description": "对应outline.figures.key的主张/比较/读者目标",
                            },
                            "asset_kind": {"type": "string", "enum": ["quantitative", "schematic", "composite"]},
                            "source_artifact_ids": {"type": "array", "items": {"type": "string"}},
                            "source_paths": {"type": "array", "items": {"type": "string"},
                                             "description": "Original uploaded files, e.g. sources/results.csv. No artifact ID or prior brief is needed."},
                            "spec": {"type": ["object", "string"]},
                            "constraints": {**visual_request_schema()["properties"]["constraints"],
                                            "type": ["object", "string"]},  # Also accept legacy notes.
                            "style_intent": {"type": "string"},
                            "purpose": {"type": "string"},
                        },
                        "required": ["intent", "asset_kind"],
                    },
                },
            },
            "required": ["requests"],
        },
        allowed_node_types=["writing"],
        interrupted_recovery=_recover_figure_receipt,
    ),
    _request_figures,
)
