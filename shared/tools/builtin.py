"""所有节点都可用的内置工具。

这些覆盖一个研究节点最基本的需要：读写 artifact、读写 memory、跑命令行。
owner 可以在自己的模块里加更多工具。

⚠️ `run_bash` 是 **任意 shell 执行**。它的存在让 owner 可以一行不写就让 agent
跑 OpenFOAM / LAMMPS / Gaussian / 任何 CLI，但也意味着 agent 拼错命令能
真的删掉你的文件。请只在你不介意被弄脏的开发机 / 容器 / HPC 沙箱里用。
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from core import managed_command
from core.state import State
from core.supervision import consult
from core.tool_registry import RecordView, ToolDefinition, register_tool
from shared.lib.artifact_text import artifact_text, as_text
from shared.lib.cancellable_subprocess import spawn_and_wait


register_tool(
    ToolDefinition(
        name="consult_parent",
        description=("Ask the delegating agent when evidence changes the question, scope or resource trade-off. "
                     "Before expanding, verify a discriminating pilot. State what changed and which decision needs the caller. "
                     "Handle routine repairs locally. If a program cannot yield mid-run, split at decision boundaries. "
                     "Never treat a timeout as a negative result or a request to repeat unchanged."),
        parameters_schema={
            "type": "object",
            "properties": {
                "change": {"type": "string", "minLength": 1},
                "evidence": {"type": "string", "minLength": 1},
                "question": {"type": "string", "minLength": 1},
                "project": {"type": "boolean", "description": "Decision affects the whole project."},
            },
            "required": ["change", "evidence", "question"],
            "additionalProperties": False,
        }, workspace_access="none",
    ), consult,
)


def _resolve_path(state: State, path: str, *, write: bool = False) -> Path:
    """把 path 解析成绝对路径；相对写入锚在所属工作目录，历史记录只读兼容。"""
    from core.project_workspace import resolve_tool_path

    resolved = resolve_tool_path(state, path, write=write, root_file=write)
    if not write and getattr(state, "node_type", None) == "_reviewer":
        from core.project_workspace import ProjectWorkspaceError
        from core.review_dialogue import withheld_files
        if resolved.resolve() in withheld_files(state):
            raise ProjectWorkspaceError("This review material is available after open_review_dialogue.")
    return resolved


# ── save_artifact ────────────────────────────────────────────────────────────

# issue #202：哪些**架构节点**的产出也要 owner 保护。
#
# 原设计只保护 producing 节点的 deliverable，把 `_` 开头的架构节点整类跳过 ——
# 于是 orchestrator 自己写 manuscript 会被当场拒绝，写 review_critique（审查
# 它自己那份）却畅通无阻。**漏的恰恰是最该防的那个**：review_critique 是整个
# review 门的凭据，被审查方能自产它，独立性就只是约定而非机制。
# qinp 2026-07-28 实测：5 次审稿全失败后 orchestrator 自产 critique，门开了。
#
# 这里只收 review 门凭据这一类（curator 的整合产物由别的机制管，不在本 issue）。
_ARCH_OWNED_TYPES: dict[str, set[str]] = {
    "review_critique": {"_reviewer"},
}


@lru_cache(maxsize=1)
def _producing_output_owners() -> dict:
    """artifact_type -> {node_type, ...} 有明确 owner、不许他人凭空新建的产出。

    包含两部分：
      1. producing 节点（不以 `_` 开头）声明的可用输出种类；可产生某类
         记录不意味着每次调用必须交齐。旧 required 声明仍作为兼容来源。
      2. `_ARCH_OWNED_TYPES`：需要 owner 保护的架构节点产出（目前只有
         review_critique，见上方 issue #202 注释）。
    """
    from core.loader import list_harnesses, load_harness
    owners: dict[str, set[str]] = {t: set(v) for t, v in _ARCH_OWNED_TYPES.items()}
    for nt in list_harnesses():
        if nt.startswith("_"):
            continue
        try:
            h = load_harness(nt)
        except Exception:
            continue
        for t in h.output_types:
            owners.setdefault(t, set()).add(nt)
    return owners


def _phantom_citations(state: Any, artifact_type: str, content: str) -> list[str]:
    """正文里引了但 KB 里没有的 claim id（类型没声明 cites_kb_claims 则恒空）。"""
    from shared.lib.artifact_policy import cites_kb_claims

    if not content or not cites_kb_claims(str(artifact_type or "")):
        return []
    try:
        from shared.lib.citation_integrity import find_phantom_citations

        return sorted(find_phantom_citations(content, state)["phantom"])
    except Exception:                              # noqa: BLE001
        # 判定层自己崩了不该把写入判死 —— 证据可持久化，判决不由这里做出。
        return []


def _materialize_content_sources(
    state: Any, content_from_file: Any,
) -> tuple[str, list[str], dict | None]:
    """把 content_from_file（单路径或**有序路径列表**）机械读成一份内容。

    返回 (content, 解析后的来源清单, 错误)；错误非 None 时前两个无意义。
    每个路径独立做边界检查 —— 列表形态不能变成批量任意文件读取的后门。
    任一元素失败则整个调用失败并**指名是哪一个**：拼一份带洞的产物比报错贵
    得多（洞要到下游读的时候才发现，而那时已经没人记得来源）。
    """
    from pathlib import Path as _P

    from core.paths import prefer_existing
    from core.project_workspace import working_directory

    sources = (content_from_file if isinstance(content_from_file, list)
               else [content_from_file])
    if not sources or not all(isinstance(s, str) and s.strip() for s in sources):
        return "", [], {
            "status": "error",
            "error": ("content_from_file 必须是一个路径，或非空字符串路径的"
                      f"有序列表（收到：{content_from_file!r}）"),
        }
    from core.project_workspace import private_run_roots, _scratch_scope

    allowed = list(private_run_roots(state))
    if not _scratch_scope(state) and getattr(state, "project_root", None) is not None:
        allowed.append(state.project_root.resolve())
    if getattr(state, "project_worktree", None) is not None:
        allowed.append(state.project_worktree.resolve())
    parts: list[str] = []
    resolved: list[str] = []
    for raw in sources:
        src = _P(raw)
        if not src.is_absolute():
            src = working_directory(state) / raw
        src = prefer_existing(state.root, src)
        try:
            src = src.resolve()
        except OSError as e:
            return "", [], {
                "status": "error",
                "error": (f"content_from_file 路径无法解析（{raw}）："
                          f"{type(e).__name__}: {e}"),
            }
        if not any(src == a or a in src.parents for a in allowed):
            return "", [], {
                "status": "error",
                "error": (f"content_from_file 越界：{src} 不在本 run / "
                          "本项目目录树内（不许读任意文件）"),
            }
        try:
            part = src.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            return "", [], {
                "status": "error",
                "error": (f"读 content_from_file 失败（{raw}）："
                          f"{type(e).__name__}: {e}"),
            }
        # 空文件是合法内容（判决拆除：145 删）—— 「上一步没写成」是判断，归模型；
        # 拼装清单 content_assembled_from 如实记下它，读者看得见哪一段是空的。
        parts.append(part)
        resolved.append(str(src))
    # 段与段之间补一个换行：分段写的人几乎不会记得在每段末尾留一个，而少了它
    # 两段会黏成一行 —— `\end{abstract}` 直接接上 `\section{Introduction}`，
    # 对 LaTeX / markdown 都是实质性损坏，而且损坏点只在下游编译或阅读时才暴露。
    # 已经有换行的不重复加；最后一段不动（不给内容凭空加尾巴）。
    joined = "".join(
        part if part.endswith("\n") or index == len(parts) - 1 else part + "\n"
        for index, part in enumerate(parts)
    )
    return joined, resolved, None


async def _save_artifact(state: State, artifact_type: str, name: str,
                         content: str = "",
                         content_from_file: str | list = "",
                         metadata: dict | None = None,
                         amendment_reason: str = "", plan_change: dict | None = None, **_: Any) -> dict:
    # artifact_type / name 非空 = schema required + minLength:1，派发口核。
    # content 与 content_from_file 二选一是 oneOf 契约，派发口不核，这里只写一次。
    if bool(content) == bool(content_from_file):
        return {"status": "error",
                "error": "content 和 content_from_file 必须给一个、也只能给一个"}
    # 冻结是 freeze_artifact 的专属动作 —— 2026-08-22 实测模型在 freeze_artifact
    # 被机械拒之后，改用这个工具重写一遍同一份产物、metadata 里直接带
    # frozen:true 绕了过去。详见 core/artifact_capabilities 里的说明。
    from core.artifact_capabilities import reject_freeze_forgery

    try:
        reject_freeze_forgery(metadata)
    except PermissionError as exc:
        # 这是**驳回**，不是崩了 —— 按本工具既有风格回错误结果，让模型读到理由。
        return {"status": "error", "error": str(exc)}
    # schema 声明 content 是字符串，但工具参数来自 LLM 的 JSON —— 模型给一个
    # 对象/数组是常事。以前这种调用一路走到 `sha256_text(content)` 才炸
    # `AttributeError: 'dict' object has no attribute 'encode'`：一句指不出
    # 病因的 traceback，模型看了也不知道该改什么。这里当场规范化成 JSON 文本
    # （机械可判的事归框架，别让模型猜），存储形状因此永远是文本。
    if not isinstance(content, str):
        content = as_text(content)

    # ── 内容按引用（E2E-5b：16 次 writing 重试的死因之一）─────────────────
    # `content` 是工具参数 → 大产物必须由模型逐 token 吐出来 → 产物大小被
    # token 上限物理封顶（#184 实测 ~6KB 起截断；40KB 手稿必死）。类级解法：
    # 内容留在磁盘上，模型只点名 —— 单个路径，或**有序路径列表**（框架按
    # 列表顺序机械拼接）。一个字节都不经过输出通道。
    #
    # 列表形态是 2026-08-22 补的。此前只收单路径，而 write_file 是整文件
    # **覆盖**语义（没有追加），于是"内容已在盘上、只是分在几个文件里"的
    # 产物没有任何合法合成路径 —— writing 实测在 12k 输出上限处反复探测一个
    # 不存在的 append 原语，十几分钟空转（本文件旧注释声称"分块写文件的工具
    # write_file 本来就有"，那句是假的）。模型不搬运字节：盘上的字节由框架
    # 移动，模型只负责点名和排序。
    #
    # 本块必须在引用诚信 / 必需字段两道闸**之前**把 content 落定：闸查的是
    # 真正要落盘的内容。此前本块在两道闸之后，走文件引用的内容（恰恰是最长、
    # 最需要查的 manuscript）从来没被引用闸看过一眼。
    assembled_from: list[str] = []
    if content_from_file:
        content, assembled_from, _err = _materialize_content_sources(
            state, content_from_file)
        if _err is not None:
            return _err

    # ── singleton 类型：名字归一 + 清未冻结旧兄弟（性质在 artifact_policy）──
    #
    # 此前这套语义只活在 hypothesis 的私有包装工具（save_hypothesis_artifact，
    # 已删）里 —— 别的节点存这些类型照样堆得出 plan_v1/plan_v2/plan_final
    # 三份"当前版"。性质跟类型走：注册表声明 singleton，唯一的 save 执行。
    from shared.lib.artifact_policy import SINGLETON_VERSION_SUFFIX, is_singleton
    if is_singleton(artifact_type):
        cleaned = SINGLETON_VERSION_SUFFIX.sub("", name.strip()).strip("_- ")
        if cleaned:
            name = cleaned

    # ── 引用诚信：在写入面拦，不在 turn 末扫 ──────────────────────────────
    #
    # `cites_kb_claims: True` 这个能力**早就声明在类型上**（artifact_policy），
    # 注释原文："正文会引用 KB claim id，因此必须过引用诚信闸"。只是执法点被放在
    # 了三跳之外：写产物 → turn 末 hook 扫 → 落 transcript 事件 → QC 读事件。
    #
    # 三跳每一跳都可能断（hook 没跑、事件被压缩掉、QC 判据改了），而且最后那跳
    # 什么也决定不了（QC 不判 run 死活）。声明在类型上的契约，就该在类型的写入口
    # **检测** —— 判决拆除（builtin:237 降格）：检测照跑，但不再拒写。放行后 KB
    # 一字不变，产物如实带 `phantom_claim_ids` 进 metadata（框架观测，模型自述
    # 不算）+ transcript 事件，引用完整性义务交 referee 终审（宪法 S2：「引用
    # 清单不一致，记录即可」）。检测结果本身可持久化，判决不必。
    _phantom = _phantom_citations(state, artifact_type, content)

    # Provider tool-call payloads occasionally encode an object argument as a
    # JSON string.  Accept that one interoperable form, but never persist an
    # arbitrary string/list/scalar as artifact metadata: downstream framework
    # code relies on metadata being a mapping.
    _metadata_given = metadata is not None
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except json.JSONDecodeError:
            return {
                "status": "error",
                "error": "metadata string is not valid JSON",
            }
    if _metadata_given and not isinstance(metadata, dict):
        # schema 声明 type:object；JSON 字符串解出来也要是对象（"null" 也不算）——
        # 同一条件只答一次。
        return {"status": "error", "error": "metadata must be an object"}

    # 拼装清单是**框架的观测**，随产物走：这份内容由哪些文件按什么顺序构成，
    # 读者不用信模型自述（provenance-first）。模型自己也传了同名 key 时以框架
    # 观测为准 —— 这不是模型能声明的事实。
    if assembled_from:
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        metadata["content_assembled_from"] = assembled_from
    if _phantom:
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        metadata["phantom_claim_ids"] = list(_phantom)
        state.append_transcript(
            "phantom_citations_recorded",
            artifact_type=artifact_type, name=name,
            phantom_claim_ids=list(_phantom)[:50], n_phantom=len(_phantom),
        )

    # ── 这里曾有一道「架构节点不得新建 producing 节点专属类型」的闸（v3.2）──
    # 判决拆除（builtin:312 降格→O1）删了：那是资格/流程判决（S3）。放行后
    # `produced_by_node_type` 由框架盖章（模型写不了别人的章），账不假 —— 一份由
    # `_orchestrator` 名下产出的 manuscript 就是 orchestrator 代笔的 manuscript，
    # 「产物由非属主产出」由 referee 终审。唯一的 B 子项 review_critique 由
    # core/artifact_capabilities.TYPED_ONLY_ARTIFACT_OWNERS 单独守住（下面的
    # run_save_gate 会走到它），此处对它是重复抄件。

    # ── 类型自己声明的写入门（结构纪律，与冻结门对称）───────────────────────
    #
    # 放在这里而不是更早：门查的必须是**真正要落盘的那份** —— metadata 已归一化
    # 成 dict、走文件引用的 content 已经拼好（与上面引用诚信闸同一条理由）。
    #
    # 为什么类型契约不能只挂在冻结门上（2026-08-23 实测）：冻结是模型**自愿调用**
    # 的一个动作。一次真跑里模型 save_artifact 两次、从没调 freeze_artifact，
    # 于是 derivation_log 那道查"验证章只认工具落的"的门一次都没跑，带着
    # 自己手写的 `verification: "verified"` 交付，run 判 completed。
    # 门禁跟类型走、且要站在**必经之路**上 —— 写入是必经的，冻结不是。
    from shared.tools.library.artifacts_extra import run_save_gate

    _gate_error = await run_save_gate(
        state, {"type": artifact_type, "name": name,
                "metadata": metadata if isinstance(metadata, dict) else {},
                "content": content})
    if _gate_error is not None:
        return _gate_error

    try:
        result = state.save_artifact(
            artifact_type, name, content, metadata=metadata,
            amendment_reason=(amendment_reason or "").strip() or None,
            **({"plan_change": plan_change} if plan_change is not None else {}),
        )
    except (ValueError, PermissionError) as exc:
        # 冻结修订的契约（ValueError）与 typed-only 产物的属主（PermissionError，
        # core/artifact_capabilities 的 B 墙）都必须送到调用方：报错原文已写明
        # 合法路径，照原样交回。
        return {"status": "error", "error": str(exc)}

    return {"status": "success", **result}


register_tool(
    ToolDefinition(
        name="save_artifact",
        description=(
            "保存一份有类型和版本的研究产物。由实际承办节点保存，框架记录产出方。"
            "指定了交付路径时，保存对应类型会自动同步正文到该路径。"
            "普通工作文件无需登记，保存成功也不代表任务完成。\n\n"
            "修订时沿用原类型和名称。冻结版本保留，修订稿单独记录差异，默认未冻结。"
            "研究计划的设计变更填 plan_change.kind=design，文字或来源修订填 editorial。"
            "返回 id、path 和 version。只有 deliverable_projected_to 确认指定文件已同步。"
            "若返回 deliverable_projection_error，已保存的版本仍然可用。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "artifact_type": {
                    "type": "string",
                    "minLength": 1,
                    "description": "本节点的产物类型。指定交付时使用约定的 artifact_type。",
                },
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "简短名称，修订同一份产物时沿用原名。",
                },
                "content": {
                    "type": "string",
                    "description": ("新产物的完整正文，如 Markdown 或 JSON。"
                                    "与 content_from_file 二选一。"),
                },
                "content_from_file": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": (
                        "正文已在磁盘上时，传本项目或本次运行中已有的文件路径，或按顺序传多个路径。"
                        "框架直接读取并拼接原文，将来源记入 metadata.content_assembled_from。"
                    ),
                },
                "metadata": {
                    "type": "object",
                    "description": (
                        "可选 dict。常用 key：n_atoms / wall_time / source_paper_ids 等领域字段。"
                        "**不要直接设 frozen=true**，用 freeze_artifact 工具。"
                    ),
                },
                "plan_change": {
                    "type": "object",
                    "description": "Research plan only. Describe an actual change from the preceding plan; a saved version is not a review or evidence of experimental execution.",
                    "properties": {"kind": {"type": "string", "enum": ["design", "editorial"]},
                                   "reason": {"type": "string", "minLength": 1},
                                   "base_sha256": {"type": "string", "description": "Digest of the published version this revision was based on, when available."}},
                    "required": ["kind", "reason"],
                },
                "amendment_reason": {
                    "type": "string",
                    "description": (
                        "修订已冻结版本时的可选说明，与实际差异和修订者一起记录。"
                        "没有提供时如实留空，不编造科学理由；此字段不授予跨节点写权限。"
                    ),
                },
            },
            "required": ["artifact_type", "name"],
        },
    ),
    _save_artifact,
)


#: 单次读**输出**上限（对 content 生效，无条件）。read_file / read_artifact
#: 共用同一条不变量：工具输出不随被读对象的大小无界增长。
_MAX_READ_BYTES = 256_000

#: read_artifact 的上限单独收紧。read_file 是模型**指名读哪几行**，256KB 是它
#: 自己要的；read_artifact 只给一个 id，模型事先并不知道会拿到多大的东西 ——
#: 按 256KB 放行，一次调用就是约 85k tokens，两次就把 262k 的窗口吃光。
#: 产物大的时候，这个工具的职责是让模型**看清它是什么**（结构、前几行、总量），
#: 然后把整份数据交给 execute_python 去算，而不是把它搬进对话。
_MAX_ARTIFACT_CHARS = 20_000


# ── read_artifact ────────────────────────────────────────────────────────────

async def _read_artifact(
    state: State, artifact_id: str, offset: int = 0, version: int | None = None,
    field: str | None = None, metadata_key: str | None = None, finding_group: str | None = None,
    finding_index: int | None = None, **_: Any,
) -> dict:
    """读一个 artifact，**输出有界**。

    工具输出不得随被读对象的大小无界增长 —— 这是和 KB 读取、`read_file` 同一条
    不变量，只是 read_artifact 一直没接上：一个 1.8 MB 的 V-T 平表就能让
    postprocess 的第一次 LLM 调用直接 HTTP 400（253953 input tokens，超 262144
    上限），整个 run 当场 error，而且报错指向"模型上下文超了"，看不出是哪个工具
    把它撑爆的（E2E v20 实测）。

    超限时不静默截断：明说截了多少、还剩多少、下一段的 offset，并且**指名**大
    数据的正确处理方式是把文件交给 execute_python，而不是先读进对话。
    """
    if version is None:
        rec = state.read_artifact(artifact_id)
    else:
        rec = next((r for r in state.artifact_versions(artifact_id) if r["version"] == version), None)
        if rec:
            from core.ledger import sha256_text
            if sha256_text(rec["content"]) != rec.get("content_hash"):
                return {"status": "error", "error": "Recorded version exists but its original bytes are unavailable"}
    if rec is None:
        return {"status": "error", "error": f"找不到 artifact {artifact_id!r}"}
    if state.node_type == "_reviewer":
        from core.review_dialogue import reading_view
        rec = reading_view(state, rec)
        if rec is None or (metadata_key == "revision_context" and (rec.get("metadata") or {}).get("dialogue_available")):
            return {"status": "error", "error": "Use open_review_dialogue with your independent assessment of this revision first."}
    has_finding_selector = finding_group is not None or finding_index is not None
    location = {"artifact_id": artifact_id, "version": rec.get("version")}
    if metadata_key is not None and has_finding_selector:
        return {"status": "error", **location, "error": "Read a metadata key or a review finding in separate calls"}
    if field is None:
        field = "metadata" if metadata_key is not None else "content"
        if has_finding_selector:
            field = "finding"
    if field not in {"content", "metadata", "record", "finding"}:
        return {"status": "error", "error": "Unknown artifact field"}
    if metadata_key is not None:
        if field != "metadata":
            return {"status": "error", **location, "error": "Omit field or select field=metadata with metadata_key"}
        if metadata_key not in (rec.get("metadata") or {}):
            # Imported metadata keys are external data. Return a locator, never raw
            # metadata on the unframed error path.
            return {"status": "error", **location, "error": "Key absent from this version. Read metadata_locator to list its keys.",
                    "metadata_locator": {**location, "field": "metadata"}}
    if field != "finding" and has_finding_selector:
        return {"status": "error", "error": "Select field=finding to read a review member"}
    out = _read_artifact_window(state, rec, artifact_id, offset, historical=version is not None,
                                field=field, metadata_key=metadata_key, finding_group=finding_group, finding_index=finding_index)
    from core.study_history import PLAN_TYPES, plan_iteration_history, study_version
    if rec.get("type") in PLAN_TYPES:
        out["study_version"] = study_version(artifact_id, rec)
    if rec.get("type") == "research_plan" and out.get("status") == "success" and offset == 0 and field == "content":
        out["plan_iteration_history"] = plan_iteration_history(state, artifact_id, rec["version"])
    # #730：导入的材料（provenance=imported，转发多少次都还是）是外部内容 —— 读进对话
    # 只许走数据框：控制标签转义、带出处、导入时落在 metadata 上的见证一并呈现。
    # 挂在读这一侧，理由同上面的 evidence_use：谁读它，谁就同时拿到这层框。
    from core.artifact_provenance import is_imported

    if out.get("status") == "success" and is_imported(rec):
        from shared.lib.external_content import frame_payload

        source = str((rec.get("provenance") or {}).get("source_path") or "") or None
        from shared.lib.external_content import WITNESS_FIELD
        out = frame_payload(out, via="resources", source=source,
                            witness=(rec.get("metadata") or {}).get(WITNESS_FIELD))
    return out


def _compact_artifact_read(raw: str) -> str:
    """Reading view for a completed tool exchange, including legacy oversized records."""
    data = json.loads(raw)
    artifact = data.get("artifact") or {}
    if not isinstance(artifact, dict):
        return raw[:2000]
    view = {k: data[k] for k in ("status", "error", "offset", "next_offset", "total_chars", "truncated", "file_path",
                                  "metadata_locator", "record_locator", "metadata_keys", "metadata_key_count", "evidence_use",
                                  "field", "version", "artifact_id", "metadata_key", "finding_group", "finding_index",
                                  "content_hash", "content_is_untrusted_data", "plan_iteration_history") if k in data}
    view["artifact"] = {k: artifact[k] for k in ("id", "version", "type", "content_hash") if k in artifact}
    for key in ("report_index", "coverage_note"):
        if key in data:
            view[key] = data[key]
    if data.get("opinion_excerpt"):
        view["opinion_excerpt"] = data["opinion_excerpt"]
    elif artifact.get("type") == "review_critique":
        from core.review_observations import opinion_prefix, review_observations
        opinion = dict(artifact.get("metadata") or {})
        if not data.get("offset"):
            opinion.update(opinion_prefix(artifact_text(artifact)))
        view["opinion_excerpt"] = review_observations(opinion, partial=bool(data.get("truncated")))
        if data.get("offset"):
            view["content_excerpt"] = artifact_text(artifact)[:1800]
    else:
        content = artifact_text(artifact) or as_text(data.get("content")) or as_text(data.get("content_excerpt"))
        # Leave room for navigation in the model's byte-limited result page.
        excerpt_limit = 320 if data.get("report_index") else 1800
        view["content_excerpt"] = content[:excerpt_limit]
        if len(content) > 1800 and data.get("field") in {"finding", "metadata", "record"}:
            view["next_offset"] = int(data.get("offset") or 0) + 1800
    return json.dumps(view, ensure_ascii=False)


def _read_artifact_window(state: State, rec: dict, artifact_id: str, offset: int, *,
                          historical: bool = False, field: str = "content", metadata_key=None,
                          finding_group=None, finding_index=None) -> dict:
    # 这行原来是内联的抄件，另外五处读 content 的地方都没有它 —— 现在同一个实现。
    # 这份产物能不能当确证证据用（#1097 第 5 条）。
    #
    # 挂在**读**这一侧，不是挂在各个下游节点里：一来判据只有一份（让每个节点各写
    # 一句 `metadata["upstream_goal_effect"] == …` 就是 N 份会各自演化的抄件），
    # 二来它能覆盖到我们改不了的那些节点 —— 谁读这份产物，谁就同时拿到这句话。
    from shared.lib.evidence_use import confirmatory_use_note

    _use_note = confirmatory_use_note(rec)

    location = {"artifact_id": artifact_id, "version": rec.get("version"), "field": field}
    opinion = None
    if rec.get("type") == "review_critique" and field in {"content", "finding"}:
        try:
            value = json.loads(artifact_text(rec))
            opinion = value if isinstance(value, dict) else None
        except ValueError:
            pass
    if field != "content":
        value = rec if field == "record" else rec.get(field, {})
        if field == "finding":
            from core.review_observations import FINDING_GROUPS, finding_rows
            if opinion is None or finding_group not in FINDING_GROUPS or type(finding_index) is not int:
                return {"status": "error", "error": "Select a native review group and integer finding index", **location}
            rows = finding_rows(opinion, finding_group)
            if not 0 <= finding_index < len(rows):
                return {"status": "error", "error": "Finding index outside this version", **location}
            value = rows[finding_index]
            location.update(finding_group=finding_group, finding_index=finding_index,
                            content_hash=rec.get("content_hash"))
        if metadata_key is not None:
            value = value[metadata_key]
        elif field == "metadata":
            location["metadata_keys"] = [k[:100] for k in list(value)[:64]]
            location["metadata_key_count"] = len(value)
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        start = max(0, int(offset or 0))
        window = raw[start:start + _MAX_ARTIFACT_CHARS]
        end = start + len(window)
        return {"status": "success", **location, **({"metadata_key": metadata_key} if metadata_key is not None else {}),
                "content": window, "total_chars": len(raw), "offset": start,
                "returned_chars": len(window), "next_offset": end if end < len(raw) else None,
                "truncated": start > 0 or end < len(raw),
                **({"evidence_use": _use_note} if _use_note else {})}

    text = artifact_text(rec)
    envelope = {k: v for k, v in rec.items() if k != "content"}
    envelope_view = {}
    if len(as_text(envelope)) > 4096:
        stamp = {k: rec[k] for k in ("id", "version", "type", "content_hash") if k in rec}
        metadata = rec.get("metadata") or {}
        stamp["metadata"] = {k: v for k, v in list(metadata.items())[:40]
                             if len(k) <= 100 and len(as_text(v)) <= 160}
        envelope_view = {"record_locator": {"artifact_id": artifact_id, "version": rec.get("version"),
                                            "field": "record", "offset": 0},
                         "metadata_locator": {"artifact_id": artifact_id, "version": rec.get("version"),
                                              "field": "metadata", "offset": 0},
                         "metadata_keys": [k[:100] for k in list(metadata)[:64]],
                         "metadata_key_count": len(metadata)}
        rec = {**stamp, "content": rec.get("content")}
    if opinion is not None:
        from core.review_observations import review_observations
        envelope_view["opinion_excerpt"] = review_observations(opinion)
    envelope_view.update(location)
    total = len(text)
    start = max(0, int(offset or 0))
    window = text[start:start + _MAX_ARTIFACT_CHARS]
    if start == 0 and total <= _MAX_ARTIFACT_CHARS:
        out = {"status": "success", "artifact": rec, "truncated": False, **envelope_view}
        if _use_note:
            out["evidence_use"] = _use_note
        return out

    if start == 0:
        from core.ledger import sha256_text
        from shared.lib.report_navigation import report_index

        index = report_index(text, rec.get("type"), len(window))
        if index and rec.get("content_hash") and rec["content_hash"] != sha256_text(text):
            envelope_view["coverage_note"] = (
                "工作文件与登记版本不同。请指定 version 重新读取登记原文，勿混用偏移量。"
            )
        elif index:
            envelope_view.update(
                report_index=index,
                coverage_note=(
                    "索引仅供定位，关键词命中不等于核实。用相同 artifact_id、version 和索引的 "
                    "offset 读取原文。逐项核对须覆盖相关范围，或用脚本核验同版文件。"
                    "说明未核验的范围。局部审查只追相关依赖。"
                ),
            )

    path = None if historical else state.find_artifact_path(artifact_id)
    file_path = str(path) if path is not None else ""
    end = start + len(window)
    return {
        "status": "success",
        "artifact": {**rec, "content": window},
        **envelope_view,
        **({"evidence_use": _use_note} if _use_note else {}),
        "truncated": True,
        "total_chars": total,
        "offset": start,
        "returned_chars": len(window),
        "next_offset": end if end < total else None,
        "file_path": file_path,
        "instruction": ("Use field=finding with this artifact_id, version, finding_group and zero-based finding_index to read an individual review item."
                        if opinion is not None else
            f"正文共 {total} 字符，本次窗口为 [{start}, {end})。"
            "按相同 artifact_id 和 version 用 offset 定位相关原文，避免整份搬入对话。"
            + (
                "大表请用 execute_python 读取 file_path，核对哈希后仅返回所需结果。"
                if file_path else
                "指定版本可能与当前文件不同，按该版本读取，不要混用其他版本。"
            )
        ),
    }


register_tool(
    ToolDefinition(
        name="read_artifact",
        result_compactor=_compact_artifact_read,
        replayable_read=True,
        description=(
            "按 id 读取一个 artifact 的内容（id 来自 `list_artifacts` 的输出）。"
            "用来查看上游节点产出的内容。研究计划正文首页附计划版本、设计变更和直接独立审读的统计。"
            f"每次正文窗口最多 {_MAX_ARTIFACT_CHARS} 字符。超出时返回 next_offset。"
            "长报告首窗的 report_index 提供部分章节和后文缺口线索，"
            "用相同 artifact_id、version 和索引中的 offset 核对原文。"
            "大表用 execute_python 按需提取，避免整份读进对话。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "field": {"type": "string", "enum": ["content", "metadata", "record", "finding"],
                          "description": "Read content, metadata, the versioned record or one indexed native review finding."},
                "finding_group": {"type": "string", "enum": ["concerns", "comments", "final_claim_checks", "revision_review.assessments", "published_findings"],
                                  "description": "Native review group. With finding_index this selects field=finding."},
                "finding_index": {"type": "integer", "minimum": 0, "description": "Zero-based member index within finding_group."},
                "metadata_key": {"type": "string", "description": "Selects field=metadata and reads one top-level key of the versioned artifact record. The workspace file contains the artifact body."},
                "version": {"type": "integer", "minimum": 1, "description": "可选，读取指定版本的原始内容"},
                "artifact_id": {"type": "string", "description": "来自 list_artifacts 的 artifact id。"},
                "offset": {
                    "type": "integer",
                    "description": "从第几个字符开始读（默认 0）。仅用于定位，不要用它把大产物整份读完。",
                },
            },
            "required": ["artifact_id"],
        },
    ),
    _read_artifact,
)


# ── list_artifacts ───────────────────────────────────────────────────────────

async def _list_artifacts(state: State, artifact_type: str | None = None, **_: Any) -> dict:
    rows = state.list_artifacts(artifact_type)
    result = {"status": "success", "artifacts": rows}
    if artifact_type in (None, "manuscript") and state.node_type == "_orchestrator" and state.project_worktree:
        from nodes.writing.author_projects import author_options
        authors = author_options(state)
        if authors:
            result["writing_authors"] = authors
    if artifact_type == "manuscript" and state.node_type == "_orchestrator" and state.project_worktree:
        from core.project_review_scope import manuscript_review_options
        result["manuscript_review"] = manuscript_review_options(state, rows)
    return result


register_tool(
    ToolDefinition(
        name="list_artifacts",
        replayable_read=True,
        description="列出当前 run 可见的 artifact，可按 type 过滤。调度器可查看本会话原作者及其可编辑工程，查询 manuscript 还能核对当前登记稿的版本。",
        parameters_schema={
            "type": "object",
            "properties": {
                "artifact_type": {"type": "string", "description": "可选过滤项。"},
            },
        },
    ),
    _list_artifacts,
)


# v2.0：add_memory / search_memory / promote_memory / archive_memory /
# supersede_memory tool 全部已删除。详情见文件尾的迁移注释。
# Internal Python API (state.save_memory / state.search_memory) 暂保留供
# recall.py / executor.py 使用；update_memory_lifecycle 与 #375 迁移脚本已随
# 记忆系统重建退场（判决拆除·第三波）。


# ── run_bash ─────────────────────────────────────────────────────────────────

#: 模型 shell 里"我要去外面取东西"的形状。名单会漏新写法，所以它只用来**加一段
#: 解释**，从不用来拦截 —— 漏掉的那条照旧按普通失败返回，不会因此被误放行。
_ACQUISITION_SHAPES = (
    "curl ", "wget ", "git clone", "git fetch", "git ls-remote", "git pull",
    "pip install", "pip3 install", "npm install", "apt-get install", "apt install",
    "conda install", "uv pip install", "wget\t", "curl\t",
)

#: 隔离层拒绝连接时，这条通道上会出现的话。
_NETWORK_REFUSAL_SHAPES = (
    "permission denied", "couldn't connect", "could not connect",
    "connection refused", "network is unreachable", "operation not permitted",
    "failed to connect", "temporary failure in name resolution",
    "could not resolve host", "could not resolve hostname", "name or service not known",
    "nodename nor servname provided", "failed to establish a new connection",
)


def _network_refusal_hint(cmd: str, out: str, err: str) -> dict | None:
    """Output can suggest a failed acquisition. It cannot establish the host's connectivity."""
    lowered = f"{cmd}".lower()
    if not any(shape in lowered for shape in _ACQUISITION_SHAPES):
        return None
    text = f"{out}\n{err}".lower()
    if not any(shape in text for shape in _NETWORK_REFUSAL_SHAPES):
        return None
    package = any(part in lowered for part in ("pip install", "pip3 install"))
    return {
        "error_code": "network_unavailable_in_model_shell",
        "network_access": False,
        "host_network_inferred": False,
        "recommended_node": "experiment",
        "recommended_tool": "execute_python" if package else "fetch_resource",
        "safe_to_retry_same_tool": False,
        "error": (
            "输出可能涉及连接或权限问题。普通 shell 未获外网授权，宿主连通性未知。"
            + ("可先用 execute_python(requirements=[包名]) 检查目标解释器，"
               "由获准的执行节点按需准备依赖。仅凭此输出无法判断包是否兼容。"
               if package else
               "下载文件可由 experiment 在授权范围内用 fetch_resource 获取并核验，"
               "只读网页可用 web_fetch。")
        ),
    }


async def _run_bash(state: State, cmd: str, timeout: int | None = None,
                    cwd: str | None = None, **options: Any) -> dict:
    from core import sandbox

    workspace = options.get("workspace")
    timeout = sandbox.command_walltime(timeout, managed=bool(options.get("managed")))
    if options.get("managed"):
        from core.project_workspace import validate_tool_cwd
        if workspace is not None:
            return {"status": "error", "error": "Managed jobs cannot outlive a staged workspace."}
        return await managed_command.run(state, cmd, validate_tool_cwd(state, cwd),
                                         sandbox.model_tool_wall(state), options.get("resource_profile"), timeout)
    if workspace is None:
        return await _bash_process(state, cmd, timeout, cwd, options.get("resource_profile"))
    from core.project_workspace import ProjectWorkspaceError
    from core.workspace_files import execute
    if cwd:
        return {"status": "error", "error": "Workspace commands start in the staged project root. Use relative paths."}

    from core.execution_context_facts import restricted_read_refusal
    if refusal := restricted_read_refusal():
        return {**refusal, "published": []}
    command_result = {}

    async def command(stage, readonly):
        nonlocal command_result
        command_result = await _bash_process(state, cmd, timeout, None, options.get("resource_profile"), stage, readonly)
        return command_result

    try:
        return await execute(state, workspace, command)
    except (ProjectWorkspaceError, OSError) as exc:
        return {**command_result, **getattr(exc, "workspace_receipt", {}),
                "status": "error", "error": str(exc), "published": []}


async def _bash_process(state, cmd, timeout, cwd, resource_profile, stage=None, input_files=()):
    # cmd 非空 = schema minLength:1，派发口核（experiment 的 safe_bash 包装版
    # 自己先过注册表，同一道）。

    # Ordinary code runs within the mandatory node/run OS boundary below.
    # New resources and external effects use their typed authorization tools;
    # command spelling is not an additional workflow permission.
    from shared.lib import dangerous_commands as _dc

    # 等**进程退出**、输出落文件 —— 不接管道。后台子孙攥着管道会让
    # communicate() 永远等不到 EOF（E2E-5 实测：服务 30 秒起好，调用方等了
    # 15.5 小时）。判据必须是"直接子进程退没退"，不是"管道断没断"。
    from core.project_workspace import validate_tool_cwd
    from shared.lib import output_spill as _spill

    try:
        effective_cwd = str(stage or validate_tool_cwd(state, cwd))
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    # 模型的 shell 关进写沙箱：只有本节点目录 + run-local + scratch 可写，
    # 别的节点目录在操作系统层面写不进去（core/sandbox.py，写时失败而非事后取证）。
    # 调度器（只读探查）一个可写根都没有，只剩随命令删掉的私有 scratch（#1187）。
    from core.execution_context_facts import restricted_read_refusal, shell_boundary
    from core.sandbox import limits_for_profile, model_tool_wall

    launch_options = {}
    wall = model_tool_wall(state)
    if stage is not None:
        from core import isolation
        from core.sandbox import ModelToolWall, readonly_overrides_for
        from core.workspace_files import staged_input_grants
        from shared.tools.library.python_exec import _python_binding

        mechanism = isolation.enforcement_snapshot().get("restricted_read_mechanism", "none")
        readonly, grants = staged_input_grants(stage, input_files, mechanism)
        run_root = Path(state.root).resolve()
        packages = run_root / ".harness" / "python-packages"
        if packages.is_dir() and packages.resolve() == packages:
            grants.append(packages)
            _, launch_options["sandbox_environment"] = _python_binding(packages)
        from core.project_workspace import private_run_roots
        wall = ModelToolWall([stage], [*readonly_overrides_for(state), *private_run_roots(state), *readonly])
        launch_options.update(sandbox_staged_workspace=True, sandbox_read_grants=grants)
    else:
        from core.sandbox import research_read_grants

        if grants := research_read_grants(state):
            if refusal := restricted_read_refusal():
                return refusal
            launch_options.update(sandbox_read_grants=list(grants), sandbox_private_cache=True)
    from shared.lib.shell import posix_shell_argv
    shell_prefix = posix_shell_argv(cmd)[:-1]
    shell_facts = {"shell_boundary": shell_boundary(),
                   "shell_executable": shell_prefix[0], "shell_language": "posix-sh",
                   "shell_invocation": shell_prefix}
    if stage is not None:
        shell_facts["shell_boundary"].update(
            restricted_read_mechanism=mechanism, run_local_packages=packages in grants,
        )
    # 大输出不再只读尾部然后删文件 —— 完整输出本来就在临时文件里，超限时把它
    # 保留到 run 目录并把路径带回来（开头那段报错才拿得回）。
    _spill_paths: dict = {}
    from core.research_deadline import wall_window
    async with wall_window(state):
        status, rc, out_b, err_b = await spawn_and_wait(
            cmd, state=state, timeout=timeout, cwd=effective_cwd, shell=True,
            writable_roots=wall.writable_roots, readonly_roots=wall.readonly_roots,
            sandbox_ephemeral=wall.ephemeral,
            **launch_options,
            spill_dir=_spill.spill_root(state), spill=_spill_paths,
            sandbox_limits=limits_for_profile(
                resource_profile, walltime_seconds=timeout
            ))
    out = out_b.decode("utf-8", errors="replace")
    err = err_b.decode("utf-8", errors="replace")
    if status == "unknown":
        from shared.lib.cancellable_subprocess import process_tree_receipt
        result = {
            **shell_facts,
            "status": "unknown", "error_code": "unconfirmed_tool_outcome",
            "outcome": "unknown", "execution_outcome": "unconfirmed",
            "do_not_resubmit": True, "safe_to_retry": False,
            "cmd": cmd[:200], "returncode": None,
            "process_tree_receipt": process_tree_receipt(err),
            "error": "The local process scope has an unconfirmed outcome. Runtime retains ownership; inspect or reconcile the original action before any retry.",
        }
        _spill.attach_stream(result, "stdout_tail", out, _spill_paths.get("stdout_path"))
        _spill.attach_stream(result, "stderr_tail", err, _spill_paths.get("stderr_path"), inline_limit=1500)
        return result
    if status == "spawn_failed":
        return {**shell_facts, "status": "error", "error": f"启动 shell 失败：{err[:300]}"}
    if status == "timeout":
        _r = {**shell_facts, "status": "timeout", "cmd": cmd[:200], "timeout_s": timeout}
        _spill.attach_stream(_r, "stdout_tail", out, _spill_paths.get("stdout_path"))
        _spill.attach_stream(_r, "stderr_tail", err, _spill_paths.get("stderr_path"),
                             inline_limit=1500)
        _r.update({
            "safe_to_retry": False,
            "retry_guidance": (
                "The command may have partial writes. Inspect outputs before an explicit retry."
            ),
        })
        if "HARNESS_SANDBOX_LIMIT walltime" in err:
            _r.update({
                "error_code": "sandbox_resource_exhausted",
                "resource": "walltime",
            })
        return _r
    if status == "cancelled":
        _r = {**shell_facts, "status": "cancelled", "cmd": cmd[:200], "returncode": rc}
        _spill.attach_stream(_r, "stdout_tail", out, _spill_paths.get("stdout_path"))
        _spill.attach_stream(_r, "stderr_tail", err, _spill_paths.get("stderr_path"),
                             inline_limit=1500)
        return _r

    result = {
        **shell_facts,
        "status": "success" if rc == 0 else "error",
        "cmd": cmd[:200],
        "returncode": rc,
    }
    # 超限不丢：全文落盘，回显头尾 + 取回路径。求解器的报错常在**开头**
    # （参数校验 / 网格读取失败），只留尾部等于把最有用的一段扔了。
    _spill.attach_stream(result, "stdout_tail", out, _spill_paths.get("stdout_path"))
    _spill.attach_stream(result, "stderr_tail", err, _spill_paths.get("stderr_path"),
                         inline_limit=1500)
    # envelope 的 `error` 是**给人看的那一句**。不写的话下游只有
    # "Tool execution failed"，命令到底为什么挂的没人看得到（见 core/tool_errors）。
    if rc != 0:
        from core import tool_errors as _errs

        result["error_code"] = _errs.COMMAND_FAILED
        result["error"] = _errs.command_failure_note(rc, result.get("stderr_tail"))
    if rc in {125, 126, 137, 138} and "HARNESS_SANDBOX_LIMIT" in err:
        resource = {
            125: "storage",
            126: "output",
            137: "memory",
            138: "pids",
        }[int(rc)]
        result.update({
            "error_code": "sandbox_resource_exhausted",
            "resource": resource,
            "safe_to_retry": False,
            "retry_guidance": (
                "Do not rerun this command automatically: it may have partial writes. "
                "Inspect outputs, then explicitly resume or choose a larger initial resource_profile."
            ),
        })
    # A successful last pipeline element can hide earlier errors. Keep the actual
    # exit code, and never infer connectivity from an error string.
    _egress = _network_refusal_hint(cmd, out, err)
    if _egress:
        if (rc and result.get("error_code") == _errs.COMMAND_FAILED
                and shell_facts["shell_boundary"]["net_scope"] in {"all", "inet", "tcp"}):
            result.update(_egress)
        else:
            result["network_note"] = _egress["error"]
        state.append_transcript("model_shell_network_refusal", cmd_preview=cmd[:200],
                                returncode=rc, **shell_facts["shell_boundary"])

    # ── 调度器的只读探查 shell 撞了写墙：说清是哪堵墙、该派谁（#1187）──────
    # 墙已经把那一步拒了（操作系统说的「不」就在输出里）；这里只是不让模型对着
    # 一句裸 "Operation not permitted" 去试第二种写法。取外部资源撞的是网络那堵，
    # 上面那条说明更具体，不叠两份。
    if wall.ephemeral and not _egress:
        _refusal = _dc.read_only_shell_refusal(
            out, err, rc, shown=wall.readonly_roots)
        if _refusal:
            result.update(_refusal)
            if rc != 0:
                from core import tool_errors as _errs

                # 框架按设计说不，是循环里正常的一步，不是命令坏了（core/tool_errors）。
                result["error_code"] = _errs.REJECTED
                result["error"] = _refusal["read_only_shell_note"]
            if state.hook_state.get("_deliverable_writes") and getattr(state, "project_worktree", None):
                result["workspace_option"] = "For an authorized file task, run_bash(workspace={inputs: [...], outputs: [...]}), using project-relative paths in the command."
            state.append_transcript(
                "read_only_shell_refused", tool="run_bash",
                cmd_preview=cmd[:200], os_refusal=_refusal["os_refusal"])

    # 起了后台进程却没登记作业 -> 提醒进**工具返回值**（模型下一轮必然看到）。
    # 只提醒不拦截：起临时 http server / tail -f 这类合法用途很多，一刀切会误伤。
    # 但提醒必须走这条路 —— 只写在 harness 里没人读的规则，今天已经数出七次了。
    #
    # 只读探查 shell 不起作业：后台进程随这条命令结束整组收掉了（咽喉的 GROUP_KILL +
    # 启动标记清扫），「去登记」是句错话 —— 照实说它已经没了、作业该派给谁（#1187）。
    try:
        from core import jobs as _jobs
        if wall.ephemeral:
            if _jobs.looks_like_background_launch(cmd):
                result.update(_dc.read_only_shell_facts())
                result["job_registry_reminder"] = (
                    "⛔ 你起的后台进程已随这条命令结束被整组收掉 —— 这条 shell 不起作业。\n"
                    + _dc.READ_ONLY_SHELL_MESSAGE)
                state.append_transcript(
                    "read_only_shell_refused", tool="run_bash",
                    cmd_preview=cmd[:200], os_refusal="background_launch_reaped")
        else:
            hint = _jobs.undeclared_launch_hint(state, cmd)
            if hint:
                result["job_registry_reminder"] = hint
                state.append_transcript("undeclared_background_launch", cmd=cmd[:200])
    except Exception:      # 登记表出任何问题都不该影响命令本身
        pass
    return result


register_tool(
    ToolDefinition(
        name="run_bash",
        shell_source_field="cmd",
        interrupted_recovery=managed_command.recover,
        description=(
            "执行一条 shell 命令并返回 stdout / stderr 的尾部 + returncode。"
            "查依赖先用 inspect_environment，按解释器、项目路径或已知缓存定位。"
            "常规探测避免递归遍历主目录或整盘，这会触发系统隐私弹窗。"
            "适合调任何命令行工具（OpenFOAM / LAMMPS / Gaussian / 本地 git / sed / awk / ...）。"
            "\n普通 shell 未获外网授权。shell_boundary.net_scope 表示后端能限制的范围，"
            "连接失败不能推断宿主断网。检查 Python 依赖可用 execute_python(requirements=[包名])，"
            "省略 code 只检查，不安装。"
            "\n· SSH 连接与远程命令 → 用 `resource(action='connect')` 登记，"
            "再用 `remote_exec` / `remote_job`；不要在此运行 ssh 或 socket 探测。"
            "\n· 只想读网页内容 → 用 `web_fetch`。"
            "\n· 要把源码 / 数据 / 权重 / 二进制**落盘** → 起 experiment 节点，由它走"
            "`describe_acquisition_capabilities` → `fetch_resource`（那条路在一次性边界里"
            "开网、下载后核验 hash 再原子导入）。把 URL、tag/commit、hash 和验收要求"
            "作为 node_inputs 交给它，**别先自己 curl 一把再说**。"
            "\n· 本地 git（status / log / diff / 本地仓库操作）照常可用。"
            "前台探查默认限时一分钟。需要中途观察或断线续接的长计算用 managed。"
            "同一 RunAttempt 内前台命令严格 FIFO 串行；每次 cwd 都是显式权威，"
            "上一条命令的 cd/export/后台进程不会成为下一条命令的隐藏状态。"
            "可在首次调用选择 resource_profile；运行中接近资源上限会自动扩容到"
            "冻结天花板，绝不自动重跑已有部分写入的命令。"
            "拼错或失败时返回非零 returncode 和 stderr_tail —— 据此自行纠错。"
            "输出较短时全文返回；超长时自动全文落盘，返回开头+结尾摘录和 "
            "`stdout_tail_path`，用 read_file 读该路径可取回完整输出（不会丢）。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "cmd": {
                    "type": "string",
                    "minLength": 1,
                    "description": "要执行的 shell 命令（macOS 用系统 /bin/zsh --emulate sh，其他 POSIX 系统用 /bin/sh；Windows 用受管 Bash）。支持管道、重定向、heredoc、pipefail、&& 等；需要 Bash 专属语法时显式调用 bash 或 Bash 脚本。解释器和脚本仍受相同权限边界约束。",
                },
                "managed": {
                    "type": "boolean",
                    "description": "Long computation in a writable node. Keep one sandboxed job through worker restart and await its result. No staged workspace. Omit timeout to use the operator ceiling. For visible intermediate results, flush one JSON line per milestone to stdout: research_progress object with increasing integer seq, unit, outcome and optional evidence, issue, next (strings).",
                },
                "timeout": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 14400,
                    "description": "前台默认一分钟，已知耗时可显式指定秒数。受管作业默认使用部署上限。超时终止进程树。",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选：命令的工作目录。不传则用 runner 的 cwd。",
                },
                "workspace": {
                    "type": "object",
                    "description": "Coordinator only. To clean data, plot or fix/test an ordinary file, list project-relative inputs and outputs. The command starts in a private working copy. Only named outputs are published on success, if originals still match.",
                    "properties": {
                        "mode": {
                            "type": "string", "enum": ["edit", "create", "regenerate"], "default": "edit",
                            "description": "edit starts from existing outputs. create requires new paths. regenerate starts with no outputs and requires fresh files. For create/regenerate keep inputs separate from outputs.",
                        },
                        "inputs": {"type": "array", "items": {"type": "string"}},
                        "from_revision": {
                            "type": "object",
                            "description": "Read declared inputs from a workspace_revision returned by a prior computation. Use mode=create with new output paths, or omit outputs for inspection. Never substitutes current files.",
                            "properties": {
                                "id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                                "files": {"type": "string", "enum": ["inputs", "outputs", "previous"],
                                          "description": "Select staged inputs (default), computed results, or outputs before replacement."},
                            },
                            "required": ["id"], "additionalProperties": False,
                        },
                        "outputs": {"type": "array", "items": {"type": "string"}},
                    },
                    "additionalProperties": False,
                },
                "resource_profile": {
                    "type": "string",
                    "enum": ["small", "standard", "large", "xlarge"],
                    "default": "standard",
                    "description": (
                        "首次命令的初始容量选择；small=1GiB/1CPU，standard=4GiB/2CPU，"
                        "large=16GiB/4CPU，xlarge=32GiB/8CPU。接近上限时框架自动扩容，"
                        "但不会在资源失败后盲目重跑。"
                    ),
                },
            },
            "required": ["cmd"],
        },
        allowed_node_types=None,            # 任何节点都可用（但 harness yaml 的 tools 白名单决定实际授权）
        risk_level="high",                   # 任意 shell 执行 —— 提醒 owner 谨慎
    ),
    _run_bash,
)


# ── query_budget ─────────────────────────────────────────────────────────────

async def _query_budget(state: State, **_: Any) -> dict:
    used = state.tokens_used
    limit = state.tokens_limit
    if limit <= 0:
        # 无限制模式（开发阶段默认）
        return {
            "status": "success",
            "tokens_used": used,
            "tokens_limit": "unlimited",
            "tool_calls_made": state.tool_calls_made,
            "note": "本次 run 未设 token 上限（开发模式）。生产环境用 state.tokens_limit > 0 来启用软上限。",
        }
    pct = used / limit * 100
    return {
        "status": "success",
        "tokens_used": used,
        "tokens_limit": limit,
        "tokens_remaining": max(0, limit - used),
        "pct_used": round(pct, 1),
        "tool_calls_made": state.tool_calls_made,
        "warning": (
            "已超预算！应当尽快收尾并 save_artifact。"
            if pct >= 100 else
            "接近预算上限（>80%）—— 注意节流。"
            if pct >= 80 else
            None
        ),
    }


register_tool(
    ToolDefinition(
        name="query_budget",
        description=(
            "查询本次 run 已用的 LLM token 数 + 上限 + 百分比。"
            "当你不确定还能跑多少轮、或者节点出现循环倾向时调用。"
            "上限默认 1M tokens；超 80% 会返回 warning 提示。"
        ),
        parameters_schema={"type": "object", "properties": {}},
        risk_level="low",
    ),
    _query_budget,
)


# ── request_human_input ──────────────────────────────────────────────────────

#: 代答的出处标记：没有人在场，框架按调用方的推荐项作答（#1053 §3a）。
_UNATTENDED_DEFAULT = "unattended_default"


def _normalize_options(options: Any) -> tuple[list[dict], str]:
    """把 options 规范成 [{label, description}]；返回 (规范化结果, 错误说明)。

    兼容旧的纯字符串数组（历史 harness 还这么写），但**新契约要求带
    description** —— 没有它，人在 UI 上只能看见几个词，判断不了后果。
    """
    if options is None:
        return [], ""
    if not isinstance(options, list):
        return [], "options 必须是数组"     # 非空归 schema minItems，派发口核
    out: list[dict] = []
    for i, item in enumerate(options):
        # id 是选项的身份。调用方给了就用它（语义 id 更好读），没给就按位次派一个
        # 稳定值 —— 位次在**这一次呈递内**足以作为身份：选项集一变 offer_id 就变，
        # 对着旧菜单的答复会被拒绝而不是被沿用。
        #
        # 此前这里产出的是 {label, description}，没有 id —— 那是"选项只有文案、
        # 没有身份"的源头之一（decision_offer 模块头列的抄件 #1）。
        if isinstance(item, str):
            out.append({"id": f"option_{i + 1}", "label": item, "description": ""})
        elif isinstance(item, dict) and str(item.get("label") or "").strip():
            given = str(item.get("id") or "").strip()
            out.append({
                "id": given or f"option_{i + 1}",
                "label": str(item["label"]).strip(),
                "description": str(item.get("description") or "").strip(),
            })
        else:
            return [], f"options[{i}] 需要 {{label, description}}"
    return out, ""


def _only_the_user_can_answer(state: State) -> str | None:
    """这一问是不是连续档也不能代答的；是则返回给人看的理由。

    只有一种：**调度器**在项目里还没有任何研究的时候提问 —— 那时它能问的只有
    「研究什么」，而这件事只有用户能定。代答一次就是替用户开了题：2026-10-30
    node20，新项目、`--continuous`、一句「你好」，调度器问「从哪个方向开题」、
    推荐了组织知识库里存量最多的那个，框架照推荐项代答，三个小时的硬碳储钠课题
    就这么开了（reviewer 第一轮就指出用户原话只有「你好」）。

    判据只看谁在问、盘上有没有研究（`research_under_way`），不读问题的措辞。
    节点在跑自己的活时提的问不在此列 —— 那时研究已经开始了，连续档照旧代答。
    """
    if state.node_type != "_orchestrator":
        return None
    from core.research_situation import research_under_way

    if research_under_way(state):
        return None
    return ("项目里还没有研究，研究什么只有你能定 —— 连续档不替你开题。")


async def _request_human_input(state: State, question: str,
                               context: str = "",
                               options: Any = None,
                               header: str = "",
                               recommended_option_index: int | None = None,
                               human_decision_reason: str = "",
                               **_: Any) -> dict:
    """生成 pause 事件，让 agent_loop 检测到后 unwind 给上层（chat.py）。

    本工具不阻塞 stdin。由 pause_driver 按当前审批模式分派给用户或独立审核。

    返回 `{"status": "pause", "pause_event": {...}}`：
        agent_loop 看到 status=="pause" 就 unwind 到调用方；
        run_node 工具看到子 run 是 pause 状态也跟着 unwind 冒泡。

    工具本身只负责事件**生成**；I/O 处理在调用方。

    旧版 bypass 预设沿用推荐项并写审计事件。当前无人值守模式不打开 bypass。

    例外：项目里还没有研究时调度器的提问（`_only_the_user_can_answer`）照常
    pause，并标上 `needs_a_person` —— 研究什么不归无人值守定。
    """
    # 判决拆除（builtin:957 降格）：这里曾在「有正式 decision package 等人」时拒绝
    # 通用提问。提问本身不改 package 的状态（它仍是 awaiting_human，REVISE→PROCEED
    # 的风险由 package 自身状态守住，不靠拒绝提问）。现在放行，但把等人的
    # package 清单附进 pause 事件与 transcript，人和 referee 都看得见。
    pending_decisions = [{
        "producing_node": entry.get("producing_node"),
        "producing_run_id": entry.get("producing_run_id"),
        "recommended_action": entry.get("decision_recommended_action"),
    } for entry in (state.hook_state.get("pending_post_node_flow") or [])
        if isinstance(entry, dict) and entry.get("decision_state") == "awaiting_human"]
    if pending_decisions:
        state.append_transcript(
            "human_input_requested_while_decision_pending",
            question_preview=(question or "")[:200],
            pending_decisions=pending_decisions,
        )

    normalized, opt_error = _normalize_options(options)
    if opt_error:
        return {"status": "error", "error": opt_error}

    # 契约校验：给了选项就必须给推荐项。**报错要给合法出口**，别只说"不许"。
    if normalized and recommended_option_index is None:
        return {
            "status": "error",
            "error": (
                "给了 options 就必须给 recommended_option_index（0 起）。"
                "推荐项仅供参考，不能代替授权或独立判断。\n"
                "两条出路：① 想清楚哪个最优，带上 recommended_option_index 重问；"
                "② 如果确实没有能推进的选项，那就不是提问而是阻塞 —— 改调 "
                "report_blocker 如实登记。"
            ),
            "options_given": len(normalized),
        }
    if normalized:
        if not 0 <= int(recommended_option_index) < len(normalized):
            return {
                "status": "error",
                "error": (
                    f"recommended_option_index={recommended_option_index} 越界，"
                    f"合法范围 0..{len(normalized) - 1}"
                ),
            }
        # 这里曾有一张「等待/wait/hold」关键词表替模型判推荐项算不算推进
        # （_looks_stalling）。判决拆除（builtin:1000 D）删了：硬编码审美阈值，
        # 「wait for job then analyze」会误伤；推荐什么是判断，判断归模型。

    from shared.lib import dangerous_commands as _dc
    only_the_user = human_decision_reason.strip() or _only_the_user_can_answer(state)
    if _dc.bypass_enabled() and not only_the_user:
        idx = int(recommended_option_index) if normalized else None
        default_answer = normalized[idx]["label"] if normalized else (
            "bypass mode: no human response available; proceed with best judgment.")
        state.append_transcript(
            "human_input_bypassed", question=question,
            n_options=len(normalized),
            selected_option_index=idx,
            answered_by=_UNATTENDED_DEFAULT,
            response_preview=default_answer[:200])
        # 代答照旧（连续档不停人，wangd 2026-08-19），但结果要**自己说出是谁答的**
        # （#1053 §3a）。此前只有一个 `bypassed: True`，形状和真人答复（resume_loop
        # 回填的 {status, response, asked_by}）几乎一样 —— 梅雨项目里模型据此在
        # 终稿写「用户选择了改纯文献机制综述」，而 session_messages 里根本没有这条
        # 用户消息。`answered_by` 只出现在代答路径上；真人答复没有这个键。
        return {
            "status": "success",
            "response": default_answer,
            "bypassed": True,
            "answered_by": _UNATTENDED_DEFAULT,
            "answer_note": (
                "这不是用户的选择：本会话处于连续（无人值守）档或 --bypass-permissions，"
                "没有人在场作答，框架按你自己给的推荐项代答"
                + (f"（选了「{default_answer}」）" if normalized else "")
                + "。叙述时写「无人确认，按推荐默认采用」，不要写成「用户选择了 …」"
                "或「用户同意 …」。"),
            "asked_by": state.node_type,
            **({"pending_decisions": pending_decisions} if pending_decisions else {}),
        }

    state.append_transcript("human_input_requested", question=question,
                              n_options=len(normalized),
                              recommended_option_index=recommended_option_index,
                              **({"needs_a_person": only_the_user} if only_the_user else {}))
    # 「只能由人本人答」随这一问走 —— 自动作答的各条路只读它，不再各判一次。
    from core.pause_driver import NEEDS_A_PERSON_KEY

    person_only = {NEEDS_A_PERSON_KEY: only_the_user} if only_the_user else {}

    # 有选项 = 一次呈递。走 Offer，而不是在这里第二次构造选项集 —— 这条路此前
    # 产出无 id 的 {label, description}，于是同一个平台上存在两种 pause：一种
    # 选项有身份（decision package），一种没有（这里）。下游只好两种都兼容，
    # 兼容代码就是漏字段的地方。
    if normalized:
        from uuid import uuid4

        from core.decision_offer import PAUSE_OFFER_KEY, Choice, Offer

        choices = tuple(
            Choice(id=o["id"], label=o["label"], description=o.get("description") or "")
            for o in normalized
        )
        offer = Offer(
            decision_id=f"{state.run_id}:q{uuid4().hex[:8]}",
            kind="structured_question",
            question=question,
            choices=choices,
            context=context,
            recommended_id=choices[recommended_option_index].id,
            facts={"header": (header or "")[:12]},
        )
        pause_payload = offer.to_pause_payload()
        pause_event = {
            **pause_payload,                 # 整份摊开，不挑字段
            PAUSE_OFFER_KEY: pause_payload,  # 可整体搬运的那份
            "header": (header or "")[:12],
            "asking_node_type": state.node_type,
            "asking_run_id": state.run_id,
            "metadata": {
                "type": "structured_question",
                "header": (header or "")[:12],
                **person_only,
            },
        }
    else:
        # 自由文本问答：没有选项集，也就没有呈递可言。
        pause_event = {
            "question": question,
            "context": context,
            "header": (header or "")[:12],
            "asking_node_type": state.node_type,
            "asking_run_id": state.run_id,
            "metadata": {"type": "structured_question", "header": (header or "")[:12],
                         **person_only},
        }
    if pending_decisions:
        pause_event["pending_decisions"] = pending_decisions
    return {"status": "pause", "pause_event": pause_event}


register_tool(
    ToolDefinition(
        name="request_human_input",
        description=(
            "在节点执行中暂停，向人类用户提问并等待回答。"
            "适合：研究方向决策、超出节点权限的判断、需要领域专家确认。"
            "不适合：日常进度更新、能自己决定的事 —— 那些应该自己做。"
            "确实缺少用户信息、判断或新授权时，填写 human_decision_reason；"
            "这类问题会保留给用户回答，已有授权不代表这些信息可以凭空补出。"
            "给 options 时**必须**同时给 recommended_option_index。推荐项仅供参考，"
            "不能代替授权或独立判断。无人值守时缺少人工决定应报告阻碍或采用已授权的替代方案。"
            "选项必须都是能推进的动作，不要放「等待/先不动」——那会让无人值守停摆。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "具体的决策问题。"},
                "context": {
                    "type": "string",
                    "description": (
                        "给人判断所需的事实、来源与限制。说明为什么现在要问、"
                        "有何不确定性、推荐的依据和执行范围。"
                    ),
                },
                "header": {
                    "type": "string",
                    "description": "≤12 字的短标签，UI 上做 chip 用（如「采样方案」「预算」）。",
                },
                "options": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 5,
                    "items": {
                        # 历史 harness 传纯字符串数组，代码兼容；契约照实声明
                        "type": ["object", "string"],
                        "properties": {
                            "label": {"type": "string", "description": "1-5 个词的选项名。"},
                            "description": {
                                "type": "string",
                                "description": (
                                    "具体会得到什么、主要代价或局限、是否影响原件。"
                                    "推荐项要说明推荐理由。"
                                ),
                            },
                        },
                        "required": ["label", "description"],
                    },
                    "description": (
                        "2-5 个**具体动作**选项。每项必须带 description 说明后果。"
                        "不要放「等待」「先不动」这类不推进的选项 —— 无人值守时它们"
                        "会让研究停摆；真的无路可走就别问，直接 report_blocker。"
                        "（人始终可以自由作答，不必受选项限制。）"
                    ),
                },
                "recommended_option_index": {
                    "type": "integer",
                    "description": (
                        "**给了 options 就必须给**：你推荐第几个（0 起）。"
                        "仅用于说明你的建议，不构成用户授权。"
                    ),
                },
                "human_decision_reason": {
                    "type": "string",
                    "description": (
                        "为何必须由用户提供信息、作出判断或新授权；普通专业判断由你处理。"
                    ),
                },
            },
            "required": ["question"],
        },
        risk_level="medium",
    ),
    _request_human_input,
)


# ── 出网授权：撞墙时问人，别只打印一句"去改环境变量"（#770）──────────────────


async def _request_network_access(state: State, host: str = "", reason: str = "",
                                  what_for: str = "", redirect_of: str = "", scope: str = "run",
                                  **_: Any) -> dict:
    # `**_`：工具注册表会扫这件事 —— 没有兜底的话，LLM 多传一个字段就是 TypeError，
    # 而那会把一次本来能成的授权变成一次工具崩溃。
    from core.capability_grants import covers_request, request_network_grant

    host = str(host or "").strip()
    if not host:
        return {"status": "error",
                "error": "request_network_access 需要 host（或一整条 URL）"}
    if covers_request(state, host, scope):
        return {
            "status": "success",
            "already_granted": True,
            "message": f"{host} 在本次 run 里已经批过了，直接取即可。",
        }
    return request_network_grant(state, host, reason, what_for=what_for,
                                 redirect_of=redirect_of, scope=scope)


register_tool(
    ToolDefinition(
        name="request_network_access",
        description=(
            "撞到出网白名单时，把「要连哪个主机、为什么」呈给用户，等他点允许。"
            "批准**只在本次 run 内有效**：随恢复断点保存、不写环境变量、不含子域。"
            "适合：需要某个科学数据源 —— 内置白名单里一个都没有，全是装软件用的。"
            "不适合：装依赖（pypi / github 本来就在白名单里）。"
            "被拒绝就换一条路或如实 report_blocker，不要反复问同一个域。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "host": {
                    "type": "string",
                    "description": "主机名或一整条 URL（会自己取主机部分）。",
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "为什么这一步需要连它 —— 人就靠这句判断。"
                        "别写「需要访问网络」这种没有信息的话。"
                    ),
                },
                "what_for": {
                    "type": "string",
                    "description": "要取的具体东西（数据集名、文件、API 端点）。",
                },
                "scope": {"type": "string", "enum": ["run", "descendants"], "description": "默认只限本次；需要子运行复用时向人明确申请"},
                "redirect_of": {
                    "type": "string",
                    "description": (
                        "如果是被某个**已授权**的域 302 到这里的，填那个域。"
                        "实测活例：huggingface.co 的权重文件会重定向到 "
                        "us.aws.cdn.hf.co —— 声明得再完整也只有跑到那一步才知道。"
                    ),
                },
            },
            "required": ["host", "reason"],
        },
        risk_level="medium",
    ),
    _request_network_access,
)



# ── read_file ────────────────────────────────────────────────────────────────

_DEFAULT_LIMIT_LINES = 2000


def _dir_listing(directory, *, limit: int = 40) -> str:
    """把一个目录的内容渲染成一行 —— **空目录也必须有话说**。

    2026-08-21 事故的点火点就在这里的旧写法 `if entries:` 上：curator 去读
    `.research/orchestration/artifacts/curator_dreaming_report.md`，那个目录当时
    是**空的**，于是这条提示被静默跳过，模型拿到的是光秃秃一句"找不到文件"——
    连"这个目录是空的"都没告诉它。它只能继续猜同一个名字，连猜 64 次。

    "该目录存在且为空"是一个**确定的、可行动的事实**：它一次就排除掉整棵子树。
    把它咽下去，等于把模型唯一的破局信息扣住了。
    """
    try:
        names = sorted(x.name + ("/" if x.is_dir() else "") for x in directory.iterdir())
    except Exception as e:
        return f"{directory} 无法列出（{type(e).__name__}）"
    if not names:
        return f"{directory} **存在但是空的**（0 个条目）—— 你要找的东西不在这里，换个地方找。"
    shown = names[:limit]
    more = f"…（共 {len(names)} 项，只列前 {limit} 项）" if len(names) > limit else ""
    return f"{directory} 下现有（共 {len(names)} 项）：{', '.join(shown)}{more}"


def _missing_file_hint(state, abs_path) -> str:
    """文件不存在时，把**真实存在的邻居**列出来。

    E2E v18 实测：agent 反复去 `.research/orchestration/experiment/README.md`、
    `.research/orchestration/MEMORY.md` 找东西 —— 真实位置是工作区根下的
    `experiments/README.md` 和 `MEMORY.md`。报错只说"找不到 <路径>"，它只能
    继续猜，连挂 5 次。

    项目铁律是"报错必须列出正确答案"。这里照做：给出最近的**存在的**祖先目录
    下现有什么，以及同名文件在工作区里的真实位置。

    ⚠️ 三个出口都不许静默（2026-08-21 事故）：空目录要说"空"，找不到同名文件要
    说"整个工作区都没有"。**"我查了，没有"和"我没查"对模型是天差地别的两件事**，
    而旧实现把前者渲染成了后者 —— 两个 `if xxx:` 一言不发地跳过去。
    """
    from pathlib import Path

    hints: list[str] = []
    try:
        from core.project_workspace import _scratch_scope, run_scratch_directory

        # A fresh scope may not even have a directory yet. Never list its
        # parent, which contains other studies' draft directories.
        floor = None
        if _scratch_scope(state):
            scratch = run_scratch_directory(state).resolve()
            if abs_path.is_relative_to(scratch):
                if abs_path == scratch:
                    return ""
                floor = scratch
        ancestor = abs_path.parent
        while ancestor != floor and not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if ancestor.exists() and ancestor.is_dir():
            hints.append(_dir_listing(ancestor))
    except Exception:
        pass

    # ⚠️ 这里必须用 project_worktree，不能用 workspace_root。
    #
    # `state.workspace_root` 的名字骗人：它是**节点自己的目录**
    # （core/project_workspace.bind_project_workspace 把它设成 root/<owned>），
    # 真正的工作区根是 `project_worktree`。
    #
    # 这条提示的职责是**把模型从错误的坐标系里拽出来** —— 它触发的时刻，
    # 恰恰是"按自己目录解析"已经出错的时刻。若搜索也限定在自己目录里，
    # 输出就是同义反复。v22 实测原话：`工作区里叫 artifacts 的文件在：artifacts`。
    # 89 次路径失败一次都没被纠正过，根因就是这里：**唯一能破框的机制自己在框里。**
    #
    # 给绝对路径，不给相对路径：相对于谁，正是模型此刻搞错的那件事。
    try:
        root = getattr(state, "project_worktree", None) or getattr(state, "workspace_root", None)
        if root:
            found = [str(m) for m in list(Path(root).rglob(abs_path.name))[:8]
                     if ".git" not in m.parts and m != abs_path]
            if found:
                hints.append(f"工作区里叫 {abs_path.name} 的在（绝对路径，可直接用）："
                             + ", ".join(found))
            else:
                # 空结果是**结论**，不是"没查到东西所以别说话"。说出来，模型才
                # 知道这个名字整棵树都没有，不必再换个目录试同一个名字。
                hints.append(f"整个工作区里**没有任何**叫 {abs_path.name} 的文件 —— "
                             f"这个名字是错的（或者这个文件还没被创建），"
                             f"换个名字或先用 list_files 看清楚有什么。")
    except Exception:
        pass

    return ("\n" + "\n".join(hints)) if hints else ""


def _original_import_path(state: State, body: Path) -> str | None:
    """Legacy broken previews may point to an original; recheck normal scope."""
    from core.secrets import is_sensitive_path
    from core.project_workspace import ProjectWorkspaceError
    for item in state.list_artifacts():
        artifact_id = item.get("id")
        head = state.artifact_head(artifact_id)
        target = state.find_artifact_path(artifact_id)
        if head is None or target is None or target.resolve() != body.resolve():
            continue
        source = (head.provenance or {}).get("source_path")
        if not source:
            continue
        try:
            original = _resolve_path(state, source)
            if original.resolve() != body.resolve() and original.is_file() and not is_sensitive_path(original):
                return str(original)
        except (OSError, ValueError, PermissionError, ProjectWorkspaceError):
            pass
    return None


def _read_media_text(state: State, path: Path, raw: bytes, *, offset: int,
                     limit: int, max_chars: int) -> dict:
    import hashlib
    from shared.lib.source_text import media_type, source_text, source_observation
    sha = hashlib.sha256(raw).hexdigest()
    media = media_type(raw)
    try:
        text, extraction = source_text(path, raw=raw)
    except Exception as exc:
        is_image = str(media or "").startswith("image/") or path.suffix.lower() in {
            ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
        }
        note = (
            "This file is a binary image, not UTF-8 text. Original bytes are unchanged; "
            "use inspect_visual_source (or inspect_paper_pages for PDFs) to examine it visually."
            if is_image
            else "Original bytes are unchanged. Use a native reader, OCR or image inspection; this is not readable source text."
        )
        result = {"status": "error", "path": str(path), "media_type": media,
                  "sha256": sha, "size_bytes": len(raw), "extraction": "unavailable",
                  "error": f"Text extraction unavailable: {type(exc).__name__}: {exc}",
                  "note": note}
        original = _original_import_path(state, path)
        if original:
            result["original_source_path"] = original
            result["note"] += " The existing original can be read separately at original_source_path; its current version has not been verified here."
        return result
    lines = text.splitlines()
    start = max(0, int(offset))
    count = max(1, int(limit))
    budget = max(1, min(int(max_chars), 60000))
    selected = []
    used = 0
    capped = partial = False
    for index in range(start, min(len(lines), start + count)):
        numbered = f"{index + 1}\t{lines[index]}"
        cost = len(numbered) + bool(selected)
        if used + cost > budget:
            capped = True
            if not selected:
                selected.append(numbered[:budget])
                partial = True
            break
        selected.append(numbered)
        used += cost
    content = "\n".join(selected)
    end = start + len(selected)
    state.files_read.add(str(path))
    observation = source_observation(path=path, sha256=sha, extraction=extraction,
        offset=start, content=content, position_unit="numbered_lines",
        read_lines=len(selected), total_lines=len(lines), partial_line=partial)
    result = {"status": "success", "path": str(path), "media_type": media,
              "sha256": sha, "size_bytes": len(raw), "extraction": extraction,
              "content": content, "offset": start, "total_chars": len(text),
              "position_unit": "numbered_lines", "lines_returned": len(selected),
              "total_lines": len(lines), "truncated": end < len(lines) or capped,
              "next_offset": end if end < len(lines) else None,
              "_source_observations": [observation],
              "note": ("No extractable text; scanned pages need OCR/visual inspection."
                       if not text.strip() else "Line numbers address extracted text, not PDF bytes. Extraction does not verify scientific conclusions.")}
    if capped:
        result.update(chars_capped=True, partial_line=partial)
        if partial:
            result["note"] += " The first extracted line exceeded max_chars; its remainder is not available through line pagination. Increase max_chars or use read_writing_source character pagination."
    return result



def _read_file_revision(state: State, args: dict):
    from shared.lib.source_text import file_revision

    return file_revision(_resolve_path(state, args["path"]))


async def _read_file(state: State, path: str, offset: int = 0,
                     limit: int | None = None, max_chars: int | None = None, **_: Any) -> dict:
    """读文件，输出**有界**。

    有界读原则（同 KB 的 find/read 分离）：工具输出的大小必须与被读对象的
    大小无关。行寻址保证不了这一点 —— 2026-08-04 实测：模型对一个
    1,999,210 bytes / 0 换行的 JSON 调 `read_file(limit=5)`（要 5 行），
    旧实现返回全部 2MB，context 冲到 625k；压缩把 85 条消息压成 13 条却只
    降到 610k，因为体积全在**一条**消息里，压缩只能删消息不能切消息。

    所以字节上限对 content 无条件生效，不再"给了 limit 就关掉"。截断时
    `bytes_capped=True` 且 `partial_line` 说明最后一行是否被切断 —— 模型
    必须能分辨"读完了"和"读到上限了"。
    """
    abs_path = _resolve_path(state, path)
    # issue #279：/proc/self/environ 之类是"整个进程的秘密"的直通车，不是研究
    # 数据。这是第一道；真正的兜底是 tool_registry 出口的值脱敏（换个工具
    # `cat` 一下就绕过路径检查了）。拒绝理由里绝不带文件内容。
    from core.secrets import is_sensitive_path
    denied = is_sensitive_path(abs_path)
    if denied:
        state.append_transcript("sensitive_path_read_denied",
                                path=str(abs_path), tool="read_file")
        return {"status": "error", "error": denied}
    if not abs_path.exists():
        return {"status": "error",
                "error": f"找不到文件：{abs_path}{_missing_file_hint(state, abs_path)}"}
    if not abs_path.is_file():
        # 2026-08-21 事故里这条撞了 18 次，每次烧掉一整轮 LLM：框架此刻**已经知道
        # 答案**（它就是个目录，一次 iterdir 的事），却只回一句"不是文件"，让模型
        # 再花一轮去猜子项名字。报错必须列出正确答案 —— 这里把清单直接给足，
        # 模型下一轮就能读对的路径。
        #
        # 仍然盖 error 章：它要的那次"读文件"确实没做成，本层无权把它说成成功。
        return {
            "status": "error",
            "error": (f"{abs_path} 是**目录**，不是文件。read_file 只能读文件。\n"
                      f"{_dir_listing(abs_path)}\n"
                      f"要读其中某个文件，直接 read_file 那个文件的完整路径；"
                      f"要继续往下逛用 list_files。"),
        }

    start = max(0, int(offset))
    max_lines = _DEFAULT_LIMIT_LINES if limit is None else max(1, int(limit))

    try:
        # Magic and decoding describe actual bytes; a .tex label is no evidence
        # that an imported PDF (or a legacy damaged PDF preview) is TeX.
        from shared.lib.source_text import media_type, numbered_page, source_observation
        with abs_path.open("rb") as source:
            sample = source.read(8192)
            media = media_type(sample)
            if media != "text/plain" or sample.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
                raw = sample + source.read()
                result = _read_media_text(state, abs_path, raw, offset=offset,
                                         limit=max_lines, max_chars=60000 if max_chars is None else max_chars)
                from core.project_review_scope import observe_material_read
                observe_material_read(state, result)
                material = _material_relpath(state, abs_path)
                if material:
                    from shared.lib.external_content import frame_payload
                    from shared.tools.library.materials_extract import witness_for
                    result = frame_payload(result, via="resources", source=material,
                                           witness=witness_for(abs_path))
                return result
            source.seek(0)
            page = await numbered_page(source, start=start, limit=max_lines, byte_limit=_MAX_READ_BYTES)
        selected, total_lines, size = page.lines, page.total_lines, page.size
        bytes_capped = page.bytes_capped
        partial_line = page.partial_line
    except Exception as e:
        return {"status": "error", "error": f"读文件失败：{type(e).__name__}: {e}"}

    # 带行号返回（Claude Code 风格：`{N}\t{content}`），方便 LLM 引用行号做 edit
    numbered = "\n".join(selected)
    end = start + len(selected)

    # 标记为已读，write/edit 才能继续
    state.files_read.add(str(abs_path))
    if (versions := _research_file_versions(state, abs_path)) is not None:
        versions[str(abs_path)] = page.sha256

    result = {
        "status": "success",
        "path": str(abs_path),
        "content": numbered,
        "lines_returned": len(selected),
        "total_lines": total_lines,
        "size_bytes": size,
        "sha256": page.sha256, "media_type": "text/plain",
        "extraction": "numbered_text", "position_unit": "numbered_lines",
        "offset": start,
        "_source_observations": [source_observation(path=abs_path,
            sha256=page.sha256, extraction="numbered_text", offset=start,
            content=numbered, position_unit="numbered_lines",
            read_lines=len(selected), total_lines=total_lines)],
        "truncated": end < total_lines or bytes_capped,
        "next_offset": end if end < total_lines else None,
    }
    if bytes_capped:
        result["bytes_capped"] = True
        result["partial_line"] = partial_line
        if partial_line:
            # 单行超上限：行寻址翻不了页。说清"这行的后半你再也拿不到了"，
            # 否则模型会以为 next_offset 能把它补齐 —— 那是静默丢内容。
            result["note"] = (
                f"第 {end} 行本身超过单次输出上限 {_MAX_READ_BYTES} bytes，已截断"
                f"（文件共 {size} bytes）。**这一行的剩余部分不会出现在后续任何"
                f"分页里** —— 行寻址翻不动这种文件。要完整内容请用 run_bash 里的 "
                f"jq/python 抽字段，或先把它拆成多行。"
            )
        else:
            result["note"] = (
                f"输出到达单次上限 {_MAX_READ_BYTES} bytes，只返回了 {len(selected)} 行。"
                f"用 offset={end} 接着读。"
            )
    # #730：sources/ 下是用户交来的外部材料（含解开的归档）。读进对话只许走数据框：
    # 控制标签转义（文件字节不改，这一层转义）、带出处、解包时落的见证一并呈现。
    material = _material_relpath(state, abs_path)
    from core.project_review_scope import observe_material_read
    observe_material_read(state, result)
    if material:
        from shared.lib.external_content import frame_payload
        from shared.tools.library.materials_extract import witness_for

        result = frame_payload(result, via="resources", source=material,
                               witness=witness_for(abs_path))
    return result


def _material_relpath(state: State, abs_path: Path) -> str | None:
    """Frame uploaded materials even when read-only extraction used private scratch."""
    worktree = getattr(state, "project_worktree", None)
    if not worktree:
        return None
    from core.materials import materials_dir

    try:
        root = Path(worktree).resolve()
        resolved = abs_path.resolve()
        base = materials_dir(root).resolve()
    except OSError:
        return None
    if base in resolved.parents:
        return resolved.relative_to(root).as_posix()
    from core.project_workspace import private_node_work_directory

    private = private_node_work_directory(state) / "materials"
    if private in resolved.parents:
        return "scratch/materials/" + resolved.relative_to(private).as_posix()
    return None


register_tool(
    ToolDefinition(
        name="read_file",
        read_revision=_read_file_revision,
        replayable_read=True,
        description=(
            "读文本带行号（offset/limit 为行）；按真实字节识别 PDF 并提取文本，PDF offset/limit 同样为提取文本行，max_chars 是独立上界，不解码二进制。"
            "默认返回前 2000 行，且**输出恒 ≤ 256KB**（与文件大小无关）。"
            "到上限时 truncated/bytes_capped=true；partial_line=true 表示最后一行"
            "本身就超上限（单行巨型 JSON），这种文件行寻址翻不动，改用 run_bash 里的 jq/python。"
            "返回的 content 每行格式 `{行号}\\t{内容}`，方便后续 edit_file 引用。"
            "收到 result_page 时，先用 read_tool_result 按 field 和 next_offset 续读当前回执，"
            "已知条目可用 find 直接定位。读完回执后再按 source_next_offset 读取文件下一段。"
            "路径相对所属工作目录解释；历史 run 记录仍可只读访问，可传绝对路径。"
            "写入和局部修改遵循同一所属工作区权限。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径（所属工作目录相对、Project 坐标或权限内绝对路径）。"},
                "offset": {"type": "integer", "default": 0, "minimum": 0,
                           "description": "从第几行（0-indexed）；PDF 指真实提取文本的行。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10000,
                          "description": "最多读多少行。默认 2000。"},
                "max_chars": {"type": "integer", "minimum": 1, "maximum": 60000,
                              "description": "PDF/编码文本提取的独立字符上界，默认60000；offset/limit仍按行分页。"},
            },
            "required": ["path"],
        },
        risk_level="low",
    ),
    _read_file,
)


# ── list_files / search_files（P6：通用文件工具，artifact CRUD 的替身）────────
#
# P6 前提：不是每个节点都有 bash。删 list_artifacts / search_artifacts 之前，
# 枚举和检索必须有通用工具兜住，边界与 read_file 完全一致（读全 worktree、
# 输出有界、敏感路径拒绝）。

#: 遍历时剪掉的目录名。与 project_repository._frozen_register 同一份判断：
#: 这些目录里没有模型该找的东西，逐层爬只会烧 IO 和输出预算。
_TRAVERSAL_PRUNE = frozenset({".git", "cache", "node_modules", "__pycache__", ".venv"})


def _iter_files_bounded(root, glob_pattern: str | None, cap: int):
    """有界遍历：最多返回 cap 个文件路径，剪掉 _TRAVERSAL_PRUNE。

    返回 (paths, scanned_all)。scanned_all=False 表示还有没看完的 —— 调用方
    必须把这一点告诉模型，"列到上限"和"列完了"是两个不同的事实。
    """
    import fnmatch as _fn

    out: list = []
    scanned_all = True
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if entry.name not in _TRAVERSAL_PRUNE:
                    stack.append(entry.path)
                continue
            rel = os.path.relpath(entry.path, root)
            if glob_pattern and not _fn.fnmatch(rel, glob_pattern):
                continue
            if len(out) >= cap:
                scanned_all = False
                return out, scanned_all
            out.append(entry.path)
    return out, scanned_all


async def _list_files(state: State, path: str = ".", glob: str | None = None,
                      max_entries: int = 200, **_: Any) -> dict:
    """列目录 / 按 glob 找文件。输出有界（max_entries 封顶）。"""
    abs_path = _resolve_path(state, path)
    from core.secrets import is_sensitive_path
    denied = is_sensitive_path(abs_path)
    if denied:
        return {"status": "error", "error": denied}
    if not abs_path.exists():
        return {"status": "error",
                "error": f"找不到目录：{abs_path}{_missing_file_hint(state, abs_path)}"}
    cap = max(1, min(int(max_entries), 1000))
    if abs_path.is_file():
        st = abs_path.stat()
        return {"status": "success", "entries": [
            {"path": str(abs_path), "size_bytes": st.st_size}], "truncated": False}
    if glob:
        files, scanned_all = _iter_files_bounded(abs_path, glob, cap)
        entries = []
        for f in files:
            try:
                entries.append({"path": os.path.relpath(f, abs_path),
                                "size_bytes": os.path.getsize(f)})
            except OSError:
                continue
        return {"status": "success", "root": str(abs_path),
                "entries": entries, "truncated": not scanned_all}
    try:
        children = sorted(os.scandir(abs_path), key=lambda e: e.name)
    except OSError as e:
        return {"status": "error", "error": f"读目录失败：{type(e).__name__}: {e}"}
    entries = []
    truncated = False
    for entry in children:
        if len(entries) >= cap:
            truncated = True
            break
        if entry.is_dir(follow_symlinks=False):
            entries.append({"path": entry.name + "/", "dir": True})
        else:
            try:
                entries.append({"path": entry.name,
                                "size_bytes": entry.stat().st_size})
            except OSError:
                continue
    return {"status": "success", "root": str(abs_path),
            "entries": entries, "truncated": truncated}


async def _search_files(state: State, pattern: str, path: str = ".",
                        glob: str | None = None, max_matches: int = 50,
                        ignore_case: bool = False, **_: Any) -> dict:
    """在文件里按正则找行。输出有界：命中数、单行长度、总字节都封顶。"""
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as e:
        return {"status": "error", "error": f"正则不合法：{e}"}
    abs_path = _resolve_path(state, path)
    from core.secrets import is_sensitive_path
    if not abs_path.exists():
        return {"status": "error",
                "error": f"找不到路径：{abs_path}{_missing_file_hint(state, abs_path)}"}
    cap = max(1, min(int(max_matches), 500))
    files, scanned_all = (
        ([str(abs_path)], True) if abs_path.is_file()
        else _iter_files_bounded(abs_path, glob, 2000)
    )
    matches: list[dict] = []
    out_bytes = 0
    skipped_sensitive = 0
    from core.review_dialogue import withheld_files
    withheld = withheld_files(state)
    for f in files:
        fp = Path(f)
        if withheld and fp.resolve() in withheld:
            continue
        if is_sensitive_path(fp):
            skipped_sensitive += 1
            continue
        try:
            with fp.open("r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    if len(matches) >= cap or out_bytes > _MAX_READ_BYTES:
                        scanned_all = False
                        break
                    if rx.search(line):
                        text = line.rstrip("\n")[:400]
                        rel = os.path.relpath(f, abs_path) if abs_path.is_dir() else fp.name
                        matches.append({"file": rel, "line": lineno, "text": text})
                        out_bytes += len(text.encode("utf-8", errors="replace")) + 40
        except OSError:
            continue
        if len(matches) >= cap or out_bytes > _MAX_READ_BYTES:
            scanned_all = False
            break
    result = {"status": "success", "root": str(abs_path), "pattern": pattern,
              "matches": matches, "truncated": not scanned_all}
    if skipped_sensitive:
        result["skipped_sensitive_files"] = skipped_sensitive
    return result


register_tool(
    ToolDefinition(
        name="list_files",
        result_view=RecordView("entries", ("path", "size_bytes"), metadata=("truncated", "root")),
        replayable_read=True,
        description=(
            "列目录内容，或按 glob 模式找文件（如 `glob=\"**/*.json\"`）。"
            "输出有界（默认 200 条封顶，truncated=true 表示还有没列完的）。"
            "路径相对所属工作目录解释；项目工作区内可读任何节点的目录"
            "（读跨节点、写不跨节点）。.git / cache 类目录不进遍历。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": ".",
                         "description": "目录或文件路径（相对所属工作目录或绝对）。"},
                "glob": {"type": "string",
                         "description": "可选 glob 模式，相对 path 匹配（如 `experiments/artifacts/*.json`）。"},
                "max_entries": {"type": "integer", "default": 200, "minimum": 1,
                                "maximum": 1000},
            },
            "required": ["path"],
        },
        risk_level="low",
    ),
    _list_files,
)

register_tool(
    ToolDefinition(
        name="search_files",
        result_view=RecordView("matches", ("file", "line", "text"),
                               metadata=("truncated", "root", "skipped_sensitive_files")),
        replayable_read=True,
        description=(
            "在文件里按正则搜行（相当于 grep -rn）。返回 file/line/text 三元组，"
            "输出有界（默认 50 条命中封顶，truncated=true 表示没搜完）。"
            "可用 glob 限定文件范围。项目工作区内可搜任何节点的目录。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "minLength": 1, "description": "正则表达式。"},
                "path": {"type": "string", "default": ".",
                         "description": "起点目录或单个文件。"},
                "glob": {"type": "string", "description": "可选 glob 限定（如 `*.md`）。"},
                "max_matches": {"type": "integer", "default": 50, "minimum": 1,
                                "maximum": 500},
                "ignore_case": {"type": "boolean", "default": False},
            },
            "required": ["pattern"],
        },
        risk_level="low",
    ),
    _search_files,
)


# ── write_file ───────────────────────────────────────────────────────────────

def _research_file_versions(state, path):
    """Per-worker witnesses for collaborative workspaces and manuscript edits."""
    hooks = getattr(state, "hook_state", None)
    if hooks is None or not (hooks.get("_conversation_workspace") or getattr(state, "node_type", None) == "writing"):
        return None
    project = getattr(state, "project_worktree", None)
    if not project or not path.is_relative_to(Path(project).resolve()):
        return None
    return hooks.setdefault("_research_file_versions", {})


def _write_observed_file(state, path, data, *, base_sha256=None):
    """Publish a replacement under the registry write lease.

    An exact edit is computed on one byte revision. A prior read or a focused
    excerpt may constrain that revision further, but never grants write access.
    """
    import hashlib

    versions = _research_file_versions(state, path)
    key = str(path)
    expected = versions.get(key) if versions is not None else None
    focus = (getattr(state, "hook_state", None) or {}).get("_edit_file_focus") or {}
    is_target = focus.get("path") == key
    focused = focus.get("sha256") if is_target else None
    # A local excerpt can pin a literal edit. Replacing its entire source
    # requires a read of that file, including when the excerpt was ambiguous.
    if versions is not None and base_sha256 is None and expected is None:
        if is_target or (state.hook_state.get("_conversation_workspace") and path.exists()):
            raise ValueError("Read the existing project file with read_file before replacing it.")
    revisions = {r for r in (expected, focused, base_sha256) if r is not None}
    if len(revisions) > 1:
        raise ValueError("Workspace version conflict: read_file again and merge the changes.")
    result = _write_file_content(state, path, data, expected_sha256=next(iter(revisions), None))
    if is_target:
        state.hook_state.pop("_edit_file_focus", None)
    if versions is None:
        return result
    versions[key] = hashlib.sha256(data).hexdigest()
    if (getattr(state, "node_type", None) == "_orchestrator"
            and state.hook_state.get("human_intake_ref")):
        relative = path.relative_to(Path(state.project_worktree).resolve()).as_posix()
        state.hook_state.setdefault("_assignment_writes", {})[relative] = versions[key]
    return result


def _write_file_content(state: State, path: Path, data: bytes, *, expected_sha256=None) -> int:
    import hashlib
    from tempfile import NamedTemporaryFile
    from stat import S_IMODE
    from core.side_effect_contract import requires_new_evidence

    if requires_new_evidence(state, path):
        if expected_sha256 is not None:
            raise ValueError("Workspace version conflict: only new evidence can be created.")
        with path.open("xb") as stream:
            return stream.write(data)
    project = getattr(state, "project_worktree", None)
    root_delivery = project is not None and path.parent == Path(project).resolve()
    if expected_sha256 is None and not root_delivery:
        return path.write_bytes(data)
    # Replacing the directory entry never truncates a different file through
    # a link introduced between resolving the target and writing the bytes.
    try:
        mode = S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None
    if mode is not None and not os.access(path, os.W_OK):
        raise PermissionError(f"File is read-only: {path}")
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        if mode is not None:
            temporary.chmod(mode & 0o777)
        if expected_sha256 is not None:
            # Recheck immediately before publishing, including changes outside
            # the matched substring while the replacement was being prepared.
            from shared.lib.filesystem import open_regular_input
            if not path.is_file():
                raise ValueError("Workspace version conflict: file removed; check the current plan.")
            with os.fdopen(open_regular_input(path), "rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected_sha256:
                    raise ValueError("Workspace version conflict: read_file again and merge the changes.")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    if root_delivery:
        from core.project_workspace import record_root_delivery
        record_root_delivery(state, path, data)
    return len(data)


async def _write_file(state: State, path: str, content: str,
                      create_dirs: bool = True, **_: Any) -> dict:
    abs_path = _resolve_path(state, path, write=True)
    if abs_path.exists():
        if not abs_path.is_file():
            return {"status": "error", "error": f"{abs_path} 已存在但不是文件"}
    if create_dirs:
        abs_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        bytes_written = _write_observed_file(state, abs_path, content.encode("utf-8"))
    except Exception as e:
        return {"status": "error", "error": f"写文件失败：{type(e).__name__}: {e}"}

    # 写完后视为已读（再 edit 不必再 read）
    state.files_read.add(str(abs_path))

    return {
        "status": "success",
        "path": str(abs_path),
        "bytes_written": bytes_written,
    }


register_tool(
    ToolDefinition(
        name="write_file",
        description=(
            "把完整内容写入文件（创建新的或整体覆盖现有的）。分段写入请分别保存为多个文件，不支持追加。"
            "路径相对所属工作目录解释；可传权限内的绝对路径。create_dirs=True（默认）会自动建父目录。"
            "想做局部修改而非整体覆盖，用 edit_file 更高效。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目标文件路径。"},
                "content": {"type": "string", "description": "完整文件内容。"},
                "create_dirs": {"type": "boolean", "default": True,
                                "description": "自动建父目录。"},
            },
            "required": ["path", "content"],
        },
        risk_level="medium",       # 能覆盖文件
    ),
    _write_file,
)


# ── edit_file ────────────────────────────────────────────────────────────────

async def _edit_file(state: State, path: str, old_string: str, new_string: str,
                     replace_all: bool = False, **_: Any) -> dict:
    abs_path = _resolve_path(state, path, write=True)
    if not abs_path.exists():
        return {"status": "error", "error": f"找不到文件：{abs_path}"}
    if not abs_path.is_file():
        return {"status": "error", "error": f"{abs_path} 不是文件"}
    # The replacement must identify its actual target; a prior read is observation,
    # not write authority. The same workspace boundary applies to both write APIs.
    # old_string 非空 = schema minLength:1，派发口核。
    if old_string == new_string:
        # 没什么可保护的：如实回 0 次替换即可（判决拆除 builtin:1646 删）。
        return {"status": "success", "path": str(abs_path), "replacements_made": 0,
                "note": "old_string 与 new_string 相同，文件未改动"}

    try:
        # A text edit must never convert undecodable research data to U+FFFD
        # or reformat untouched lines with the host platform's line separator.
        import hashlib
        before = abs_path.read_bytes()
        raw = before.decode("utf-8")
        base_sha256 = hashlib.sha256(before).hexdigest()
        del before
    except Exception as e:
        return {"status": "error", "error": f"读文件失败：{e}"}

    if "\r\n" in raw and "\n" not in raw.replace("\r\n", ""):
        old_string = old_string.replace("\r\n", "\n").replace("\n", "\r\n")
        new_string = new_string.replace("\r\n", "\n").replace("\n", "\r\n")
    count = raw.count(old_string)
    if count == 0:
        return {
            "status": "error",
            "error": "old_string 在文件中没找到。检查空白 / 缩进 / 大小写是否精确一致。",
        }
    if count > 1 and not replace_all:
        return {
            "status": "error",
            "error": (
                f"old_string 在文件中出现 {count} 次，无法精确替换。"
                f"要么让 old_string 更长以包含上下文锁定唯一一处，"
                f"要么传 replace_all=True 替换所有。"
            ),
            "occurrences": count,
        }

    new_raw = raw.replace(old_string, new_string) if replace_all else raw.replace(old_string, new_string, 1)
    try:
        _write_observed_file(state, abs_path, new_raw.encode("utf-8"), base_sha256=base_sha256)
    except Exception as e:
        return {"status": "error", "error": f"写文件失败：{e}"}

    return {
        "status": "success",
        "path": str(abs_path),
        "replacements_made": count if replace_all else 1,
    }


register_tool(
    ToolDefinition(
        name="edit_file",
        description=(
            "在文件中做精确字符串替换。old_string 必须在文件里**精确匹配**（含空白、缩进、换行）。"
            "默认要求 old_string 唯一（出现 1 次）；若不唯一，把 old_string 加长到包含上下文锁定唯一一处。"
            "想替换所有出现：传 replace_all=True。"
            "比 write_file 更高效（不用回传整文件）。"
            "适合：改配置 dict 文件的一行、改 YAML / TOML 字段、改源码一处。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "要修改的文件路径。"},
                "old_string": {"type": "string", "minLength": 1,
                                "description": "要被替换的精确字符串（含空白）。"},
                "new_string": {"type": "string",
                                "description": "替换成什么。可以为空字符串（=删除）。"},
                "replace_all": {"type": "boolean", "default": False,
                                "description": "True 替换所有出现；False 要求唯一。"},
            },
            "required": ["path", "old_string", "new_string"],
        },
        risk_level="medium",
    ),
    _edit_file,
)


# ── write_node_readme ────────────────────────────────────────────────────────
# 六个产出节点的 harness 都写着「交接自述（可选但有回报）：你的目录里可以维护
# 一个 README.md，定向层会把它自动带给所有后续节点」。读端是真的
# （core/loop_hooks_builtin.py 读 <node_dir>/README.md 的首行塞进交接面）。
#
# 但 2026-09-01 本机 E2E 实拍：hypothesis 节点想写这个 README，发现自己**没有
# 任何能写文件的工具**，于是把最后几轮烧在「write_file 不在白名单内……让我确认
# 一下：README 是可选的，不写不拦我」的自我说服上，而那段独白最后成了呈给人的
# 「本节点产出了什么」。查下来六个挂着这条引导的节点里，hypothesis / literature /
# data / postprocess 四个都写不了 —— 引导许诺了一个工具面给不出的能力。
#
# 修法不是给它们开 write_file（写边界是故意收紧的），是给一个**只能写这一个
# 文件**的窄工具：承诺兑现，写面不扩。
async def _write_node_readme(state: State, content: str = "", **_: Any) -> dict:
    """写本节点目录下的 README.md（交接自述）。整块覆盖，不能写别的路径。"""
    text = str(content or "").strip()   # 非空 = schema required + minLength:1，派发口核

    target = getattr(state, "workspace_records_dir", None)
    if target is None:
        return {"status": "error",
                "error": "本 run 没有绑定项目工作区（非 v2 / CLI 模式），"
                         "节点目录不存在，交接自述无处可写也无人会读。"}

    readme = Path(target) / "README.md"
    if getattr(state, "project_worktree", None) is not None:
        from core.project_workspace import ProjectWorkspaceError
        if _resolve_path(state, str(readme), write=True) != readme:
            raise ProjectWorkspaceError("The node README was redirected")
    readme.parent.mkdir(parents=True, exist_ok=True)
    _write_file_content(state, readme, (text + "\n").encode("utf-8"))
    first = next((ln.strip() for ln in text.splitlines()
                  if ln.strip() and not ln.startswith("#")), "")
    return {
        "status": "success",
        "path": str(readme),
        "bytes": len(text),
        "handoff_line": first[:150],
        "note": "首行（非标题）会被带给所有后续节点开局看。",
    }


register_tool(
    ToolDefinition(
        name="write_node_readme",
        description=(
            "写你自己节点目录下的 `README.md` —— **交接自述**。\n"
            "第一段一句话说清「本轮做了什么、什么悬而未决」：定向层会把这一行"
            "自动带给**所有后续节点**开局看。写了就有人看，不写也不拦你。\n"
            "⚠️ **整块覆盖**：你传的 content 就是 README 的新全文。\n"
            "机械事实（交付了哪些产物）框架自己扫，不用你写 —— 这里写叙事："
            "为什么这么做、哪条路堵死了、下游要当心什么。\n"
            "只能写这一个文件，写不了别的路径。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "README 的**新全文**（Markdown）。第一段（非 # 标题行）"
                        "就是带给下游的那句话：本轮做了什么、什么悬而未决。"
                    ),
                },
            },
            "required": ["content"],
        },
        risk_level="low",
    ),
    _write_node_readme,
)


# ── write_scratchpad ─────────────────────────────────────────────────────────

async def _write_scratchpad(state: State, content: str | None = None, **kwargs: Any) -> dict:
    """整块改写白板。语义与容量见 core/whiteboard.py。

    没有 `content` 的调用只可能来自**框架合成**的那两处
    （`nodes/experiment/hooks.py` 的 external_job_closure_gate / empty_stop_guard：
    用一次无害的 scratchpad 写入换一轮继续，参数名是旧的 `note`）。它们要的是
    "这一轮不空 + 提醒送到模型眼前"，而提醒本身就在 assistant 的 tool_call 参数里、
    模型读得到 —— **所以它不该动模型的板子**。板子是模型的。

    签名只声明 `content`（与 schema 一致）：多声明一个 LLM 看不见的参数，注册表
    会（正确地）警告"executor 接受它但 schema 没声明"。
    """
    from core import whiteboard

    if content is None:
        legacy = str(kwargs.get("note") or "").strip()
        return {
            "status": "success",
            "reminder_delivered": legacy[:2000],
            "board_unchanged": True,
            "hint": "框架提醒已送达；白板未改动。要改写白板请传 content。",
        }

    turn = int((getattr(state, "hook_state", None) or {}).get("_current_turn") or 0)
    return whiteboard.write(state, content, turn=turn)


register_tool(
    ToolDefinition(
        name="write_scratchpad",
        description=(
            "改写你的**白板** —— run 内唯一跨轮存活、由你自己掌握的工作状态。"
            "messages 历史会被压缩，白板全文保留；较长白板每轮自动提供有界预览。\n"
            "⚠️ **整块覆盖**：你传的 content 就是白板的新全文，旧内容被替换。"
            "这不是追加日志，没有'第 N 条笔记'——是一块可改写的板子。\n"
            "写入保存完整内容；自动预览受上下文预算约束，全文可从原工具结果取回，无需为容量重发。\n"
            "该写：我在哪 / 下一步做什么 / 哪些路已经堵死（附原因，防止下轮重试）。\n"
            "不该写（各有归宿）：可复用的经验→memory_note；"
            "结论与发现→save_artifact / research_state；用户立的规矩→memory_write(section='law')。\n"
            "⚠️ 要让这工具有效果，必须在 harness yaml 启用 scratchpad hook："
            "  loop_hooks: [scratchpad]"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": (
                        "白板的**新全文**（会替换现有内容）。写给下一轮的自己："
                        "他只能看到压缩摘要 + 这块板子。"
                    ),
                },
            },
            "required": ["content"],
        },
        risk_level="low",
    ),
    _write_scratchpad,
)


# v2.0：update_memory + add_memory + search_memory + promote_memory + archive_memory
# + supersede_memory 全部已删除。
#
# 记忆重建（2026-08-21）后的工具面 —— 共四个，各对一层：
#   `memory_write`     宪法（用户逐字 + 引文核对）/ 叙事（调度器覆写）
#   `memory_note`      手册 **直接入册**（没有候选队列，没有人审核）
#   `memory_maintain`  维护（扫遗忘提议 / 合并 / 退休）—— 不是准入
#   `memory_recall`    主动深查（开工时框架已按适用面送过一批）
# 用户立的规矩走 `memory_write(section='law')`；跨项目稳定偏好走
# `propose_profile_update`。
#
# state.save_memory / state.search_memory 暂保留作为内部 API（recall.py /
# executor.py 仍读）。update_memory_lifecycle 与 #375 迁移脚本已删（第三波）。
