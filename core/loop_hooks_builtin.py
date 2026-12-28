"""框架内置 hook：memory_delta（默认启用）+ scratchpad（opt-in 范例）。

- memory_delta：每轮 LLM 调用前，把"自上轮以来新写入的 memory"作为 system message
                inject 进消息流。让 LLM 实时看到自己 / 其它机制写入的新 memory。
                **agent_loop 永远调用它（不靠 yaml 启用）**。

- scratchpad：每轮 inject state.scratchpad 全部笔记。pair with `write_scratchpad`
              工具（在 tools/builtin.py）。**opt-in**：要在 harness yaml 写
              `loop_hooks: [scratchpad]` 才生效，否则不动。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from core.naming import canonical_node_type

from . import closure as _closure
from .llm import LLMMessage, framework_notice, framework_notice_body, is_framework_notice
from .loop_hooks import HookContext, LoopHook, register_loop_hook

#: 本模块的四处 `except` 都用它记账。它此前**根本不存在** —— 于是那几个
#: 处理器自己会抛 NameError，把"注入失败但不打断这一轮"变成"这一轮当场炸"。
#: 一个从来没跑过的错误处理器，和没有错误处理器是一回事。
log = logging.getLogger(__name__)


def _answer_after_lookup(ctx):
    from .coordinator_answer import after_lookup
    return after_lookup(ctx)


register_loop_hook(LoopHook(
    name="answer_after_lookup",
    description="查阅材料后把当前问题放回最近证据旁边，问答详略仍由用户决定。",
    on_turn_start=_answer_after_lookup, context_slot="answer_after_lookup",
))


# ── memory_delta ─────────────────────────────────────────────────────────────

_MEMORY_DELTA_KEY = "memory_delta_last_check"


def _memory_delta_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """Deliver bounded new/revised MEMORY.md records using durable per-entry watermarks."""
    last_check = ctx.state.hook_state.get(_MEMORY_DELTA_KEY)
    now_iso = datetime.now(timezone.utc).isoformat()

    # Compare real manual records. Legacy manual entries have no created_at.
    import hashlib
    import json
    from core import memory as M
    from core.memory_delivery import ONBOARDING_BYTE_CAP, constitution_block

    current_constitution = constitution_block(ctx.state) or ""
    prior_constitution = ctx.state.hook_state.get("_memory_constitution_text")
    if prior_constitution is not None and prior_constitution != current_constitution:
        if ctx.messages and ctx.messages[0].role == "system":
            opening = ctx.messages[0].content or ""
            if prior_constitution and prior_constitution in opening:
                ctx.messages[0].content = opening.replace(prior_constitution, current_constitution, 1)
            elif current_constitution:
                ctx.messages[0].content = opening + "\n\n" + current_constitution
            ctx.state.append_transcript("memory_constitution_refreshed", turn=ctx.turn)
    ctx.state.hook_state["_memory_constitution_text"] = current_constitution

    tools = {str(getattr(t, "name", t)) for t in ctx.harness.tools}
    entries = [e for e in M.manual_entries(ctx.state)
               if ctx.harness.node_type in e.nodes or tools.intersection(e.tools)]
    versions = {e.entry_id: hashlib.sha256(json.dumps(e.as_dict(), sort_keys=True).encode()).hexdigest()
                for e in entries}
    key = "_memory_manual_versions"
    previous = ctx.state.hook_state.get(key)
    if previous is None and last_check is None:
        ctx.state.hook_state[key] = {}
    else:
        previous = previous if isinstance(previous, dict) else {}
        changed = [e for e in entries if previous.get(e.entry_id) != versions[e.entry_id]]
        header = "📌 项目手册新增或修订（完整记录仍在 MEMORY.md）：\n"
        sent, lines, size = [], [], len(header.encode())
        for entry in changed:
            text = entry.text
            if len(text.encode()) > ONBOARDING_BYTE_CAP // 2:
                text = text.encode()[:ONBOARDING_BYTE_CAP // 2].decode(errors="ignore")
                text += f"…（摘录；完整条件用 memory_recall(query='{entry.entry_id}')）"
            line = f"- [{entry.entry_id} rev={entry.revision}] {text}"
            if size + len(line.encode()) + 1 > ONBOARDING_BYTE_CAP:
                break
            lines.append(line)
            size += len(line.encode()) + 1
            sent.append(entry.entry_id)
        current = {k: v for k, v in previous.items() if k in versions}
        current.update({k: versions[k] for k in sent})
        ctx.state.hook_state[key] = current
        if lines:
            ctx.state.hook_state[_MEMORY_DELTA_KEY] = now_iso
            ctx.state.append_transcript("memory_delta_injected", turn=ctx.turn,
                                        entry_ids=sent, pending=len(changed) - len(sent))
            return [framework_notice(header + "\n".join(lines))]

    ctx.state.hook_state[_MEMORY_DELTA_KEY] = now_iso
    return None


def _memory_delta_on_turn_end(ctx: HookContext) -> list[LLMMessage] | None:
    """工具调度后再检查一次 —— 这是为了让 turn N 写入的 memory 在 turn N+1 之前被注入。

    on_turn_start 在 turn N+1 开始时跑，所以会看到 turn N 写的 memory。这里其实
    不需要再做一次 —— 但保留这个钩子作为对称性参考（未来如果要在工具结果后立刻
    inject 而不等下一 turn）。
    """
    return None


register_loop_hook(LoopHook(
    name="memory_delta",
    description=(
        "每轮 LLM 调用前 inject 自上轮以来新写入的 memory（作为 system message）。"
        "默认启用，让 LLM 实时看到自己写的 memory，不靠主动查 topic 文件。"
    ),
    on_turn_start=_memory_delta_on_turn_start,
    on_turn_end=_memory_delta_on_turn_end,
))


# ── scratchpad ───────────────────────────────────────────────────────────────

_SCRATCHPAD_FIRST_PRINCIPLES = """📝 你的白板 —— run 内跨轮工作状态（开场引导，只讲一次）

这次任务可能跑几十上百轮。messages 历史会被压缩成摘要，但**白板不会** ——
全文保留，较长时每轮提供有界预览；完整内容可从原write_scratchpad工具结果取回。

**它是一块板子，不是一本日志。** `write_scratchpad(content=...)` 会用你传的
全文**整块替换**白板。没有"第 N 条笔记"，只有"板子现在长什么样"。

**第一性原理**：写"如果下一轮的我没看到现在的 messages、只看到压缩摘要 +
这块板子，他/她需要知道什么才能继续推进？"

**板上该有**：
  - 我在哪：当前 working hypothesis / 手头这一步做到哪了
  - 下一步：具体要做什么，用哪个工具
  - 哪些路堵死了：试过什么、为什么不 work、**别再重试**
  - 关键决策的暗线："为啥选 A 不选 B"

**板上不该有**（各有归宿，写这儿等于浪费板面）：
  - 可复用的经验 → memory_note（直接入册，跨 run 活）
  - 结论 / 发现 / 数据 → save_artifact、research_state
  - 用户立的规矩 → memory_write(section='law')
  - 已经做完的事的流水账 —— 做完了就从板上擦掉

写入不因1000-token显示预算被拒绝；较长内容自动预览，不要求为保存重新压缩或填表。
按工作需要整块改写，避免重复追加流水账。

（白板只对你可见，不进 memory，不影响下游节点。）
"""


_SCRATCHPAD_INTRO_KEY = "_scratchpad_intro_shown"


def _scratchpad_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """首次（本 state 生命周期内）注入 first-principles 引导（教 LLM 该用
    scratchpad 做啥）；有笔记时注入已存笔记；空 scratchpad 每 ~10 turn 提醒一次。

    2026-07-09 fix（P0-4）：引导原来用 `ctx.turn == 1` 触发。producing 节点每次
    run 是 fresh state（turn 从 1 起，引导正好一次），没问题。但 _orchestrator 是
    **长 session、单一 state**，chat.py 每条用户消息都新起一次 run_loop → ctx.turn
    每条消息都从 1 重置，而 state.scratchpad 一直空（对话场景很少写 scratchpad），
    于是这 400 字引导**每条消息都重注入一次**（实测：叠加端点复读，引导全文被
    逐字抄进回复三次）。改用 state 级持久 flag（hook_state 会随 conversation
    持久化）→ 每个 state 生命周期只注入一次，对两类节点都正确。

    pair with write_scratchpad 工具。渲染与容量在 core/whiteboard.py，这里不重复
    实现 —— 注入的样子和写入的判据必须同一个真相源，否则两边会各自演化。"""
    from core import whiteboard

    board = ctx.state.scratchpad
    if not board and ctx.state.node_type == "_orchestrator":
        return None

    # 首次且空 → 注入完整引导（每 state 只一次，不按 turn）
    if not board and not ctx.state.hook_state.get(_SCRATCHPAD_INTRO_KEY):
        ctx.state.hook_state[_SCRATCHPAD_INTRO_KEY] = True
        return [LLMMessage(role="system", content=_SCRATCHPAD_FIRST_PRINCIPLES)]

    rendered = whiteboard.render(ctx.state, turn=ctx.turn)
    if rendered:
        return [LLMMessage(role="system", content=rendered)]

    # 仍空 → 每 10 轮提醒一次（轻量）
    if ctx.turn > 1 and ctx.turn % 10 == 0:
        return [LLMMessage(role="system", content=(
            "📝 提醒：白板还是空的。每轮都从零推理可能在浪费 token —— "
            "考虑用 write_scratchpad 写下「我在哪 / 下一步」。"
        ))]

    return None


register_loop_hook(LoopHook(
    name="scratchpad",
    context_slot="scratchpad",
    description=(
        "每轮 inject 白板（run 内跨轮工作状态，来自 write_scratchpad 工具）。"
        "保存全文，自动预览体积有界；附一行'上次改写在第几轮'的事实。"
        "首次注入覆盖语义的引导；空白板每 10 轮提醒。"
        "opt-in：要在 harness.loop_hooks 里启用，并把 write_scratchpad 加进工具白名单。"
        "用途：让 LLM 跨压缩保持'我在哪 / 下一步 / 哪些路堵死'。"
    ),
    on_turn_start=_scratchpad_on_turn_start,
))


# ── callee_contracts ─────────────────────────────────────────────────────────

_CALLEE_CONTRACTS_KEY = "_callee_contracts_shown"


def _callee_contracts_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """Show actual callees once, without turning optional fields into forms."""
    if ctx.state.hook_state.get(_CALLEE_CONTRACTS_KEY):
        return None
    from core import callee_policy
    from core.loader import load_harness

    wildcard = "*" in callee_policy.effective(ctx.state)
    callees = [name for name in callee_policy.available(ctx.state)
               if not (wildcard and name.startswith("_"))]
    if not callees:
        return None
    ctx.state.hook_state[_CALLEE_CONTRACTS_KEY] = True
    lines = ["可委派的节点（运行时读取实际可调用集合）："]
    found = False
    for node_type in callees:
        try:
            child = load_harness(node_type)
        except Exception:
            continue
        found = True
        kind = "service" if child.is_service else "producing"
        lines.append("")
        lines.append(f"### `{node_type}`（{kind}）")
    if not found:
        return None
    lines.append("")
    lines.append(
        "用 task 简述本次委派。原始用户请求与项目材料已可读取，无需复述全文。"
        "已有 JSON/YAML 参数用 node_inputs_file 引用；node_inputs 仅补充必要字段。"
        "续跑只传原 run ID 和新增要求，运行时保留原参数。已有结构化 node_inputs 继续兼容。"
    )
    return [LLMMessage(role="system", content="\n".join(lines))]


register_loop_hook(LoopHook(
    name="callee_contracts",
    description=(
        "每个 state 注入一次实际可调用节点清单和普通 task/file 委派能力，不铺开业务表单。"
    ),
    on_turn_start=_callee_contracts_on_turn_start,
))


# ── kb_delta ─────────────────────────────────────────────────────────────────

_KB_DELTA_KEY = "kb_delta_last_check"
# v3：只有 concepts + claims 进 delta inject（experiments / chunks 量大噪音多）
_KB_ENTITIES = ("concepts", "claims")


def _kb_delta_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """每轮检查 KB 是否有新写入（concept/claim/synthesis），
    新增就 inject system message。跟 memory_delta 对称。"""
    last_check = ctx.state.hook_state.get(_KB_DELTA_KEY)
    now_iso = datetime.now(timezone.utc).isoformat()

    # v3.1（审计 规模项）：kb_delta 曾每 turn 全量读+解析所有 KB jsonl —— KB
    # 到几千条后成为每轮固定开销。绝大多数 turn 没有 KB 写入：先用
    # (mtime_ns, size) 指纹判断文件组是否变过，没变直接跳过全量扫描。
    fp_key = _KB_DELTA_KEY + "_file_fps"
    old_fp: dict = ctx.state.hook_state.get(fp_key) or {}
    from pathlib import Path
    from core.knowledge_retrieval import is_current, judgment_label, read_scope
    new_fp: dict = {}
    paths = set()
    for entity in (*_KB_ENTITIES, "chunks", "experiments"):
        for scope in ("org", "project"):
            try:
                p = ctx.state._kb_path(entity, scope)
            except Exception:
                continue
            if p is not None:
                paths.add(p)
                if scope == "project":
                    paths.add(p.parent / "kb_edges.jsonl")
    # A research judgment can land before KB projection, including while a
    # concurrent reader is still running. Watch the ledger as well as KB files.
    root = getattr(ctx.state, "project_worktree", None)
    if root:
        from core.ledger import workspace_store
        paths.add(workspace_store(root).ledger_path)
        for rel in ctx.state.hook_state.get("_kb_watched_files", []):
            if isinstance(rel, str) and not Path(rel).is_absolute() and ".." not in Path(rel).parts:
                paths.add(Path(root) / rel)
    if getattr(ctx.state, "root", None):
        paths.add(Path(ctx.state.root) / "records.jsonl")
    for p in paths:
        try:
            st_ = p.stat()
            new_fp[str(p)] = [st_.st_mtime_ns, st_.st_ctime_ns, st_.st_size, st_.st_ino]
        except OSError:
            new_fp[str(p)] = None
    ctx.state.hook_state[fp_key] = new_fp
    if old_fp and new_fp == old_fp:
        ctx.state.hook_state[_KB_DELTA_KEY] = now_iso
        return None

    # 区分两类变化：新建（created_at > last_check）vs. 状态变更（updated_at > last_check 但 created_at < last_check）
    all_new: list[tuple[str, list[dict]]] = []
    all_updated: list[tuple[str, list[dict]]] = []
    withheld: list[dict] = []
    previous = ctx.state.hook_state.get("_kb_restrictions", {})
    restricted = {}
    watched = set()
    last_check = last_check or now_iso
    kb_read = read_scope(ctx.state)
    for entity in _KB_ENTITIES:
        records = kb_read.views(entity)
        new: list[dict] = []
        updated: list[dict] = []
        for r in records:
            created = r.get("created_at", "")
            updated_at = r.get("updated_at", "") or created
            for pin in (r.get("research_judgment") or {}).get("file_pins") or []:
                if isinstance(pin, dict) and isinstance(pin.get("project_path"), str):
                    watched.add(pin["project_path"])
            if root:
                for pin in (r.get("research_judgment") or {}).get("artifact_pins") or []:
                    head = workspace_store(root).head(pin.get("artifact_id"), include_saves=False)
                    if head:
                        watched.add(head.path)
            if not is_current(r):
                key = r.get("id")
                if r.get("restriction"):
                    restricted[key] = [r["restriction"], (r.get("research_judgment") or {}).get("version")]
                if (created > last_check or updated_at > last_check
                        or restricted.get(key) != previous.get(key)):
                    withheld.append(r)
                continue
            if created > last_check:
                new.append(r)
            elif updated_at > last_check:
                updated.append(r)
        if new:
            all_new.append((entity, new))
        if updated:
            all_updated.append((entity, updated))

    initial = _KB_DELTA_KEY not in ctx.state.hook_state
    ctx.state.hook_state[_KB_DELTA_KEY] = now_iso
    ctx.state.hook_state["_kb_restrictions"] = restricted
    ctx.state.hook_state["_kb_watched_files"] = sorted(watched)
    if initial:
        return None

    if not all_new and not all_updated and not withheld:
        return None

    # 条目正文可能来自外部（文献转述、晋升上来的 org 卡）—— 进 prompt 只许走数据框（#730）。
    from shared.lib.external_content import record_view, render_frame

    lines: list[str] = []
    if withheld:
        lines.append("⏸ 以下 KB 条目未生效、待复审或已退出使用，不作为当前知识。"
                     "如果此前送达过，请以本次状态为准；完整历史仍可按 ID 核查：")
        lines.append(render_frame("\n".join(
            f"- {r.get('id', '?')}: status={r.get('status', '?')}, adoption={r.get('adoption', 'not_declared')} "
            f"{judgment_label(r)}"
            for r in withheld[:8]), via="kb",
            witnesses=[(r.get("id"), record_view(r)) for r in withheld[:8]]))
        if len(withheld) > 8:
            lines.append(f"另有 {len(withheld) - 8} 条失效。依赖此前 KB 材料前，请先按 ID 重新核验。")

    # Bound the ordinary feed independently of corrections. Never send a
    # partial row without its conditions or judgment.
    available = 8
    for group in (all_updated, all_new):
        for _, entries in group:
            del entries[available:]
            available -= len(entries)
        group[:] = [(e, entries) for e, entries in group if entries]
    if all_new:
        total = sum(len(n) for _, n in all_new)
        lines.append(f"📚 KB 新增（turn {ctx.turn}）：自上轮以来新写入 {total} 条 KB 条目：")
        lines.append(render_frame(
            "\n".join(_format_kb_brief(entity, r)
                      for entity, new_entries in all_new for r in new_entries),
            via="kb",
            witnesses=[(r.get("id"), record_view(r))
                       for _, new_entries in all_new for r in new_entries]))

    if all_updated:
        total = sum(len(u) for _, u in all_updated)
        lines.append(f"📝 KB 变更（turn {ctx.turn}）：{total} 条 KB 条目状态有更新（含合并 / 状态机变更）：")
        body: list[str] = []
        for entity, updated_entries in all_updated:
            for r in updated_entries:
                extra = ""
                if entity == "claims":
                    extra = (
                        f" → status={r.get('status', '?')}"
                        f" (review_history={len(r.get('review_history') or [])})"
                    )
                body.append(_format_kb_brief(entity, r) + extra)
        lines.append(render_frame(
            "\n".join(body), via="kb",
            witnesses=[(r.get("id"), record_view(r))
                       for _, updated_entries in all_updated for r in updated_entries]))

    if all_new or all_updated:
        lines.append("")
        lines.append(
            "（仅对仍生效的新/更新条目按适用条件做 cross-link；待复审条目先核对来源。"
            "create_claim(..., concept_ids=[...]) /"
            " update_claim_status(claim_id=..., new_status=...) / "
            "create_claim(claim_type='synthesis', sources=[<claim_ids>], ...)）"
        )

    return [LLMMessage(role="system", content="\n".join(lines))]


def _format_kb_brief(entity: str, r: dict) -> str:
    rid = r.get("id", "?")
    if entity == "concepts":
        return (f"- [concept {rid}] {r.get('canonical_name', '?')} "
                f"({r.get('concept_type', '?')}): {(r.get('description') or '')[:100]}")
    if entity == "claims":
        srcs = r.get("sources") or []
        ct = r.get("claim_type") or "?"
        from core.knowledge_retrieval import judgment_label
        scope = json.dumps(r.get("scope_dimensions") or {}, ensure_ascii=False, sort_keys=True)
        if len(scope) > 200:
            scope = "条件过长，使用前必须按 ID 核验"
        elif scope == "{}":
            scope = "未知，不得假定普适"
        return (f"- [claim {rid}] [{ct}/{r.get('status', 'provisional')}] "
                f"{(r.get('claim_text') or '')[:120]} "
                f"(sources={len(srcs)}, conf={r.get('confidence', 0.5)}) "
                f"scope={scope} {judgment_label(r)}")
    return f"- [{entity} {rid}]"


register_loop_hook(LoopHook(
    name="kb_delta",
    description=(
        "每轮 LLM 调用前 inject 自上轮以来新写入的 KB 条目（concept/claim/"
        "synthesis），作为 system message。默认启用，跟 memory_delta "
        "对称。让 LLM 实时看到自己写的 KB 内容，便于后续 cross-link。"
    ),
    on_turn_start=_kb_delta_on_turn_start,
))


# ── reflection（opt-in） ─────────────────────────────────────────────────────

_REFLECTION_PROMPT_DEFAULT = (
    "你已经跑了 {turn} 轮。在继续之前，请简短自检：\n"
    "  1. 我刚刚这 {window} turn 实际推进了什么？哪些 artifact 真的写出来了？\n"
    "  2. 有没有走过死胡同？把它用 `memory_note(category='pitfall')` 记一条。\n"
    "  3. 我当前的假设 / 工作方向还成立吗？不成立的话考虑换一个；关键方向决策"
    "可以写进 artifact 的 reasoning 段或 `memory_note(category='pitfall')`。\n"
    "  4. 离 required_outputs 还差什么？最有效的下一步是什么？\n"
    "回答这 4 个问题（一两句话即可），然后继续。"
)


def _reflection_on_turn_end(ctx: HookContext) -> list[LLMMessage] | None:
    """每 N 轮在 turn 末注入一段自检 system message。

    配置（harness yaml）：
      hook_config:
        reflection:
          every_n_turns: 4         # 默认 4
          prompt: |                  # 可选自定义 prompt（含 {turn} / {window} 占位）
            ...你自己的反思指令...
    """
    cfg = (ctx.harness.hook_config or {}).get("reflection", {})
    n = int(cfg.get("every_n_turns", 4))
    if n <= 0 or ctx.turn == 0 or ctx.turn % n != 0:
        return None
    # 不在最后一轮触发（max_turns 那轮反思也来不及）
    if ctx.turn >= ctx.harness.max_turns:
        return None

    template = cfg.get("prompt") or _REFLECTION_PROMPT_DEFAULT
    try:
        content = template.format(turn=ctx.turn, window=n)
    except (KeyError, IndexError):
        # 自定义 prompt 没有 {turn}/{window} 占位也 ok
        content = template

    return [LLMMessage(role="system", content=f"🔁 反思检查\n{content}")]


# ── producing_integration_reminder（opt-in，主要给 _orchestrator 用） ────────
#
# curator 已不在 post-producing flow 里（wangd 2026-08-19）——它是按需调取的
# 后台节点。原先这里有一个 legacy hook 每轮强提醒"pending_curator_integrations
# 非空，先去整合"；那份镜像连同这条提醒一起删除。
def _dispatch_receipt_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """Put a child's recovery/reuse receipt beside the next scheduling choice.

    This reports a runtime result; it never approves a scientific claim or
    closes the parent's overall goal. Fresh human input supersedes old notices.
    """
    if ctx.state.node_type not in {"_orchestrator", "orchestrator"}:
        return None
    import hashlib
    import json

    seen = ctx.state.hook_state.setdefault("_dispatch_receipt_notices", [])
    notices = []
    for message in reversed(ctx.messages):
        if message.role == "assistant" or (
            message.role == "user" and not is_framework_notice(message)
        ):
            break
        if message.role != "tool" or message.name not in {"run_node", "run_nodes_parallel"}:
            continue
        try:
            content = str(message.content or "")
            result, _ = json.JSONDecoder().raw_decode(content[content.index("{"):])
        except (ValueError, TypeError):
            continue
        if not isinstance(result, dict):
            continue
        children = result.get("results") if isinstance(result.get("results"), list) else [result]
        for child in children:
            if not isinstance(child, dict):
                continue
            child = child.get("result") if isinstance(child.get("result"), dict) else child
            outcome = child.get("node_task_outcome")
            if not isinstance(outcome, dict) or outcome.get("redispatch_required") is not False:
                continue
            action = outcome.get("dispatch_action")
            receipt = {key: outcome[key] for key in (
                "outcome", "dispatch_action", "redispatch_required", "artifact_id",
                "dispatch_feedback", "detail",
                "request_authority", "review_scope", "retry_target", "resume_contract",
            ) if key in outcome}
            encoded = json.dumps(receipt, ensure_ascii=False, sort_keys=True, default=str)
            identity = hashlib.sha256((str(message.tool_call_id) + encoded).encode()).hexdigest()
            if identity in seen:
                continue
            seen.append(identity)
            if action == "reuse_delivery" and outcome.get("outcome") == "success":
                guidance = (
                    "该子任务已按回执绑定的原始要求交付。没有新的真实用户修正时，"
                    "你先前 assistant 消息中的偏好仍是你自己的建议，不能改称用户新增要求。"
                    "不要为这些偏好再次派同一任务。若有具体新矛盾，先用结构化 review_feedback "
                    "复核现有实物。若用户本轮目标仅是这次服务，交付结束；整体目标中其它已授权工作可继续。"
                )
            elif action == "reuse_delivery":
                guidance = (
                    "回执只确认已有内容可复用，原任务未确认成功。保留实际的部分完成或受阻状态，"
                    "说明仍缺什么；不要将已有报告或可复用文件提升为整个任务成功。"
                )
            elif action in {"resume_saved_stage", "resolve_review_blocker"}:
                guidance = (
                    "按回执恢复已有工作或解决审核阻塞，保留原始要求和成功产物。"
                    "换 spec、目录或 child ID 不会解除该恢复条件，也不产生新预算。"
                    "审核服务不可用不证明产物有缺陷。"
                )
            else:
                guidance = (
                    "子节点明确声明本次无需重复重派（redispatch_required=false）。"
                    "先核对回执中的 dispatch_feedback / detail 与原始用户要求，不要无新依据重复派同一任务。"
                )
            excerpt = encoded[:6000]
            if len(encoded) > 6000:
                excerpt += "\n[回执摘要已截断，完整恢复契约见原 run_node 返回]"
            notices.append(framework_notice(
                "节点调度回执（框架事实，不是用户新指令）：\n" + excerpt
                + "\n" + guidance + "\n这份子任务回执不自动决定整个研究目标是否完成。"
            ))
    del seen[:-32]
    return notices or None


register_loop_hook(LoopHook(
    name="dispatch_receipt",
    description="Expose verified child reuse/recovery facts at the next scheduling choice.",
    on_turn_start=_dispatch_receipt_on_turn_start,
))


# Old harness/checkpoint names remain loadable without installing a control
# callback. Actual pending user pauses are restored by the pause driver.
register_loop_hook(LoopHook(name="post_node_review_flow_reminder",
    description="Legacy hook name; no automatic review/decision permit is created."))


# ── dreaming_due_reminder（opt-in，主要给 _orchestrator 用） ─────────────────
#
# v2.1 fix #5：检查上次 curator dreaming 距今多久。超过 7 天（可配）→ 每轮
# inject 提醒。

_DREAMING_DUE_LAST_CHECK = "dreaming_due_last_check"


def _check_dreaming_due(state, max_age_days: int = 7) -> tuple[bool, str | None]:
    """上次 dreaming 多久前 —— 问 run 账本，不问审计文件。

    这个 hook 曾经读 `core.curator_audit` 的 `curator_runs.jsonl`，而
    `CuratorAudit(` 全仓**零构造点** —— 那个文件从来没有写入方，于是本 hook
    永远返回"从未跑过"，每个派发过子节点的 session 都被永久唠叨一遍。
    `dreaming_scheduler` 自己那一路在 v3.2 已经诊断并绕开了这条死链，
    但这个 hook 没跟上 —— **同一个病例修了一处，兄弟处等了半年**。
    """
    from core.dreaming_scheduler import last_dreaming_at

    last_at = last_dreaming_at(getattr(state, "project_id", None) or "", state=state)
    if not last_at:
        return True, None
    try:
        last_dt = datetime.fromisoformat(str(last_at).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - last_dt).days >= max_age_days, last_at
    except (ValueError, TypeError):
        return True, last_at


def _dreaming_due_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    # ── 相关性门控（2026-08-07 实测）─────────────────────────────────────
    # 这是**项目级维护**提醒，却曾在每个 session 第 1 轮无条件注入 —— 用户
    # 问一句"负载均衡为什么重要"，回复结尾就被推销 KB dreaming。
    #
    # 第一性原理：维护提醒该在用户**处在能行动的位置**时出现 —— 项目工作的
    # 自然边界，不是新会话的第一句。判据取"本 session 是否真的在做项目工作"：
    # 起过子节点才算。纯问答/闲聊永远不会触发，也就不会被打扰。
    if not ctx.state.hook_state.get("_dispatched_any_child"):
        return None

    # 跨多 turn 缓存：每会话只在第一轮和每 5 轮检查一次（不是每轮都扫文件）
    last_check_turn = ctx.state.hook_state.get(_DREAMING_DUE_LAST_CHECK + "_turn", 0)
    if ctx.turn != 1 and ctx.turn - last_check_turn < 5:
        # 缓存 dreaming_due 状态
        cached = ctx.state.hook_state.get("dreaming_due_cached", False)
        if cached:
            return _build_dreaming_reminder(ctx.state.hook_state.get("dreaming_last_at"))
        return None

    cfg = (ctx.harness.hook_config or {}).get("dreaming_due_reminder", {})
    max_age_days = int(cfg.get("max_age_days", 7))
    is_due, last_at = _check_dreaming_due(ctx.state, max_age_days)

    ctx.state.hook_state[_DREAMING_DUE_LAST_CHECK + "_turn"] = ctx.turn
    ctx.state.hook_state["dreaming_due_cached"] = is_due
    ctx.state.hook_state["dreaming_last_at"] = last_at

    if not is_due:
        return None
    return _build_dreaming_reminder(last_at)


def _build_dreaming_reminder(last_at: str | None) -> list[LLMMessage]:
    if last_at:
        msg = (f"💤 **dreaming_due**：上次 curator Mode 2 (dreaming) 是 {last_at}，"
                f"已超过 7 天没扫 KB。")
    else:
        msg = "💤 **dreaming_due**：从未跑过 curator Mode 2 (dreaming)。"
    msg += (
        "\n\nMode 2 是 KB 长期质量的保证：扫过期 claim、找 synthesis 候选、"
        "生成 opportunity、自审 Mode 3 决策。"
        "\n\n建议主动 propose 给 user 或直接调起："
        "\n```"
        "\nrun_node(node_type='_curator', node_inputs={'mode': 'dreaming'})"
        "\n```"
    )
    return [LLMMessage(role="system", content=msg)]


register_loop_hook(LoopHook(
    name="dreaming_due_reminder",
    description=(
        "检查上次 curator Mode 2 (dreaming) 多久前，超过 N 天 (默认 7) 强提醒。"
        "主要给 _orchestrator 用。"
        "配置：hook_config.dreaming_due_reminder.max_age_days = 7"
    ),
    on_turn_start=_dreaming_due_on_turn_start,
))


register_loop_hook(LoopHook(
    name="reflection",
    description=(
        "每 N 轮在 turn 末注入一段自检 system message，让 LLM 总结进展、记录死胡同、"
        "重新审视假设、推进 required_outputs。opt-in。"
        "通过 `hook_config.reflection.every_n_turns` 控制频率，"
        "`hook_config.reflection.prompt` 自定义内容。"
    ),
    on_turn_end=_reflection_on_turn_end,
))


# ── external_signal_check (v0.7 — file-based control signal 注入) ────────────
#
# 任何外部进程通过 `core.signal.write_signal(project_id, action, content)` 写
# `<project_root>/control_signal.json`，本 hook 每 turn_start 读 + 注入 system
# message + 删文件。
#
# 设计动机：v4 dogfood 实测 experiment 节点 LLM 自我 scale up 跑 2.5h 无停手段
# —— chat.py stdin queue 仅 chat.py 用；e2e_dogfood / cron / 自动化场景没任何
# I/O 通道。signal file = 通用 driver-无关的"外部 → 跑中 agent"通信通道。
#
# 仅 _orchestrator 默认启用（要给其它节点用，yaml `loop_hooks:` 加上即可）。

def _external_signal_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    if not ctx.state.project_id:
        return None
    try:
        from .signal import clear_signal, read_signal
    except ImportError:
        return None
    sig = read_signal(ctx.state.project_id)
    if sig is None:
        return None

    action = sig.get("action", "inject")
    content = sig.get("content", "")
    written_at = sig.get("written_at", "")
    if not content.strip():
        clear_signal(ctx.state.project_id)
        return None

    # 消费 signal，下次 turn 不重复
    clear_signal(ctx.state.project_id)
    ctx.state.append_transcript(
        "external_signal_received",
        turn=ctx.turn,
        action=action,
        content_preview=content[:300],
        written_at=written_at,
    )
    return [LLMMessage(
        role="system",
        content=(
            f"📨 外部 signal 注入 (action={action}, 写入于 {written_at})：\n"
            f"{content}"
        ),
    )]


# ── citation_integrity_check (v0.9 — 防 manuscript / experiment_log 引用编造 claim_id) ──
#
# v5 dogfood 实测：writing LLM 在 manuscript 引 `claim_9f8f2f80` 4+ 次但 KB
# 不存在 = phantom citation。reviewer 看到但没卡 PROCEED。机械层根因：节点
# qc 只数 claim_id 出现次数，不验证每个 id 在 KB 真存在。
#
# 本 hook 在 on_turn_end 自动扫本 turn 新写的 manuscript / experiment_log
# artifact，对每条 cited claim_id 跟 KB 对比；任何 phantom 写一条
# `citation_validation` 事件到 transcript。qc 读 transcript 看结果。
#
# Opt-in via yaml `loop_hooks: [citation_integrity_check]`。默认 writing /
# analysis 都启用（在 yaml 里）。

def _citation_check_target_types() -> set[str]:
    """哪些工件要过引用诚信闸 —— 查类型注册表，不维护名单。

    曾是一份硬编码 set。漏改它的后果是**这道闸对新证据类型整个不存在**，而且
    不报错：幻觉引用照样进 KB，谁也不知道少查了一类。
    """
    from shared.lib.artifact_policy import citation_checked_types

    return set(citation_checked_types())


def _citation_integrity_on_turn_end(ctx: HookContext) -> list[LLMMessage] | None:
    """每 turn 末扫**本 turn 新写**的 manuscript / experiment_log：引用诚信 +
    （v3.2 item#3）manuscript 的 verdict ↔ KB status 一致性。"""
    try:
        from shared.lib.citation_integrity import (
            check_verdict_consistency,
            validate_artifact_citations,
        )
    except ImportError:
        return None

    # 找本 turn 新写的 artifact —— hook_state 里 last_seen_artifact_ids 记上 turn 末
    # 见过的 id 集合；本 turn 末跟现状 diff
    seen = ctx.state.hook_state.get("_citation_check_last_seen", set())
    if not isinstance(seen, set):
        seen = set(seen)
    current_ids = {a["id"] for a in ctx.state.list_artifacts()}
    new_ids = current_ids - seen
    ctx.state.hook_state["_citation_check_last_seen"] = current_ids

    verdict_warnings: list[str] = []
    target_types = _citation_check_target_types()
    for aid in new_ids:
        rec = ctx.state.read_artifact(aid)
        if rec is None:
            continue
        atype = rec.get("type")
        if atype not in target_types:
            continue
        result = validate_artifact_citations(aid, ctx.state)
        ctx.state.append_transcript(
            "citation_validation",
            turn=ctx.turn,
            artifact_id=aid,
            artifact_type=atype,
            passed=result["passed"],
            n_cited=result.get("n_cited", 0),
            n_phantom=result.get("n_phantom", 0),
            phantom_ids=result.get("phantom_ids", []),
            phantom_with_counts=result.get("phantom_with_counts", []),
        )

        # v3.2 item#3：manuscript 的 verdict 一致性（analysis_report 也查）
        if atype in ("manuscript", "analysis_report"):
            vc = check_verdict_consistency(rec.get("content") or "", ctx.state)
            ctx.state.append_transcript(
                "verdict_consistency", turn=ctx.turn, artifact_id=aid,
                passed=vc["passed"],
                undecided_but_concluded=vc["undecided_but_concluded"],
                direct_contradictions=vc["direct_contradictions"],
            )
            if not vc["passed"]:
                parts = []
                for u in vc["undecided_but_concluded"]:
                    parts.append(
                        f"  • {u['id']}：正文下了 '{u['prose_verdict']}' 结论，但 KB "
                        f"里它的 status={u['status']}（尚未定论）—— 要么先 "
                        f"update_claim_status 记录真实判定+证据，要么正文改为'未定论'")
                for c in vc["direct_contradictions"]:
                    parts.append(
                        f"  • {c['id']}：正文说 '{c['prose_verdict']}'，但 KB status"
                        f"={c['status']}（直接矛盾）—— 论文结论必须与 KB 判定一致")
                verdict_warnings.append(
                    f"⛔ manuscript {aid} 的 hypothesis 结论与 KB 判定不一致"
                    f"（'每个结论可溯源'是硬约束）：\n" + "\n".join(parts))

    if verdict_warnings:
        return [LLMMessage(role="system", content="\n\n".join(verdict_warnings))]
    return None


# ── memory_onboarding（turn 1：本节点该知道的既往教训）────────────────────
#
# 取代 `pre_run_briefing`。删掉的不是"注入历史"这件事，是它的**门控**：
# 旧 hook 要求非空 query（`node_inputs.research_question` 或 `harness.kb_query`），
# 而 `kb_query: ""` 在两个消费方语义相反 —— context_engine 读作"没填就派生
# 一个，不许绕开"，这里读作 falsy 直接 return None。实测 9 节点裸调度
# **8 个收不到任何东西**，其中 hypothesis 连主动检索工具都没有。
#
# 现在按 `applies_to` 机械匹配，无 query、无 opt-in：讲的是你这个节点、
# 或你能调到的工具上，本项目付过学费的教训。


def _memory_onboarding_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    if ctx.turn != 1:
        return None    # 后续轮由首用附单在动手时刻送达，不重复灌
    try:
        from core.memory_delivery import onboarding_slice

        names = [str(getattr(t, "name", t)) for t in (getattr(ctx.harness, "tools", None) or [])]
        md = onboarding_slice(ctx.state, ctx.harness.node_type, names, track_delivery=True)
    except Exception as e:
        log.debug("memory onboarding failed: %s", e)
        return None
    if not md:
        return None
    ctx.state.append_transcript(
        "memory_onboarding_injected", turn=ctx.turn,
        node_type=ctx.harness.node_type, bytes=len(md.encode("utf-8")))
    # role=user：中段以 system 注入实测会让模型复述注入文本、输出膨胀 3×
    # （PR#462）。turn 1 虽在段首，但保持与其余注入一致的角色语义。
    return [LLMMessage(role="user", content=md)]


# ── user_files（用户交来的文件：这是机械事实，不是靠前端塞一行字）──────────
#
# 2026-09-04 的事故形状：用户从界面传了一个 800MB 的日志包，agent 全盘 find
# 找不到，于是让用户"把文件放到固定地址"—— 而用户没有 shell，放不了。
#
# 真身不只是那次上传失败。**即使传成功了，模型也没有任何机制知道盘上多了
# 一个文件**：唯一的告知通道是前端往用户的输入草稿里塞一行「📎 附件：路径」，
# 用户一删就没了；材料清单在框架侧零引用。
#
# "用户给了我什么"是纯机械事实（读一个目录），按本仓的分工它就该由框架每轮
# 算好递过去，而不是让模型去猜、去问、去 find。给**绝对路径**：相对路径锚在
# 节点自己的目录上，给它等于把"锚点是谁"这个已经错过一次的问题再交给模型。

_USER_FILES_KEY = "_user_files_fingerprint"
_MATERIAL_SLOT = "material_observation"
_MATERIAL_CHANGE_SLOT = "material_change"


def _retire_material_notice(ctx: HookContext, *, include_listing: bool) -> None:
    from .conversation_store import render_context_change

    retire = {_MATERIAL_CHANGE_SLOT}
    if include_listing:
        retire.add(_MATERIAL_SLOT)
    updated = [m for m in ctx.messages if not (is_framework_notice(m) and m.context_slot in retire)]
    render_context_change(ctx.state, ctx.messages, updated, turn=ctx.turn, source="user_files")


def _user_files_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    worktree = getattr(ctx.state, "project_worktree", None)
    if worktree is None:
        return None
    try:
        from core import materials

        present = materials.inventory(worktree, require_complete=True)
    except Exception as e:                      # 仪表盘缺一格不该让整轮注入失败
        log.debug("user files inventory failed: %s", e)
        _retire_material_notice(ctx, include_listing=True)
        ctx.state.hook_state["_material_inventory_unavailable"] = True
        ctx.state.hook_state.pop("_routed_workspace_revision", None)
        return None

    # A checkpoint records a listing, not a read receipt. A known empty list is
    # different from a new chat where no comparison is possible.
    scope = [
        getattr(ctx.state, "project_id", None),
        getattr(ctx.state, "session_id", None),
        str(worktree),
    ]
    seen = ctx.state.hook_state.get(_USER_FILES_KEY)
    previous = None
    if isinstance(seen, dict) and seen.get("scope") == scope:
        previous = seen.get("files")
    elif isinstance(seen, list) and all(isinstance(row, list) and len(row) == 2 for row in seen):
        # Older conversation checkpoints stored [name, sha256].
        previous = {
            f"{materials.MATERIALS_RELATIVE}/{name}": [digest, None] for name, digest in seen
        }
    if not isinstance(previous, dict) or any(
        not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
        for pair in previous.values()
    ):
        previous = None
    current = {item.path: [item.sha256, item.present] for item in present}
    baseline = previous is not None
    previous = previous or {}
    added = [item for item in present if item.path not in previous] if baseline else []
    changed = [
        item for item in present if item.path in previous and previous[item.path][0] != item.sha256
    ]
    availability = [item for item in present if item.path in previous
                    and previous[item.path][0] == item.sha256
                    and previous[item.path][1] not in (None, item.present)]
    absent = sorted(previous.keys() - current.keys())
    changes = bool(added or changed or availability or absent)
    recovered = ctx.state.hook_state.pop("_material_inventory_unavailable", False)
    if changes:
        # A receipt can change even before a Git commit. Unversioned cached
        # listings and previous tool findings must not masquerade as current.
        from .tool_call_cache import note_mutation

        note_mutation(ctx.state)
    if changes or recovered:
        ctx.state.hook_state.pop("_routed_workspace_revision", None)
    # A previous delta is historical after a new user request. Do not replay it
    # as a fresh change when a later compaction retains only named snapshots.
    if changes or not baseline or ctx.turn == 1:
        _retire_material_notice(ctx, include_listing=changes or not baseline)
    ctx.state.hook_state[_USER_FILES_KEY] = {"scope": scope, "files": current}
    if not changes and ((baseline and not recovered) or not present):
        return None

    lines = [f"## 📎 工作区材料登记（当前 {len(present)} 份）"]
    if not changes:
        lines.append("登记清单恢复可读，与上次有效观察一致。" if baseline
                     else "本会话还没有上次清单，无法判断哪些是新材料。")
        rows = materials.describe(present[:12])
        total = len(present)
    else:
        lines.append("与本会话上次观察到的清单相比：")
        rows = []
        total = len(changed) + len(added) + len(availability) + len(absent)
        for item in changed[:12]:
            old = previous[item.path][0]
            label = (
                f"同路径登记摘要变化（原 {old[:12]}）"
                if old and item.sha256
                else "摘要不全，差异未知"
            )
            rows.append(label + " " + materials.describe([item])[0])
        rows.extend("新增路径 " + line for line in materials.describe(added[:12 - len(rows)]))
        for item in availability[:12 - len(rows)]:
            label = "文件恢复可见" if item.present else "文件不再可见"
            rows.append(label + " " + materials.describe([item])[0])
        for path in absent[:12 - len(rows)]:
            rows.append(f"清单未见 `{path}`（原摘要 {previous[path][0][:12] or '未知'}）")
    lines.extend(rows)
    if total > len(rows):
        lines.append(
            f"另有 {total - len(rows)} 项未展开。当前清单见 `{materials.materials_dir(worktree)}`。"
        )
    lines += [
        "",
        "这里只比较登记路径和摘要，未核对文件内容或对结论的影响。备注仅作材料说明。"
        "按需用 read_file 读取可用原件，登记外部证据用 import_artifact。",
    ]
    ctx.state.append_transcript(
        "user_files_injected", turn=ctx.turn,
        node_type=ctx.harness.node_type,
        n_total=len(present), baseline_known=baseline, n_new=len(added),
        n_changed=len(changed), n_unlisted=len(absent), n_availability=len(availability))
    slot = _MATERIAL_CHANGE_SLOT if changes else _MATERIAL_SLOT
    return [LLMMessage(role="user", content="\n".join(lines), context_slot=slot)]


register_loop_hook(LoopHook(
    name="user_files",
    description=(
        "基于本会话上次观察的路径与登记摘要提示材料变化。首次仅陈述现有清单。"
    ),
    on_turn_start=_user_files_on_turn_start,
    emits=("user_files_injected",),
))


# ── law_review_gate（reviewer 进场：把用户铁律展开成必答检查项）────────────
#
# 铁律要有牙齿，只能靠它在**审查时变成必须逐条回答的问题**，而不是背景散文。
# 本仓的教训：prompt 里写三遍的"必须"不是机制（v21 收尾闸）。
#
# 强度是**红旗不是硬闸**（wangd 2026-08-21 拍板）：硬闸误伤会卡死主路径，
# 先跑两个 dogfood 再论。所以这里只保证"审查时必须逐条回答"，
# 回答"违反了"并不阻断产出 —— 它进 review 结论供人看。


def _law_review_gate_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    if ctx.turn != 1 or ctx.harness.node_type != "_reviewer":
        return None
    try:
        from core.memory_delivery import law_checklist

        laws = law_checklist(ctx.state)
    except Exception as e:
        log.debug("law checklist failed: %s", e)
        return None
    if not laws:
        return None
    lines = ["## ⚖️ 用户所立铁律 —— 本次审查必须**逐条回答**", ""]
    for i, law in enumerate(laws, 1):
        lines.append(f"{i}. {law}")
    lines += [
        "",
        "对每一条给出：**遵守 / 违反 / 不适用**，并给出判据（指向产物里的具体位置）。",
        "「不适用」也要说清为什么不适用 —— 略过不答等于没审。",
        "",
        "这些是**用户亲口立的**，不是我建议的检查项。发现违反时亮红旗写进 "
        "concerns，不必因此直接 revise —— 由人决定怎么处理。",
    ]
    ctx.state.append_transcript("law_checklist_injected", turn=ctx.turn,
                                n_laws=len(laws))
    return [LLMMessage(role="user", content="\n".join(lines))]


register_loop_hook(LoopHook(
    name="law_review_gate",
    description=(
        "reviewer 进场时把 MEMORY.md 的科研铁律逐条展开成**必答检查项**。"
        "铁律是用户亲口立的规矩，散文式地混在背景里等于没有 —— 它必须变成"
        "审查时不能略过的问题。红旗强度：发现违反写进 concerns 供人决断，"
        "不直接阻断产出。"
    ),
    on_turn_start=_law_review_gate_on_turn_start,
))


register_loop_hook(LoopHook(
    name="memory_onboarding",
    description=(
        "turn 1 注入本项目手册中**适用于本节点**的既往教训。匹配按 "
        "`applies_to`（nodes 命中本节点，或 tools 与本节点工具面相交）"
        "机械判定，不做语义相关性判断 —— 相关性会漏，且解释不了为什么没送到。\n\n"
        "无 query 门控、无 opt-in：这些是本项目付过学费买来的东西。"
    ),
    on_turn_start=_memory_onboarding_on_turn_start,
))


register_loop_hook(LoopHook(
    name="citation_integrity_check",
    description=(
        "on_turn_end 自动扫**本 turn 新写**的 manuscript / "
        "experiment_log artifact，找 cited claim_id 是 phantom (KB 不存在) "
        "的。结果写 `citation_validation` 事件到 transcript（qc 读它判）。\n"
        "默认 writing / experiment 节点启用。Hook 本身不卡 —— 真挡是节点 qc "
        "`cited_claim_ids_all_exist_in_kb` 配合做的。"
    ),
    on_turn_end=_citation_integrity_on_turn_end,
    emits=("citation_validation", "verdict_consistency"),
))


# ── author_wiring_check (v1.1 — judge 数错 kb_ingest 参数，照 citation_integrity_check
#    的模式改：Python 先算好确定数字，判断题变算术题) ──
#
# 根因（2026-07 实测复现）：literature 的 papers_have_author_wiring 这条 qc
# 让 judge 自己从 state_summary 里 N 条 kb_ingest（当年还有已下架的
# kb_register_artifact_as_chunk）的 args dump 里数有几条 author_concept_ids
# 非空——judge 数错了（5/7 条明明
# 非空，判成"均未提及"）。check 自己的 description 里写着"v3 dogfood 实测 4
# 个项目都漏 author wiring"，说明这个误判模式反复发生，不是偶然。跟
# citation_integrity_check 解决 phantom citation 误判是同一类根因：判断题
# 伪装成"要从一堆 JSON 里自己数东西"，纯 LLM judge 容易数错或漏看。
#
# 本 hook 在 on_turn_end 直接读 KB（不靠 judge 从 tool_call args 里数），
# 统计**本 run** 新写入的 chunk 里有几条带非空 author_concept_ids，写
# `chunk_author_wiring` 事件到 transcript（只在数字变化时写，避免刷屏）。
# qc 读这里的 n_chunks_this_run / n_with_author_wiring 两个数，判断题变
# "n_with_author_wiring >= threshold" 的算术题。
#
# Opt-in via yaml `loop_hooks: [author_wiring_check]`。

def _author_wiring_on_turn_end(ctx: HookContext) -> list[LLMMessage] | None:
    """每 turn 末统计**本 run** 写入的 chunk 里有几条带 author_concept_ids。"""
    chunks_this_run = [
        c for c in ctx.state.list_kb("chunks")
        if c.get("created_by_run_id") == ctx.state.run_id
    ]
    n_total = len(chunks_this_run)
    with_author = [c["id"] for c in chunks_this_run if c.get("author_concept_ids")]
    missing = [c["id"] for c in chunks_this_run if not c.get("author_concept_ids")]

    current = (n_total, len(with_author))
    if ctx.state.hook_state.get("_author_wiring_last") == current:
        return None    # 数字没变化 → 不重复写事件（避免刷屏）
    ctx.state.hook_state["_author_wiring_last"] = current

    ctx.state.append_transcript(
        "chunk_author_wiring",
        turn=ctx.turn,
        n_chunks_this_run=n_total,
        n_with_author_wiring=len(with_author),
        chunk_ids_with_author=with_author,
        chunk_ids_missing_author=missing,
    )
    return None


register_loop_hook(LoopHook(
    name="author_wiring_check",
    description=(
        "on_turn_end 直接查 KB 统计**本 run** 写入的 chunk 里有几条带非空 "
        "author_concept_ids，写 `chunk_author_wiring` 事件到 transcript（字段 "
        "n_chunks_this_run / n_with_author_wiring / chunk_ids_with_author / "
        "chunk_ids_missing_author）。只在数字变化时写，避免刷屏。\n"
        "解决的问题：让 judge 自己从一堆 kb_ingest 之类的写入调用 "
        "的 args dump 里数有几条非空 author_concept_ids 容易数错（2026-07 实测：5/7 "
        "条明明非空，judge 判成'均未提及'）。现在判断题变算术题——qc 直接读 "
        "n_with_author_wiring 跟 threshold 比大小，不用自己数。"
    ),
    on_turn_end=_author_wiring_on_turn_end,
    emits=("chunk_author_wiring",),
))


register_loop_hook(LoopHook(
    name="external_signal_check",
    description=(
        "每 turn_start 读 <project_root>/control_signal.json，存在则把 content "
        "注入 system message + 删文件。任何外部进程 (CLI / driver / cron) 调"
        " `core.signal.write_signal(...)` 即可触发。\n"
        "action ∈ {inject (普通 system msg), pause (LLM 调 request_human_input), "
        "abort (LLM 立刻 wrap up)}。"
        "默认仅 _orchestrator 启用（其它节点 yaml `loop_hooks:` 加上才生效）。"
    ),
    on_turn_start=_external_signal_on_turn_start,
))


# ── project_orientation（v2.1：Workspace-First 的定向层）─────────────────────
#
# Workspace-First 三层里的第三层。材料层（全读/各写各的）和叙事层
# （research_state / MEMORY.md 单写者）都已成立，但"项目现在什么样"仍要
# 每个节点自己去翻 —— 而实测反复证明：**只要还需要模型主动去查，它就有
# 一半概率不查**（契约不查、validate 不调、reviewer 猜 artifact id 猜出 404、
# orchestrator 每轮花几个工具调用"先看看现状"）。
#
# 本 hook 把三样机械事实开局摆到**每个绑定了 worktree 的节点**面前：
#   1. 项目目录里各节点交付了什么（一行一节点，带产物数与最新几个 id）
#   2. 最新 research_state 的裁决摘要（version/verdict/未裁决假说）
#   3. MEMORY.md 中尚未分节的历史补注
# 全部来自扫盘，不问模型、不猜。版本未变时不重复注入。

_ORIENTATION_KEY = "_project_orientation_shown"

#: 「哪些 artifact 对下游有价值」的判据在类型注册表里声明一次
#: （`shared.lib.artifact_policy.framework_internal`），这里只查表。
#: 仓库初始化模板（"Owner: `x`." 之类），不算节点自述。
_BOILERPLATE_README = __import__("re").compile(r"^(Owner:\s*`?\w+`?\.?|The owner controls)")


def _rank_for_downstream(ids: list[str]) -> list[str]:
    """预览要挑**下游用得上**的，不是字母序靠前的。

    E2E v13 实测：hypothesis 交付 16 个产物，预览显示的却是
    `compression_log__compression_turn_24, compression_log__compression_turn_39,
    hypothesis_cluster_report__…` —— 按字母序取前三，把
    pre_registration / research_state 这两个真正的交付物挤掉了。
    字母序不是重要性；定向层给的线索是噪音，等于没给。
    """
    from shared.lib.artifact_policy import rank_for_downstream

    return rank_for_downstream(list(ids))


#: 定向注入的统一前缀 —— summarizer 压缩后按它识别并**取代**旧定向
#: （同 notice 的 superseded 纪律：合并了内容就要删被取代的那条，PR #351 的教训）。
ORIENTATION_PREFIX = "🗺️ **项目现状"


def build_orientation_snapshot(state) -> str | None:
    """扫盘生成项目现状文本（纯函数，无 hook 状态副作用）。

    两个调用方：turn-1 的定向 hook；summarizer 压缩后的事实重扫（P4）——
    摘要只管叙事连续性，事实以压缩当刻的重扫为准，不让账本以权威口吻
    断言可能已过期的状态。
    """
    worktree = getattr(state, "project_worktree", None)
    if worktree is None:
        return None

    from pathlib import Path

    root = Path(worktree)

    # Full manuscript readers need file locations and execution facts, without
    # the project's account of what they should conclude. Applies on rescan too.
    hooks = getattr(state, "hook_state", {})
    inputs = hooks.get("node_inputs") or {}
    reading_paper = (getattr(state, "node_type", "") == "_reviewer"
                     and inputs.get("source_node_type") == "writing"
                     and hooks.get("_review_reader_subject") ==
                     [inputs.get("artifact_id"), inputs.get("subject_version")])

    # 1) 各节点交付面（机械事实）+ 节点自述 README 头（叙事，自愿维护 ——
    #    写了就会被带给所有后续节点看：可见性激励，不是又一道门）
    # 各目录下有哪些记录：问账本，不扫盘（正文文件本身不带类型和出处）。
    from core.ledger import workspace_store

    ids_by_dir: dict[str, list[str]] = {}
    for head in workspace_store(root).heads().values():
        top = head.path.split("/", 1)[0] if head.path else ""
        if top:
            ids_by_dir.setdefault(top, []).append(head.artifact_id)
    rows = []
    for node_dir in sorted(p for p in root.iterdir() if p.is_dir() and p.name != ".git"):
        ids = sorted(ids_by_dir.get(node_dir.name, []))
        readme_line = ""
        readme = node_dir / "README.md"
        if not reading_paper and readme.is_file():
            try:
                first = next((l.strip() for l in
                              readme.read_text(encoding="utf-8").splitlines()
                              if l.strip() and not l.startswith("#")), "")
                # 仓库初始化写的模板不是自述。E2E v13 实测：每个节点都挂着一句
                # "Owner: `x`." —— 零信息量，还掩盖了"这个节点还没写自述"。
                if first and not _BOILERPLATE_README.match(first):
                    readme_line = f" ｜ 自述：{first[:150]}"
            except OSError:
                pass
        if not ids and not readme_line:
            continue
        preview = _rank_for_downstream(ids)
        head = ", ".join(preview[:3]) + (" …" if len(ids) > 3 else "")
        # 路径写成**可以直接粘进工具的形式**。
        #
        # 这一行原来写 `figures/`，那是**工作区根**坐标；而文件工具的相对
        # 路径锚在**节点自己的目录**（working_directory）。于是读到地图的
        # writing 节点照抄 `figures/figures`，被解析成
        # `paper/postprocess/figures` —— 不存在。
        #
        # v22 实测：`list_files` 89 次"找不到目录"，**全部**是这个形状
        # （writing/postprocess/…、writing/writing/latex_build、
        #  experiment/writing/latex_build）。89 次里 89 次都收到了"下现有：…"
        # 的邻居提示，仍然纠正不过来 —— 因为 agent 没有猜，它在**忠实使用地图
        # 给的坐标**，只是那套坐标工具不认。
        #
        # 地图给什么，agent 就用什么。所以地图必须给能直接用的字符串：绝对路径。
        # 这与"报错必须列出正确答案"是同一条规矩 —— 提示不能只说"不对"，
        # 要给对的那个。
        rows.append(f"  - `{node_dir.resolve()}/`：{len(ids)} 个产物"
                    + (f"（{head}）" if ids else "") + readme_line)

    # 空项目（画图/调研一次性任务的开局）什么都不注入 —— 没内容的定向是噪音。
    from core.memory import legacy_orientation_lines

    notes = [] if reading_paper else legacy_orientation_lines(state)
    if not rows and not notes:
        return None

    lines = [
        f"{ORIENTATION_PREFIX}（机械扫描）** —— 整个目录你都可读；写只限自己的作用域。",
        "",
        # 坐标系必须写明：文件工具的相对路径**锚在你自己的节点目录**，不是工作区根。
        # 下面列的是绝对路径，可以直接粘进 list_files / read_file。跨节点取料时
        # 请用它们，别自己拼相对路径（v22 实测：拼错 89 次，全是把节点名贴重了）。
        "**路径怎么写**：相对路径锚在你自己的节点目录；跨节点请直接用下面的绝对路径。",
        "",
    ]
    if rows:
        lines.append("**各节点已交付**：")
        lines.extend(rows)

    # 2) research_state 摘要（叙事层权威：Analysis）
    try:
        from core import research_state_reader as _rs

        best = None if reading_paper else _rs.latest_located(root, state=state)
        if best is not None:
            version, record, source = best
            meta = _rs.metadata_of(record)
            unresolved = [str(r.get("id")) for r in (meta.get("hypotheses") or [])
                          if isinstance(r, dict) and str(r.get("status")) == "active"]
            try:
                shown = source.relative_to(root)
            except ValueError:
                shown = source
            shown = _rs.scoped_read_hint(state, version) or shown
            lines += ["", f"**研究状态**（research_state v{version}，"
                          f"verdict=`{meta.get('verdict')}`）：未裁决假说 "
                          f"{', '.join(unresolved) if unresolved else '（无）'}；"
                          f"详读 `{shown}`"]
    except Exception:
        # 观察层不打断主流程，但**不能静默** —— 这一段消失过一次（读取口径
        # 改造时返回值形状变了），只有一条断言正文的测试抓到了。
        log.warning("orientation: research_state 摘要生成失败", exc_info=True)

    if notes:
        lines += ["", "**历史补注**（MEMORY.md，供查证，不构成本次授权）：",
                  *[f"  {line}" for line in notes]]

    # 4) 这台执行主机提供什么算力软件（部署声明，机器生成）
    #
    # 加这一段的理由是一次真实事故：experiment 用 `which lammps || which lmp`
    # 探测，而二进制叫 `lmp_serial`，两个都没中 → 判定"没装" → 去 conda
    # install。LAMMPS 一直在 `/opt/homebrew/bin/lmp_serial`，上一轮还用它跑成
    # 功过。**平台不知道自己有什么**，于是每轮会话都靠模型猜二进制名。
    #
    # 空登记表也出这一段：沉默会被读成"这里什么都没有"。
    try:
        from .host_capabilities import render_section

        lines += ["", render_section()]
    except Exception:
        pass

    # 5) 这一轮跑在什么执行上下文里（机械生成：OS、隔离后端守住/没守住什么、shell、
    #    python、后端特有的「别去碰」）。
    #
    # 加这一段的理由也是一次真实事故（#1263，2026-10-29 诊断包）：Windows 个人版上
    # 用户问「能连本机 ubuntu 子系统吗」，experiment 在受限完整性级别下跑了两趟 11 条
    # wsl.exe 探针、两趟 reviewer，约 1200 万 token，最后得出一个进程起来之前就确定
    # 的事实：这个上下文够不着 WSL 服务。平台知道，模型不知道 —— 和第 4 段同一种病。
    try:
        from .execution_context_facts import render_section as render_execution_context

        lines += ["", render_execution_context()]
    except Exception:
        log.warning("orientation: 执行上下文段落生成失败", exc_info=True)

    return "\n".join(lines)


def _project_orientation_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    state = ctx.state
    if getattr(state, "project_worktree", None) is None:
        return None
    previous = state.hook_state.get(_ORIENTATION_KEY)
    revision = state.hook_state.get("_research_view_revision") or True
    if previous and (ctx.turn != 1 or previous == revision):
        return None
    text = build_orientation_snapshot(state)
    from .conversation_store import render_context_change

    messages = getattr(ctx, "messages", [])
    updated = [m for m in messages if not (
        (is_framework_notice(m) or m.role == "system")
        and framework_notice_body(m).startswith(ORIENTATION_PREFIX))]
    render_context_change(state, messages, updated, turn=ctx.turn, source="project_orientation")
    state.hook_state[_ORIENTATION_KEY] = revision
    if text is None:
        return None
    return [LLMMessage(role="system", content=text, context_slot="orientation")]


_ORG_ORIENTATION_KEY = "_org_orientation_shown"

#: 哪些节点该在开局收到 org 知识。判据是"它在**立问题/定方向**"——
#: 那是组织已知最该起作用的时刻。执行类节点开局不需要（它们的输入由
#: 派发决定），配方注入在实验阶段另行接入。
_ORG_ORIENTATION_NODES = ("analysis", "_orchestrator")


def _org_orientation_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """开题注入：立问题之前先摆出"本组已知什么"。

    为什么是 hook 而不是"让模型自己 search_kb"：**只要还需要模型主动去查，
    它就有一半概率不查**（实测）。复利不押注在模型的主动性上 ——
    org KB 若只提供检索接口，它就是个没人再看的抽屉。

    每个 state 注入一次；org 空时静默（"本组没读过这个方向"由
    org_delivery 决定要不要说，这里不编造）。
    """
    state = ctx.state
    if canonical_node_type(str(getattr(state, "node_type", ""))) not in _ORG_ORIENTATION_NODES:
        return None
    if state.hook_state.get(_ORG_ORIENTATION_KEY):
        return None
    state.hook_state[_ORG_ORIENTATION_KEY] = True
    try:
        from core.org_delivery import org_orientation

        text = org_orientation(state)
    except Exception:
        return None
    if not text:
        return None
    return [LLMMessage(role="system", content=text)]


register_loop_hook(LoopHook(
    name="org_orientation",
    description=(
        "开局注入组织知识（验证结论 / 死路 / 适用条件 / 复现记数），机械触发、"
        "常数上限。终态沉淀 ↔ 开题注入构成复利飞轮，缺送达侧则 org KB 退化成"
        "没人看的抽屉。"
    ),
    on_turn_start=_org_orientation_on_turn_start,
))


register_loop_hook(LoopHook(
    name="project_orientation",
    description=(
        "开局注入项目现状（各节点交付面 / research_state 摘要 / MEMORY.md 历史补注），"
        "全部机械扫盘。Workspace-First 的定向层：全局可读 ≠ 全局了解。"
    ),
    on_turn_start=_project_orientation_on_turn_start,
))


# ── turn_budget ──────────────────────────────────────────────────────────────

def _turn_budget_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    """快没轮次时告诉它，让它来得及收尾。

    E2E v23 实测：experiment 在第 40 轮被切断，14 个模拟全跑完但 MSD 分析
    一行没做 —— 它是**事后**才知道有上限的。知道"还剩 8 轮"的节点可以先把
    已算出的结果落成产物、把长任务拆两轮；不知道的只能一路往前，剪在哪儿
    全看运气。

    上限从 hook_state 读（`agent_loop` 每轮记），不从 `ctx.harness.max_turns`
    读 —— 后者是 yaml 声明值，可能是 0（"由框架决定"），和**实际生效的**上限
    是两个数。同一个问题两个来源，取错那个这条提示就永远算不对。
    """
    from core.research_deadline import research_window_notice
    from core.turn_budget import budget_notice

    note = budget_notice(turn=ctx.turn,
                         max_turns=ctx.state.hook_state.get("_max_turns"))
    if window := research_window_notice(ctx.state):
        note = "\n".join(filter(None, (note, window)))
    return [LLMMessage(role="system", content=note)] if note else None


register_loop_hook(LoopHook(
    name="turn_budget",
    context_slot="turn_budget",
    description=(
        "快没轮次时提醒节点收尾（过半 / 剩 1/4 / 剩 5 轮三档，越紧越具体）。"
        "用途：撞上限从'意外'变成'可以提前避开的事'——被切断在半途的产物"
        "对下游几乎没用。"
    ),
    on_turn_start=_turn_budget_on_turn_start,
))



# ── situation_router（v1，orchestrator 专用）────────────────────────────────
#
# 调度器是用户交互的主入口，但它此前只有一处真正的"局面路由"：中途打断模式
# （chat.py fork 出专用小 prompt + 单工具）。其余所有局面 —— 新项目开题 / 收尾
# 三步欠账 / 研究推进中 —— 共用同一份大 system prompt，模型要自己从十几个段落
# 里翻出"我现在处于哪种局面、这一轮该怎么解读用户输入"。
#
# 2026-08-17 实测（英国饮食文化开题）：新项目第一条消息，orchestrator 按训练
# 先验走了 literature→hypothesis→writing 老管线 —— v2.1 的"开题入口是
# analysis"写在 prompt 第 200 行上下，没竞争过第 75 行的老示例。
#
# 本 hook 把"局面"变成机械判定 + 每轮一条**覆盖式**注入：
#   - 局面(flow_debt / fresh / in_research)框架判，语义意图仍归模型 ——
#     分界线就是"框架能机械回答的判断别交给模型"。
#   - 覆盖不追加：同一 marker 的旧消息先移除再注入新的；内容没变且旧消息还在
#     时整体 no-op（保 byte-identity → 驻定重放与 prompt cache 不被打扰）。

_SITUATION_MARKER = "📍 **局面**"


def _latest_research_state(state) -> tuple[str | None, dict | None]:
    """返回 (最新 research_state 的读取方式, 同一版本记录)；没有则 (None, None)。

    worktree 是权威（v2.1 产物落节点 Git 目录）；未绑 Project 的 run 退回
    本 run artifacts。路径给**绝对路径** —— 地图必须给能直接粘进工具的坐标
    （E2E v22：给工作区根坐标，89/89 次被解析成不存在的路径）。
    """
    from pathlib import Path

    worktree = getattr(state, "project_worktree", None)
    if worktree is not None:
        # 唯一读取实现在 core/research_state_reader —— 这里此前按 mtime 挑文件，
        # 与那边按版本号挑是两条会分叉的"最新"规则。
        from core import research_state_reader as _rs

        found = _rs.latest_located(worktree, state=state)
        if found is None:
            return None, None
        _version, record, path = found
        return _rs.scoped_read_hint(state, _version) or str(Path(path).resolve()), record
    # 未绑 Project 的 run（CLI / fixture）：退回本 run artifacts 查存在性
    try:
        for a in state.list_artifacts():
            if a.get("type") == "research_state":
                return f"artifact:{a.get('id')}（read_artifact 可读）", state.read_artifact(a["id"])
    except Exception:
        pass
    return None, None


def _detect_situation(state) -> tuple[str, list[str]]:
    """机械判定当前局面。返回 (situation_key, 注入正文行)。"""
    rs_path, record = _latest_research_state(state)
    deadline = (getattr(state, "research_deadline", None) or {}).get("deadline_at")
    lines = [f"- 本次授权的截止时间：{deadline}"] if deadline else []
    from core.research_situation import manuscript_facts
    from core.resource_budget import usage

    if budget := usage(state):
        lines.append("- 本执行树的资源账：" + json.dumps(budget, ensure_ascii=False))
    lines.extend(manuscript_facts(state))
    if rs_path is None:
        # 未登记判断的工作区也可能已经有材料、冻结承诺或完成的实验。
        lines.append("本项目尚无已登记的 research_state。")
        lines.extend(_research_facts(state))
        return "fresh", lines

    from core.research_state_reader import metadata_of

    record = record or {}
    meta = metadata_of(record)
    verdict = meta.get("verdict")
    lines.append(
        f"- 最新 research_state：`{rs_path}`" + (f"（verdict={verdict}）" if verdict else "")
    )
    version = meta.get("version") or record.get("version")
    if version:
        lines.append(f"- 研究判断 v{version}，记录者：{record.get('produced_by_run_id') or '来源未登记'}")
    for name, value in (("科学问题", meta.get("research_question")),
                        ("修订依据", meta.get("change_reason")),
                        ("未决分歧", meta.get("gaps")),
                        ("当时建议的下一步（非授权）", meta.get("next_steps")),
                        ("当时引用的分析意见版本", meta.get("scientific_assessment_refs"))):
        if value:
            rendered = json.dumps(value, ensure_ascii=False)
            if len(rendered) > 400 and isinstance(value, list):
                rendered = (
                    json.dumps(value[0], ensure_ascii=False) + f"（共 {len(value)} 项，详见原记录）"
                )
            lines.append(f"- {name}：" + (rendered if len(rendered) <= 400 else "详见该版研究记录"))
    from core.result_review import later_measurements
    if new_results := later_measurements(state):
        lines.append("- 以下测量晚于已登记判断，不能由旧结论代为解释。研究接续时由 Analysis 对照原预测和原始读数，"
                     "查清支持、冲突与未测项后再使用。仅查进度不派工。"
                     + "、".join(new_results))
    hypotheses = meta.get("hypotheses")
    for row in hypotheses[:6] if isinstance(hypotheses, list) else []:
        if isinstance(row, dict):
            item = {k: row[k] for k in ("id", "status", "proposition", "note", "evidence") if row.get(k)}
            rendered = json.dumps(item, ensure_ascii=False)
            if len(rendered) > 480:
                identity = {k: item[k] for k in ("id", "status", "evidence") if k in item}
                rendered = json.dumps(identity, ensure_ascii=False) + "（理由详见该版研究记录）"
            lines.append(
                "- 研究意见：" + (rendered if len(rendered) <= 480 else "详见该版研究记录")
            )
    lines.extend(_research_facts(state, rs_path=rs_path, verdict=verdict))
    return "in_research", lines


def _research_facts(state, *, rs_path: str | None = None,
                    verdict: str | None = None) -> list[str]:
    """研究面的机械事实 —— 目标 / 承诺账进度 / 证据库存。

    局面注入原先只回答"**流程**走到哪了"（收尾欠不欠账、有没有计划），回答不了
    "**研究**走到哪了"。于是调度器只能按默认剧本派发：2026-08-18 英国饮食那趟，
    一份全是文献裁决的 research_plan 被派给了计算实验节点，而"盘上零证据产物"
    是 experiment 进场后自己发现的 —— 那本该是派发前就该知道的事。

    算在 `core/research_situation`（可单测、不依赖 hook）；这里只调用。任何
    异常都吞掉：仪表盘缺一格不该让整轮注入失败。
    """
    try:
        from core.research_situation import compute_situation, render_situation_facts

        return render_situation_facts(
            compute_situation(state, research_state_path=rs_path,
                              research_state_verdict=verdict)
        )
    except Exception:
        return []


def _situation_overlays(state) -> list[str]:
    """跨局面的附加事实（后台子节点 / continuous），都便宜、都机械。"""
    out: list[str] = []
    from core import continuous_research
    from core.session_driver import autonomy_mode

    if continuous_research.enabled(state):
        out.append("- " + continuous_research.GUIDANCE)
    else:
        out.append("- 派单与验收回到本会话用户原话。只要求明确交付物和确保其正确可用的必要条件。"
                   "允许合理默认值时尊重承办者的有效选择。自拟阈值、额外求解、收敛分析和报告"
                   "若非必需，只列为可选建议。已有可靠验证就复用，返修须指出未满足的原要求"
                   "或会影响可用性的具体缺陷及证据。")
    mode = autonomy_mode(state)
    guidance = {
        "assisted": "协作。已授权的工作直接做。尚未确定的关键研究方向、重要方案取舍和核心结论，"
                    "用 request_human_input 请用户确认。常规计算、调试和核对无需逐步确认。",
        "autonomous": "自主。自行决定委托范围内的研究步骤和返修。需本人选择或新增授权时，"
                      "用 request_human_input 的 human_decision_reason 标明原因。"
                      "自动审核不能代替用户扩大委托。",
        "unattended": "无人值守。不要等待或假设用户答复。限于既有目标、权限和预算，"
                      "缺少决定或授权时跳过相关步骤，尝试范围内的替代方法。确实无法推进时报告已有结果、"
                      "缺口和恢复条件并结束，不重复申请，不把人工决定登记为可轮询的外部事件。",
    }.get(mode)
    if guidance:
        out.append(f"- 审批策略不改变任务范围。{guidance}")
        out.append("- 按当前委托确定交付物。只要求制图、查资料或写代码时，完成即止。"
                   "仅在委托包含完整研究目标时持续推进实验或写作。")
    science = getattr(state, "science_goal", None)
    if science and science.engaged:
        out.append(science.guidance())
    try:
        from core.pause import active_children

        others = active_children(state)
        if others:
            kinds = ", ".join(sorted({r.node_type for r in others}))
            out.append(f"- ⏳ {len(others)} 个子节点还在跑（{kinds}）。")
    except Exception:
        pass
    if (state.hook_state.get("continuous_loop")
            and state.hook_state.get("continuous_phase", "running") == "running"):
        from core.research_situation import research_under_way

        observed = "已发现项目研究记录" if research_under_way(state) else "未发现可续办的项目研究记录"
        out.append(f"- 自动续办已启用，{observed}。仅续办本会话实际受托的工作。"
                   "其他会话的稿件、评审和待办只作背景，问候不授权查看或执行旧任务。")
    return out


def current_situation_notice(state) -> tuple[str, str]:
    situation, lines = _detect_situation(state)
    lines += _situation_overlays(state)
    from core.study_feedback import pending_study_context
    if pending := pending_study_context(state):
        lines.append(pending)
    from shared.lib.scientific_assessments import manuscript_revision_handoff
    if handoff := manuscript_revision_handoff(state):
        lines.append("- 当前委托绑定的稿件与 Analysis 意见：" + json.dumps(
            {key: handoff[key] for key in ("manuscript", "author_run_id", "assessment_sources")},
            ensure_ascii=False))
    return situation, f"{_SITUATION_MARKER}（`{situation}`）\n" + "\n".join(lines)


def _situation_router_on_turn_start(ctx: HookContext) -> list[LLMMessage] | None:
    state = ctx.state
    if state.node_type != "_orchestrator":
        return None
    # No prompt churn between tool rounds unless policy, materials or work changed.
    mode = state.hook_state.get("autonomy_mode")
    workspace = state.hook_state.get("_research_view_revision")
    science = getattr(state, "science_goal", None)
    revision = science.context_version if science and science.engaged else None
    if (ctx.turn != 1 and state.hook_state.get("_routed_approval_mode") == mode
            and state.hook_state.get("_routed_workspace_revision") == workspace
            and state.hook_state.get("_routed_science_revision") == revision):
        return None

    situation, text = current_situation_notice(state)
    state.hook_state["_routed_approval_mode"] = mode
    state.hook_state["_routed_workspace_revision"] = workspace
    state.hook_state["_routed_science_revision"] = revision
    current = [m for m in ctx.messages
               if (is_framework_notice(m) or m.role == "system")
               and framework_notice_body(m).startswith(_SITUATION_MARKER)]
    # The rendered view is the only evidence of what is present. A second
    # last-text cache survives message rollback and can hide a stale snapshot.
    if len(current) == 1 and framework_notice_body(current[0]) == text:
        return None            # 局面没变且旧消息还在 —— 整体 no-op，保 byte-identity

    # 覆盖式：移除旧的局面消息（不管几条），再注入新的
    from .conversation_store import render_context_change

    updated = [
        m for m in ctx.messages
        if not ((is_framework_notice(m) or m.role == "system")
                and framework_notice_body(m).startswith(_SITUATION_MARKER))
    ]
    render_context_change(state, ctx.messages, updated, turn=ctx.turn, source="situation_router")
    state.append_transcript("situation_routed", situation=situation)
    return [LLMMessage(role="system", content=text, context_slot="research_situation")]


register_loop_hook(LoopHook(
    name="situation_router",
    description=(
        "orchestrator 专用局面路由（v1）：每条用户消息前机械判定当前局面"
        "（flow_debt / fresh / in_research + 后台子节点、continuous overlay），"
        "覆盖式注入一条局面消息 —— 局面归框架判，意图归模型判。"
        "同内容不重复注入（保驻定重放与 prompt cache）。"
    ),
    on_turn_start=_situation_router_on_turn_start,
))


def _integration_targets(artifact_ids: list[str]) -> list[str]:
    """整合目标按同一个判据算 —— 与 run_node 建 flow entry 同源。"""
    from shared.lib.artifact_policy import integration_targets

    return integration_targets(list(artifact_ids or []))



register_loop_hook(LoopHook(name="closing_manifest",
    description="Delivery links are appended deterministically to the final reply."))
register_loop_hook(LoopHook(name="presentation_gate",
    description="Unpresentable links are disclosed in the final reply, without a rewrite veto."))


def _offer_to_the_organisation_on_end(ctx: HookContext, _result=None) -> None:
    from core.coordinator_turn import completed, current
    if not completed(ctx.state) or not current(ctx.state).get("delivery"):
        return None
    project_id = str(getattr(ctx.state, "project_id", "") or "")
    if not project_id:
        return None
    from datetime import datetime, timezone

    from core import kb_promotion

    try:
        out = kb_promotion.offer_to_the_organisation(
            ctx.state, project_id=project_id,
            at=datetime.now(timezone.utc).isoformat())
    except Exception as exc:  # noqa: BLE001 —— 收尾不能被它卡住，留痕即可
        ctx.state.append_transcript("organisation_offer_failed",
                                    error=f"{type(exc).__name__}: {exc}"[:500])
        return None
    if out["terminal"]:
        ctx.state.append_transcript(
            "organisation_offered",
            landed=[x["source_id"] for x in out["landed"]][:50],
            queued=[x["proposal_id"] for x in out["queued"]][:50],
            already=len(out["already"]),
            blocked=[b["source_id"] for b in out["blocked"]][:50],
            failed=out["failed"][:20],
        )
    return None


register_loop_hook(LoopHook(
    name="offer_to_the_organisation",
    description=(
        "调度器正常交付时跑一次终态晋升："
        "书目与死路直落组织知识，验证结论与方法配方进组织的待审（管理员裁）。"
        "终态判据读冻结事实，说早了什么都不发生；重复宣称只交一次。只交不拦、不回话。"
    ),
    on_end=_offer_to_the_organisation_on_end,
    emits=("organisation_offered", "organisation_offer_failed"),
))


# ── 说了只读就得对得上（#973）──────────────────────────────────────────────


def _read_only_promise_on_end(ctx: HookContext, result) -> None:
    from core.side_effect_contract import reconcile
    observed = reconcile(ctx.state)
    if observed.contradiction:
        ctx.state.append_transcript("read_only_promise_contradicted",
            user_source_changed=len(observed.user_source), paths=observed.user_source[:50])


register_loop_hook(LoopHook(name="read_only_promise",
    description="Observe actual read-only side effects; the reply projection appends facts.",
    on_end=_read_only_promise_on_end, emits=("read_only_promise_contradicted",)))
