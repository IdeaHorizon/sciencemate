"""记忆的送达 —— 沉淀只是回路的一半。

## 为什么四条通道都必须机械触发

「只要还需要模型主动去查，它就有一半概率不查」是本仓实测出来的。上一代把
33.5KB 高质量教训放在盘上，主动读工具却被撤下、被动注入又被 `kb_query`
门控挡死 —— 实测 9 个节点里 8 个裸调度下**一个字节都收不到**。

所以这里没有 query 门控、没有 opt-in、没有"相关性判断"：

    宪法      每轮，全节点        用户立的规矩，逐字
    局面      每 run 开工         盘面现算 + 调度器叙事
    开工切片   turn 1，全节点      手册中适用于本节点的条目
    首用附单   首次调用工具 X 时    手册中挂在 X 上的条目

前两条无条件；后两条按 `applies_to` **机械匹配**，不按语义相关性 ——
相关性判断需要 embedding、会漏、且解释不了为什么没送到。

## 预算

全部是**常数**，不随手册规模变（KB「有界读取」原则的记忆版）：手册长到
一千条，注入量还是这些。手册可以长 —— 它是参考区，靠切片送达。
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from core import memory as M

log = logging.getLogger(__name__)

#: 局面段预算（调度器上下文是全系统最稀缺的资源）。
SITUATION_BYTE_CAP = 3_072
#: 开工切片预算。
ONBOARDING_BYTE_CAP = 4_096
#: 首用附单：最多几条、多长。挂在一个工具上的教训超过 2 条，
#: 说明那个工具本身该修了，不是靠念更多条给模型听。
TOOL_BRIEF_MAX_ENTRIES = 2
TOOL_BRIEF_BYTE_CAP = 512

CONSTITUTION_HEADING = "## 📜 本项目的目标与铁律（用户所立）"
SITUATION_HEADING = "## 🧭 研究局面（框架现算）"
ONBOARDING_HEADING = "## 📕 与你这次工作有关的既往教训"
TOOL_BRIEF_HEADING = "📕 这个工具上次咬过人"


def _truncate(text: str, cap: int) -> str:
    """按**字节**截断并留痕。静默截断等于骗读者。"""
    raw = text.encode("utf-8")
    if len(raw) <= cap:
        return text
    suffix = f"\n…（摘录；全文用 memory_recall，预算 {cap} 字节）"
    return raw[:max(0, cap - len(suffix.encode()))].decode("utf-8", errors="ignore") + suffix


# ── 通道 1：宪法 ────────────────────────────────────────────────────────────


def constitution_block(state: Any) -> str | None:
    """研究目标 + 科研铁律。**无条件注入，位于一切可变状态之前。**

    它的权威来自说话的人，不来自加工 —— 所以排在被模型改写过的任何东西前面。
    """
    goal = M.read_section(state, M.SECTION_GOAL).strip()
    law_entries = M.laws(state)
    if not goal and not law_entries:
        return None
    out = [CONSTITUTION_HEADING, "",
           "先执行本轮明确要求，临时例外只覆盖对应事项，其余事项沿用以下现行约定。"
           "历史输入不能恢复已替换的规则。用户所说的兜底值仅在没有适用约定时使用。", ""]
    if goal:
        out += [f"**研究目标**\n\n{goal}", ""]
    if law_entries:
        out.append("**科研铁律**（违反会在 review 亮红旗）")
        out.append("")
        for text in _applicable_laws(state, law_entries):
            out.append(f"- {text}")
        out.append("")
        # 出处不进注入面：它是给**人**看的审计线索，进 prompt 只会挤占预算。
        # 要看依据就读 MEMORY.md —— 那才是它该被读到的地方。
    return "\n".join(out).strip()


def _applicable_laws(state, entries):
    from core.memory_contract import compile_requirements, current_request

    if not any("json" in e.text.casefold() for e in entries):
        return [e.text for e in entries]
    request = current_request(state)
    explicit = compile_requirements(request, "request")
    overrides = {r.field for r in explicit if r.op != "present"}
    active = []
    for entry in entries:
        parsed = compile_requirements(entry.text) if overrides else []
        if parsed and all(x.field in overrides for x in parsed):
            continue
        active.append(entry.text)
    if explicit:
        active.extend(f"本轮 JSON 字段 {x.field} {x.op} {x.value!r}" for x in explicit)
    return active


def law_checklist(state: Any) -> list[str]:
    """铁律逐条 —— 供 reviewer 机械展开成必答检查项。

    prompt 里写的"必须"不是机制（v21 收尾闸的教训）。铁律要有牙齿，
    只能靠它在审查时变成**必须逐条回答的问题**，而不是背景散文。
    """
    entries = M.laws(state)
    return _applicable_laws(state, entries) if entries else []


# ── 通道 2：局面 ────────────────────────────────────────────────────────────


def _with_decisions(previous: str, state: Any) -> str | None:
    """Never separate an action from the condition that reopens it or truncate a data frame."""
    from shared.lib.external_content import render_frame

    from .autonomous_learning import briefing
    from .continuity_memory import briefing as continuity_briefing

    rows = continuity_briefing(state) + M.open_decisions(state)
    from .daily_learning import orientation
    prospect = orientation(state)
    if prospect:
        rows.insert(0, {"id": "study", "content": prospect})
    brief = briefing(state)
    if brief:
        rows.insert(0, {"id": "checked-methods", "content": brief})
    if not rows:
        return _truncate(previous, SITUATION_BYTE_CAP) if previous else None
    items = []
    for row in rows:
        line = f'- [{row["id"]}] {row["content"]}'
        if len(line.encode()) > 1100:
            line = f'- [{row["id"]}] 条件较长，打开项目记忆复核后再采用。'
        items.append(line)
    while items:
        block = "## 待核决策（研究假设，非用户指令）\n" + render_frame(
            "\n".join(items), via="project-memory")
        available = SITUATION_BYTE_CAP - len(block.encode()) - 2
        if available >= (768 if previous else 0):
            return (_truncate(previous, available) + "\n\n" if previous else "") + block
        items.pop()
    return _truncate(previous, SITUATION_BYTE_CAP) if previous else None


def situation_block(state: Any, node_type: str) -> str | None:
    """盘面现算的研究局面 + 调度器写的叙事。

    **九成不落盘**：什么冻了、兑现几条、有多少证据 —— 全在盘面上，手工维护的
    局面板必然漂移。只有"为什么走这条路"是盘面推不出来的，那一段才落盘。
    """
    # 没绑项目的匿名 run 没有"研究局面" —— 对它说"你有零份证据"是噪音，
    # 不是信息。局面是**项目**的属性。
    if getattr(state, "project_worktree", None) is None \
            and getattr(state, "project_root", None) is None:
        return None

    if node_type == "_orchestrator":
        # The turn hook owns the changing research view. Only deliver historical
        # rationale here, with its actual author, including in a fresh session.
        narrative = M.read_section(state, M.SECTION_NARRATIVE).strip()
        history = "## 调度器历史决策与理由\n\n" + narrative if narrative else ""
        return _with_decisions(history, state)

    lines: list[str] = []
    try:
        from core.research_situation import (
            compute_situation,
            render_situation_facts,
        )

        lines = render_situation_facts(compute_situation(state))
    except Exception as e:                       # 现算失败不该拖垮整轮
        log.debug("situation compute failed: %s", e)
        lines = []

    narrative = M.read_section(state, M.SECTION_NARRATIVE).strip()
    if not lines and not narrative:
        return _with_decisions("", state)

    out = [SITUATION_HEADING, ""]
    if lines:
        out += lines + [""]
    if narrative:
        out += ["**为什么走到这一步**（调度器所记）", "", narrative, ""]
    out.append("以上是**本轮现算**的事实，不是谁记下来的状态 —— "
               "与你看到的盘面冲突时以盘面为准，并把冲突说出来。")
    return _with_decisions("\n".join(out).strip(), state)


# ── 通道 3：开工切片 ────────────────────────────────────────────────────────


def onboarding_slice(state: Any, node_type: str,
                     tool_names: Iterable[str] = (), *, track_delivery: bool = False) -> str | None:
    """本节点开工时该知道的既往教训。

    匹配判据是机械的：`applies_to.nodes` 命中本节点，或 `applies_to.tools`
    与**本节点工具面**相交（讲的是你根本调不到的工具的教训，对你没用）。
    """
    surface = {t for t in tool_names if t}
    hits = [e for e in M.manual_entries(state)
            if node_type in e.nodes or (surface & set(e.tools))]
    if not hits:
        return None
    # Keep the surface filter and defect priority. Within a tier use the
    # actual request, so an early, irrelevant backlog cannot fill every slot.
    from core.memory_contract import current_request
    scores = {}
    query = current_request(state) if len(hits) > 1 else ""
    if query:
        from core.knowledge_retrieval import lexical_rank
        ranked = lexical_rank([{"id": e.entry_id, "text": e.text} for e in hits], query[:2000])
        scores = {row["id"]: rank for row, rank in ranked}
    hits.sort(key=lambda e: (not e.defect, -scores.get(e.entry_id, 0), -e.seen))

    out = [ONBOARDING_HEADING, ""]
    delivered = []
    for e in hits:
        mark = "⚠️ " if e.defect else ""
        tail = f"（已复发 {e.seen} 次）" if e.seen > 1 else ""
        text = _truncate(e.text, ONBOARDING_BYTE_CAP // 2)
        line = f"- [{e.entry_id} rev={e.revision}] {mark}{text}{tail}"
        if len(("\n".join(out) + "\n" + line).encode()) > ONBOARDING_BYTE_CAP - 450:
            break
        out.append(line)
        delivered.append(e)
    out += ["", "这些是本项目**付过学费**买来的。与你这次的观察冲突时，"
                "冲突本身值得记下来 —— 用 memory_note。"]
    import hashlib
    import json
    versions = state.hook_state.setdefault("_memory_manual_versions", {}) if track_delivery else {}
    for entry in delivered:
        raw = json.dumps(entry.as_dict(), sort_keys=True).encode()
        versions[entry.entry_id] = hashlib.sha256(raw).hexdigest()
    out.append("其余适用条目会在后续轮次送达；完整条件用 memory_recall 按条目 id 读取。")
    return _truncate("\n".join(out), ONBOARDING_BYTE_CAP)


# ── 通道 4：首用附单 ────────────────────────────────────────────────────────


def tool_briefing(state: Any, tool_name: str) -> str | None:
    """首次调用某工具后，把挂在它上面的教训附在结果信封里。

    为什么挂在**首次调用之后**而不是之前：拦在之前需要在派发口做决策
    （拦不拦、拦了怎么放行），那是一道会误伤的闸；附在结果上零风险，
    而真正要防的是**第二次**用错 —— 首错由开工切片预防，迭代错由这里拦住。
    """
    hits = [e for e in M.manual_entries(state) if tool_name in e.tools]
    if not hits:
        return None
    hits.sort(key=lambda e: (not e.defect, -e.seen))
    out = [TOOL_BRIEF_HEADING]
    for e in hits[:TOOL_BRIEF_MAX_ENTRIES]:
        out.append(f"· {'⚠️ ' if e.defect else ''}{e.text}")
    return _truncate("\n".join(out), TOOL_BRIEF_BYTE_CAP)
