"""Postprocess-specific Agent Loop reliability hooks."""

from __future__ import annotations

import json
import re
from typing import Any

from core.llm import LLMMessage
from core.loop_hooks import HookContext, LoopHook, register_loop_hook

# Node-specific string matching must not terminate a research workflow. Core
# owns runtime limits and execution failures; quality observations stay on figures.


# ── 入站请求 id briefing（v2.1 P5）────────────────────────────────────────

_REQUEST_BRIEFING_KEY = "_visual_request_ids_shown"


#: genre 识别词表（AutoFigure 移植，补丁 6 定案：与消费者同文件的常量，
#: 不放配置文件 —— 词表极少变，识别代码就在这下面的 briefing 里）。
_GENRE_SURVEY = ("综述", "分类体系", "演进", "taxonomy", "survey", "overview", "timeline")
_GENRE_TEXTBOOK = ("科普", "教程", "教学", "博客", "tutorial", "blog", "textbook", "primer")

#: 轨道 → 人读标签（briefing 展示用；判定逻辑在 contracts.route_track）。
_TRACK_LABEL = {
    "svg": "SVG 轨（declare → 手写 SVG → render_illustration 试渲染/铸造）",
    "compiled": "编译轨（schematic 合同即渲染源，框架排版）",
    "matplotlib": "数据轨（matplotlib，对象模型对账）",
}


def _genre_of(*texts: str) -> str:
    """从 intent/style_intent 机械识别内容文体：survey / textbook / paper（默认）。

    只调引导策略（skill 推哪套模板话术），不动任何算法参数。
    """
    text = " ".join(t for t in texts if t).lower()
    if any(token in text for token in _GENRE_SURVEY):
        return "survey"
    if any(token in text for token in _GENRE_TEXTBOOK):
        return "textbook"
    return "paper"


def _visual_request_briefing(ctx) -> list | None:
    """开局把**本次要处理的 request_id** 摆到节点面前。

    render_figure 用 `request_id` 把记录对回调用方的请求，而这个 id 是
    `request.get("request_id") or slug(intent)` —— 调用方没显式传时由 intent
    slug 而来，是一个节点**在输入里看不到的字符串**。

    P5 实测：节点连猜 8 次（'visual_requests[0]' / '0' / 'request_0' / '' /
    '[0]' / 'lj_cooling_comparison' …）全部对不上，40 轮烧完。它不是笨 ——
    要求别人引用一个它无从枚举的标识符，本来就只能靠猜。

    id 是每次调用才产生的运行时事实，写不进静态契约 —— 修在开局注入。

    AutoFigure 移植（2026-10-15）加三件事：每条请求**预路由**（轨道预判，
    锁定在 declare；agent 改不掉）、同批复 **request_id 去重**警示、
    **政策空绑**显式提示（未绑定 → exploration 草稿级，交付如实披露）。
    """
    from core.llm import LLMMessage

    state = ctx.state
    if state.hook_state.get(_REQUEST_BRIEFING_KEY):
        return None

    node_inputs = state.hook_state.get("node_inputs")
    if not isinstance(node_inputs, dict):
        return None
    raw = node_inputs.get("visual_requests")
    if raw is None:
        raw = node_inputs.get("figure_requests")
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        return None

    from nodes.postprocess.contracts import caller_policy, normalize_request, route_track

    rows: list[str] = []
    id_counts: dict[str, int] = {}
    unbound: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            normalized = normalize_request(item)
        except Exception:
            continue
        try:
            policy = caller_policy(item)
        except Exception:  # noqa: BLE001 —— 政策写坏了由 declare 那边报，这里只列
            policy = {}
        try:
            track = route_track(item)
        except Exception:  # noqa: BLE001 —— 词表错误会在 normalize/declare 报
            track = "?"
        genre = _genre_of(normalized["normalized_intent"], str(item.get("style_intent") or ""))
        request_id = normalized["request_id"]
        id_counts[request_id] = id_counts.get(request_id, 0) + 1
        bound = ", ".join(
            f"{key}={value}"
            for key, value in (
                ("asset_kind", policy.get("asset_kind") or normalized["asset_kind"]),
                ("track", _TRACK_LABEL.get(track, track)),
                ("genre", genre),
                ("width", policy.get("medium") or f"by purpose={normalized['purpose']}"),
                ("text_language", policy.get("text_language")),
                ("min_font_pt", policy.get("min_font_pt")),
                ("forbid_text", policy.get("forbid_text") or None),
            )
            if value
        )
        if not any(policy.get(key) for key in ("medium", "text_language", "min_font_pt")):
            unbound.append(request_id)
        rows.append(
            f"  - `{normalized['request_id']}` — {normalized['normalized_intent'][:120]}"
            f"（{bound}）"
        )
    if not rows:
        return None

    state.hook_state[_REQUEST_BRIEFING_KEY] = True
    sections = [
        "🎯 **本次调用的 visual request（render_figure 要引用的 request_id）**：",
        *rows,
        "",
        "括号列出请求偏好与推荐图型。track/家族是建议；可采用 Python、SVG 或结构编译。",
        "字体、语言、配色、图例与印刷尺寸问题随作品记录为 findings，不阻止保存或交付。",
        "declare_figure_contract 是可选的计划与编译源。render_figure / render_illustration 保存真实图稿。",
        "资源预算由 runtime 统一管理；暂停由 Core 恢复原调用，无需逐字重发参数。",
    ]
    duplicates = sorted(rid for rid, n in id_counts.items() if n > 1)
    if duplicates:
        sections.append(
            "⚠️ **同批复 request_id 撞车**：" + ", ".join(f"`{rid}`" for rid in duplicates)
            + " 各出现多次 —— 记录无法对回到唯一请求。请调用方给每条显式、互不相同的 "
            "request_id 重发；不要自己改名凑合（那是平行身份）。"
        )
    if unbound:
        sections.append(
            "⚠️ **政策空绑**：" + ", ".join(f"`{rid}`" for rid in unbound)
            + " 未指定 width / text_language / min_font_pt，按内容选合适默认值并披露假设；不要求重发。"
        )
    return [LLMMessage(role="system", content="\n".join(sections))]


register_loop_hook(
    LoopHook(
        name="visual_request_briefing",
        description="开局列出本次 visual_requests 的 request_id 与 intent，避免节点靠猜。",
        on_turn_start=_visual_request_briefing,
    )
)
