"""Optional, provenance-preserving registration of external project sources.

Semantic artifact type, original media and stored text view are separate facts.
Registration never converts the original bytes, supplies missing experiments,
freezes an external claim, or grants permission to read the existing source.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core import artifact_provenance as _prov
from core import paths
from core.state import State

from core.artifact_capabilities import _FREEZE_OWNED_METADATA
from core.tool_registry import ToolDefinition, register_tool
from shared.lib.external_content import WITNESS_FIELD, witness_at_ingest

#: 与 read_file 同一个上限 —— 导入不该成为绕过有界读的后门
_MAX_IMPORT_BYTES = 256_000

#: 这些 metadata 键带的是"防篡改/已审查"语义，导入的材料不许自带。
#:
#: 冻结那几个键**从 artifact_capabilities 引用**，不再手抄一份：原先这里抄的是
#: `("frozen", "frozen_at")`，漏了 `freeze_reason` —— 抄件各自演化，而分叉时
#: 两边都不报错。这个漏是 tests/test_freezing_cannot_be_forged.py 的扫盘抓出来的。
_FORBIDDEN_METADATA = (*_FREEZE_OWNED_METADATA, "_forwarded_input",
                       "produced_by_node_type", "produced_by_run_id")


def _classify_source_location(state: State, path: Path) -> str | None:
    """sources/ 下返回 'sources'，其余返回 None。

    位置即来源（P6 设计，2026-08-08 拍板）：外来件唯一的合法落点是用户材料
    目录 `<worktree>/sources/`（`core.materials.MATERIALS_RELATIVE`，不在这里
    再写一遍目录名）。这里不做名单、不做例外 —— 规则越机械越守得住。
    """
    from core.materials import MATERIALS_RELATIVE

    worktree = getattr(state, "project_worktree", None)
    if not worktree:
        return None
    try:
        resolved = path.resolve()
        target = (Path(worktree) / MATERIALS_RELATIVE).resolve()
    except OSError:
        return None
    return "sources" if (resolved == target or target in resolved.parents) else None


def _owning_node_of(state: State, path: Path) -> str | None:
    """这个路径落在哪个节点自有的工作区里？不在任何节点名下就返回 None。

    名单从 `_NODE_WORKSPACES` 现取，不在这里抄一份 —— 以后加节点、改目录，
    这道门自动跟着走；写死名单的话新节点默认漏过。
    """
    worktree = getattr(state, "project_worktree", None)
    if not worktree:
        return None
    from core.project_workspace import _NODE_WORKSPACES

    try:
        resolved = path.resolve()
        root = Path(worktree).resolve()
    except OSError:
        return None

    best: tuple[int, str] | None = None
    for node_type, owned in _NODE_WORKSPACES.items():
        if node_type.startswith("_"):
            continue           # 同一个目录有 `_x` 和 `x` 两个键，报名字报不带下划线的
        target = (root / owned).resolve()
        if resolved == target or target in resolved.parents:
            depth = len(target.parts)
            if best is None or depth > best[0]:
                best = (depth, node_type)   # 最深的匹配才是真正的所有者
    return best[1] if best else None


async def _import_artifact(state: State, artifact_type: str, name: str,
                           source_path: str, note: str | None = None,
                           **_: Any) -> dict:
    # 「只给 orchestrator」归注册表：ToolDefinition.allowed_node_types（见下方
    # register_tool）。producing 节点的工具面上根本没有这个工具，不在函数体里
    # 再查一次角色。
    # 外来件的唯一合法落点是 `<worktree>/sources/` —— 拿 run 根去解相对路径，
    # 恰恰把这个唯一合法写法解到不存在的位置上（"sources/x.pdf" → 找不到文件）。
    p = paths.resolve_display_relpath(state, source_path)
    if not p.exists():
        tried = ", ".join(str(c) for c in paths.display_relpath_candidates(state, source_path))
        return {"status": "error", "error": f"找不到文件：{source_path}（找过：{tried}）"}
    if not p.is_file():
        return {"status": "error", "error": f"{p} 不是文件"}

    location = _classify_source_location(state, p)
    if location != "sources":
        owner = _owning_node_of(state, p)
        if owner is not None:
            return {
                "status": "error",
                "error": (
                    f"{p} 在 {owner} 节点自己的目录里 —— 那是本流水线的产出，"
                    f"不是外部材料。import_artifact 只收外来件（它会把来源标成 "
                    f"provenance='imported'，把内部产物标成外来件就是来源失真）。\n"
                    f"要用别的节点的产物，走跨节点读：list_artifacts() 找到 id，"
                    f"再 read_artifact(id)。\n"
                    f"已有文件可按真实路径或 artifact id 直接读取；不要把平台自产的记录改标为外部来源。"
                ),
                "owning_node": owner,
            }
        return {
            "status": "error",
            "error": (
                f"{p} 不在本项目的 sources/ 目录里。外来件的**位置即来源**：用户从"
                f"界面交来的文件已经在 <project>/sources/ 里了（绝对路径每轮"
                f"注入给你），直接导入那个路径。"
                f"这条规则是机械的 —— 只有 sources/ 下的文件会被当作外部材料。"
            ),
            "expected_location": "sources/",
        }

    from core.secrets import is_sensitive_path
    denied = is_sensitive_path(p)
    if denied:
        state.append_transcript("sensitive_path_read_denied",
                                path=str(p), tool="import_artifact")
        return {"status": "error", "error": denied}

    from shared.lib.source_text import media_type, source_text
    original = p.read_bytes()
    # Bind provenance to these exact bytes used for the preview, not an earlier
    # file read which may have raced a writer.
    import hashlib
    sha, size = hashlib.sha256(original).hexdigest(), len(original)
    media = media_type(original)
    extraction_error = None
    try:
        extracted, extraction = source_text(p, raw=original)
    except Exception as exc:
        extracted, extraction = "", "unavailable"
        extraction_error = f"{type(exc).__name__}: {exc}"
    raw = extracted.encode("utf-8")[:_MAX_IMPORT_BYTES].decode("utf-8", errors="ignore")
    content_truncated = len(raw) < len(extracted)
    source_view = media != "text/plain" or extraction_error is not None
    if source_view:
        raw = (f"# Imported source preview\n\nOriginal: {p}\n"
               f"Media: {media}; bytes: {size}; SHA-256: {sha}\n\n"
               "This is a text view of an external source, not editable LaTeX, "
               "a new authored manuscript, or scientific verification. "
               "The complete original remains at the original path.\n\n"
               + (raw if raw else "No extractable text. Use the native reader, OCR or visual inspection.")
               + (f"\n\nExtraction unavailable: {extraction_error}" if extraction_error else ""))
        if len(raw.encode("utf-8")) > _MAX_IMPORT_BYTES:
            raw = raw.encode("utf-8")[:_MAX_IMPORT_BYTES].decode("utf-8", errors="ignore")
            content_truncated = True

    # 源文件本身就是一份 artifact record（我们自己导出的）→ 只取 content，
    # 不把外层壳一起当内容，也绝不继承它的 provenance/metadata。
    inherited_meta: dict = {}
    if media == "text/plain" and p.suffix == ".json" and not content_truncated:
        try:
            outer = json.loads(raw)
            if isinstance(outer, dict) and "content" in outer and "type" in outer:
                inherited_meta = dict(outer.get("metadata") or {})
                raw = outer["content"] if isinstance(outer["content"], str) \
                    else json.dumps(outer["content"], ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            pass

    stripped = [k for k in _FORBIDDEN_METADATA if k in inherited_meta]
    for k in stripped:
        inherited_meta.pop(k, None)

    # 内容层的闸（#730）：外来材料的正文会被 read_artifact 原样递给下游节点的模型。
    # 不拦 —— 只把 harness 控制标签就地中和，模式表看到的东西落成见证挂在 metadata 上，
    # 读的时候由数据框呈现。源文件的字节不动（sha256 记的是源文件）。
    # 自带的见证不认：见证是本次入库看到的东西，不是材料自己声明的。
    inherited_meta.pop(WITNESS_FIELD, None)
    raw, witness = witness_at_ingest(raw, via="resources.import_artifact")

    metadata = dict(inherited_meta)
    metadata["imported_from"] = str(p)
    metadata.update(source_media_type=media, source_path=str(p), source_sha256=sha,
                    source_size_bytes=size, extraction=extraction,
                    content_role="source_preview" if source_view else "source_text",
                    source_not_scientifically_verified=True,
                    extracted_total_chars=len(extracted))
    if extraction_error:
        metadata["extraction_error"] = extraction_error
    metadata["imported_content_truncated"] = content_truncated
    if note:
        metadata["import_note"] = note
    if witness:
        metadata[WITNESS_FIELD] = witness

    saved = state.save_artifact(
        artifact_type=artifact_type,
        name=name,
        content=raw,
        metadata=metadata,
        provenance=_prov.imported(source_path=str(p), sha256=sha,
                                  size_bytes=size, by_run_id=state.run_id,
                                  note=note),
        _body_format="markdown" if source_view else None,
    )
    state.append_transcript("artifact_imported", artifact_id=saved["id"],
                            artifact_type=artifact_type, source_path=str(p),
                            sha256=sha, size_bytes=size,
                            stripped_metadata=stripped)
    out = {
        "status": "success",
        "artifact_id": saved["id"],
        "artifact_type": artifact_type,
        "provenance": "imported",
        "source_sha256": sha,
        "source_size_bytes": size,
        "source_path": str(p), "media_type": media, "extraction": extraction,
        "preview_path": saved["path"], "preview_only": source_view,
        "extraction_error": extraction_error,
        "content_truncated": content_truncated,
        "note": ("已登记外部来源，完整原件保留，文本视图不等于科学核验或可编译源码。"
                 "已有文件可直接读取，无须先登记。provenance 恒为 imported。"),
    }
    if stripped:
        out["stripped_metadata"] = stripped
        out["stripped_reason"] = (
            "这些键带防篡改/已审查语义，导入的材料不许自带 —— 尤其 frozen："
            "导入一份'已冻结'的预注册不能解开 experiment 的冻结门禁。")
    if content_truncated:
        out["truncation_note"] = (
            f"文本预览只保留最多 {_MAX_IMPORT_BYTES} UTF-8 bytes；原文件 {size} bytes 完整保留。"
            f"sha256 记的是**完整原件**，而非预览。大数据集别整个导进来 —— "
            f"导一份摘要/日志，原始文件留在 workspace 里让节点按需读。")
    return out


register_tool(
    ToolDefinition(
        name="import_artifact",
        description=(
            "可选登记 sources/ 下的真实外部材料并记录原路径、完整字节hash/大小/媒体。"
            "语义artifact_type不改变原媒体：PDF保留完整原件，仅保存有界真实提取文本预览；"
            "无法提取明确说明，不把二进制转成TeX或乱码。已有源文件可直接read_file，登记不是读写许可。"
            "只给orchestrator；不得把自产文件改标外部来源，不能继承冻结/审读身份。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "artifact_type": {
                    "type": "string",
                    "description": "登记成哪种工件类型，如 experiment_log / dataset / survey_report。",
                },
                "name": {"type": "string", "description": "工件名（用于生成 id）。"},
                "source_path": {
                    "type": "string",
                    "description": "源文件路径（相对 state.root 或绝对）。必须真实存在。",
                },
                "note": {
                    "type": "string",
                    "description": "这份材料是哪来的、谁产的、为什么可信。会进 provenance。",
                },
            },
            "required": ["artifact_type", "name", "source_path"],
        },
        risk_level="medium",
        # 角色归注册表：producing 节点自己导入外部材料等于自产自销，那正是
        # provenance 要防的 —— 所以它们的工具面上没有这个工具。
        allowed_node_types=["_orchestrator"],
    ),
    _import_artifact,
)
