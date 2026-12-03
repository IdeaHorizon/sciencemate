"""Read retained public execution facts for an actual visible producer.

Run history locates siblings or published producers in this Git Project.
Private messages, reasoning and input contents do not cross the boundary.
"""
from __future__ import annotations

import json
import asyncio
from typing import Any

from core.state import State
from core.tool_registry import ToolDefinition, register_tool


async def _read_producer_transcript(
    state: State,
    producer_run_id: str,
    event_filter: list[str] | str | None = None,
    limit: int = 200,
    **_: Any,
) -> dict:
    """读 producer 子 run 的 transcript。

    event_filter:
      - None 或 'all': 返所有 event
      - list of str (e.g. ['tool_call_start', 'llm_call_end']): 仅返这些 event type
    limit: 最多返多少条 event（保护 context）。
    """
    # producer_run_id 的必填与非空由 parameters_schema 声明，派发口核一次。
    from core.run_history import producer_run_dir
    producer_root = await asyncio.to_thread(producer_run_dir, state, producer_run_id)
    producer_path = producer_root / 'transcript.jsonl' if producer_root else None
    if (producer_path is None or not producer_path.is_file()
            or not producer_path.resolve().is_relative_to(producer_root.resolve())):
        return {
            "status": "unavailable", "producer_run_id": producer_run_id,
            "reason": "No retained execution trace for this visible producer is accessible in this Project.",
            "note": "Existing source records remain usable with this missing evidence disclosed; no re-execution or parameter resubmission is required.",
        }

    events: list[dict] = []
    for line in await asyncio.to_thread(lambda: producer_path.read_text(encoding='utf-8').splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        # A published artifact grants scientific execution provenance, not the
        # original Session's messages, reasoning, credentials or input contents.
        event = e.get('event')
        if event not in {'run_start', 'run_end', 'tool_call', 'tool_result',
                         'loop_finished', 'loop_cancelled_at_chokepoint'}:
            continue
        public = {key: e[key] for key in ('event', 'at', 'node_type', 'name', 'status',
            'runtime_build', 'turn', 'failure_category', 'failure_subcategory') if key in e}
        if event == 'tool_result':
            value = e.get('content')
            try:
                value = json.loads(value) if isinstance(value, str) else value
            except ValueError:
                value = None
            if isinstance(value, dict):
                public['result'] = {key: value[key] for key in ('status', 'returncode', 'error_code') if key in value}
        events.append(public)

    total = len(events)

    # 过滤
    if event_filter and event_filter != "all":
        if isinstance(event_filter, str):
            event_filter = [event_filter]
        events = [e for e in events if e.get("event") in event_filter]
    n_filtered = len(events)

    # 截断
    truncated = False
    if len(events) > limit:
        events = events[-limit:]   # 取最近的 N 条
        truncated = True

    return {
        "status": "success",
        "producer_run_id": producer_run_id,
        "n_events_total": total,
        "n_events_filtered": n_filtered,
        "n_events_returned": len(events),
        "truncated": truncated,
        "events": events,
        "scope": "public_execution_facts",
        "scientific_approval_implied": False,
    }


register_tool(
    ToolDefinition(
        name="read_producer_transcript",
        # 纯读：结果可用同样参数重调取回。重复调用紧凑化与压缩器都扫这个
        # 声明（core/tool_call_cache.cacheable_tools），不再各写一份名单。
        replayable_read=True,
        description=(
            "读取可见产物原 producer 的公开执行事实，可跨同一 Project 的 Session；"
            "原对话、私有推理和输入正文不在返回中。缺失日志如实返回 unavailable，"
            "不要求重新运行或搬运原参数。\n\n"
            "**Use when**（_reviewer 节点）：\n"
            "  - 需核对 producer 实际调用了哪些工具、如何结束\n"
            "  - 想确认 producer 是否调过某个 tool / 是否被某个 tool 错误干扰\n"
            "\n"
            "**Do NOT use when**：\n"
            "  - 默认审稿（黑盒 review 通常更接近真实 peer review）\n"
            "  - 想看 artifact 内容 → 用 read_artifact / read_external_artifact\n\n"
            "**事件类型常用值**: run_start / run_end / tool_call / tool_result\n\n"
            "**参数**：\n"
            "  - producer_run_id：producer 子 run 的 id（从 decision package 拿）\n"
            "  - event_filter：None=所有；'all'=所有；list=指定 event types\n"
            "  - limit：最多返多少条（默认 200，超出取最近的）"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "producer_run_id": {"type": "string", "minLength": 1,
                                       "description": "producer 子 run 的 id"},
                "event_filter": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "null"},
                    ],
                    "description": "None / 'all' / list of event types",
                },
                "limit": {"type": "integer", "default": 200,
                            "minimum": 1, "maximum": 5000},
            },
            "required": ["producer_run_id"],
        },
        risk_level="low",
    ),
    _read_producer_transcript,
)
