"""Plan-mode seed: one tool-free base-LLM draft before the agent revises it."""
from __future__ import annotations

import logging
from typing import Any

from core.llm import LLMClient, LLMMessage
from core.state import State

from .artifact_staging import stage_draft_content

log = logging.getLogger("analysis.seed_research_plan")

SEED_ARTIFACT_TYPE = "seed_research_plan"
SEED_STATE_KEY = "_seed_research_plan"
SEED_ATTEMPTED_KEY = "_seed_research_plan_attempted"

_SEED_SYSTEM = (
    "你是材料/计算方向的科研人员，撰写一份正式、可执行的 research_plan（方案书）。"
    "只输出 Markdown 正文：科学问题、方法与工作流、收敛与判据、资源估计、风险与局限。"
    "参数不确定处标明待验证；不要反问；不要调用工具。\n\n"
    "文风要求：正式书面方案书，既不要口语聊天，也不要大模型那套空话或电报体。\n"
    "- 使用完整书面句，保留人类写作常见的适度冗余与铺垫（说明背景、限定范围、解释为何如此），"
    "不要写成关键词堆叠或口令式短句串。\n"
    "- 不要口语化（少用“先干这个/搞定/别纠结/说白了”等）。\n"
    "- 禁止空泛套话：赋能、闭环、抓手、可落地、打通、端到端、体系化、系统性梳理、"
    "完整闭环、核心抓手、真正需要的是、信息量很低、不是显然的、本计划旨在赋能。\n"
    "- 少用口号式加粗；不要用“**一句话**/**必须先说清**”这类表演性小标题开场。\n"
    "- 内容仍须具体可执行：步骤、判据、失败处理要写清楚，但用完整陈述句展开，而非过度简写。\n"
    "- 标题与结构服务于内容，不要堆叠花哨符号体系。"
)


def prompt_from_node_inputs(node_inputs: dict[str, Any] | None) -> str:
    """Best-effort user ask from analysis node_inputs."""
    inputs = node_inputs or {}
    for key in ("user_prompt", "research_question"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    goal = inputs.get("research_goal")
    if isinstance(goal, dict):
        goals = goal.get("goals")
        if isinstance(goals, list):
            parts = [str(item).strip() for item in goals if str(item).strip()]
            if parts:
                return "\n".join(parts)
        title = goal.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
    task = inputs.get("task")
    if isinstance(task, str) and task.strip():
        return task.strip()
    return ""


def _strip_fence(text: str) -> str:
    body = (text or "").strip()
    if not body.startswith("```"):
        return body
    lines = body.splitlines()
    if len(lines) >= 2 and lines[0].startswith("```"):
        lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return body


def seed_briefing_message(result: dict[str, Any] | None) -> str | None:
    """System briefing telling the agent how to use / revise the seed."""
    if not isinstance(result, dict):
        return None
    status = str(result.get("status") or "")
    if status == "ready":
        path = result.get("staged_file") or ""
        return (
            "[plan seed draft] 底座已直出种子稿，路径 "
            f"{path!r}。默认在此稿上修订后 save research_plan；仅硬伤才整篇重开。\n"
            "审改目标：正式方案书书面语；去 AI 套话，但避免电报式过度简写。\n"
            "- 禁止口语化；用完整书面句写背景、步骤、判据与风险，保留适度冗余与说明。\n"
            "- 不要把段落压成口令清单；人类书面语通常比模型简写更有铺垫与复述。\n"
            "- 删除空泛套话（赋能/闭环/抓手/可落地/端到端/不是显然的/真正需要的是/"
            "信息量很低/表演性“一句话”小标题等）。\n"
            "- 少用口号式加粗；内容具体可执行。\n"
            "- 先 read_file 读种子，再 stage/save；plan-only 时不要去搜文献或本机试算。"
        )
    if status == "skipped":
        reason = result.get("reason") or "skipped"
        return f"[plan seed draft] Seed generation skipped ({reason}). Proceed normally."
    if status == "error":
        err = result.get("error") or "unknown error"
        return (
            f"[plan seed draft] Seed generation failed ({err}). "
            "Proceed without a seed; author research_plan as usual."
        )
    return None


def _await_coro_from_sync(coro: Any) -> Any:
    """Run async seed from sync briefing without nesting the running loop."""
    import asyncio
    import concurrent.futures

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def plan_seed_messages_for_round(ctx: Any, resolution: dict[str, Any]) -> list[LLMMessage]:
    """Explicit mode=plan turn-1: seed then return revise briefing messages.

    Inferred greenfield plan (declared is None) does not seed — writing→analysis
    adjudication must not trigger a side-channel LLMClient.chat.
    """
    from nodes.analysis.tools.analysis_mode import MODE_PLAN

    if resolution.get("declared") != MODE_PLAN:
        return []
    if int(getattr(ctx, "turn", 1) or 1) != 1:
        return []

    max_out = int(getattr(ctx.harness, "max_output_tokens", 8192) or 8192)
    temperature = float(getattr(ctx.harness, "temperature", 0.4) or 0.4)
    result = _await_coro_from_sync(
        ensure_seed_research_plan(
            ctx.state,
            mode=MODE_PLAN,
            turn=int(ctx.turn),
            temperature=temperature,
            max_tokens=min(max_out, 8192),
        )
    )
    text = seed_briefing_message(result)
    if not text:
        return []
    return [LLMMessage(role="system", content=text)]


async def ensure_seed_research_plan(
    state: State,
    *,
    mode: str | None,
    turn: int = 1,
    llm: LLMClient | None = None,
    temperature: float = 0.4,
    max_tokens: int = 8192,
) -> dict[str, Any]:
    """Generate and stage a seed research_plan once for plan-mode turn 1.

    Failures are recorded and do not raise — the agent loop continues.
    """
    cached = state.hook_state.get(SEED_STATE_KEY)
    if isinstance(cached, dict) and cached.get("status"):
        return cached
    if state.hook_state.get(SEED_ATTEMPTED_KEY):
        result = {"status": "skipped", "reason": "already_attempted"}
        state.hook_state[SEED_STATE_KEY] = result
        return result

    if int(turn) != 1:
        result = {"status": "skipped", "reason": f"turn={turn}"}
        state.hook_state[SEED_STATE_KEY] = result
        state.hook_state[SEED_ATTEMPTED_KEY] = True
        return result

    if str(mode or "").strip().lower() != "plan":
        result = {"status": "skipped", "reason": f"mode={mode!r}"}
        state.hook_state[SEED_STATE_KEY] = result
        state.hook_state[SEED_ATTEMPTED_KEY] = True
        return result

    try:
        if state.list_artifacts("research_plan"):
            result = {"status": "skipped", "reason": "research_plan_exists"}
            state.hook_state[SEED_STATE_KEY] = result
            state.hook_state[SEED_ATTEMPTED_KEY] = True
            return result
    except Exception as exc:  # noqa: BLE001 — seed must never block the loop
        log.warning("seed: list_artifacts failed: %s", exc)

    node_inputs = state.hook_state.get("node_inputs") or {}
    if not isinstance(node_inputs, dict):
        node_inputs = {}
    prompt = prompt_from_node_inputs(node_inputs)
    if not prompt:
        result = {"status": "skipped", "reason": "empty_prompt"}
        state.hook_state[SEED_STATE_KEY] = result
        state.hook_state[SEED_ATTEMPTED_KEY] = True
        return result

    state.hook_state[SEED_ATTEMPTED_KEY] = True

    # LLMClient.chat is @cancellable and run(state=None) assigns
    # execution.owner_state = None. Writing→analysis tests (and any caller that
    # reads current_state() inside a mocked chat) then see a wiped owner. Keep
    # the surrounding execution's owner across this side-channel call.
    from core.cancellation import _CURRENT

    execution = _CURRENT.get()
    prior_owner = execution.owner_state if execution is not None else None
    try:
        client = llm or LLMClient()
        try:
            response = await client.chat(
                [
                    LLMMessage(role="system", content=_SEED_SYSTEM),
                    LLMMessage(role="user", content=prompt),
                ],
                tools=None,
                max_tokens=max(1024, int(max_tokens)),
                temperature=float(temperature),
            )
            content = _strip_fence(getattr(response, "content", "") or "")
            if not content:
                result = {
                    "status": "error",
                    "error": "empty_llm_content",
                    "prompt_chars": len(prompt),
                }
                state.hook_state[SEED_STATE_KEY] = result
                state.append_transcript(
                    "plan_seed_draft",
                    status="error",
                    error="empty_llm_content",
                )
                return result
            staged = stage_draft_content(state, SEED_ARTIFACT_TYPE, content)
            result = {
                "status": "ready",
                "staged_file": staged,
                "chars": len(content),
                "prompt_chars": len(prompt),
                "model": getattr(client, "model", None),
            }
            state.hook_state[SEED_STATE_KEY] = result
            state.append_transcript(
                "plan_seed_draft",
                status="ready",
                staged_file=staged,
                chars=len(content),
            )
            log.info("plan seed draft ready (%d chars) → %s", len(content), staged)
            return result
        except Exception as exc:  # noqa: BLE001
            result = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "prompt_chars": len(prompt),
            }
            state.hook_state[SEED_STATE_KEY] = result
            try:
                state.append_transcript(
                    "plan_seed_draft",
                    status="error",
                    error=result["error"],
                )
            except Exception:  # noqa: BLE001
                pass
            log.warning("plan seed draft failed: %s", exc)
            return result
    finally:
        if execution is not None and prior_owner is not None:
            execution.owner_state = prior_owner
