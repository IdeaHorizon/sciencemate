"""Analysis nodes may inspect a registered trajectory. Only the host can register or retire it."""

import sqlite3

from core.research_assets import discover_assets, reuse_trajectory
from core.tool_registry import ToolDefinition, register_tool
from shared.lib.external_content import frame_payload


async def asset_reuse(
    state, operation, asset_id=None, purpose=None, protocol=None, cursor="", offset=0, **_
):
    try:
        if operation == "discover":
            result = discover_assets(state, after=cursor)
        elif operation == "reuse":
            result = reuse_trajectory(state, asset_id, protocol, purpose, offset=offset)
            state.append_transcript(
                "asset_reuse_checked",
                decision=result["decision"],
                reason=result.get("reason"),
                source=result.get("source"),
            )
        else:
            return {"status": "error", "reason": "unknown_operation"}
        return frame_payload({"status": "success", **result}, via="artifact")
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error):
        return {"status": "error", "reason": "asset_catalog_unavailable"}


_HASH = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
_GRID = {name: {"type": "integer"} for name in ("start", "stop", "step")}
_GRID.update(unit={"type": "string"}, gaps={"type": "array", "items": {"type": "integer"}})
_PROTOCOL = {
    "inputs": {"type": "array", "items": _HASH},
    "code": _HASH,
    "environment": _HASH,
    "parameters": _HASH,
    "seed": {"type": "string"},
    "grid": {
        "type": "object",
        "properties": _GRID,
        "required": ["start", "stop", "step", "unit"],
        "additionalProperties": False,
    },
    "variables": {"type": "array", "items": {"type": "string"}},
    "analysis": {"type": "string", "enum": ["mean"]},
}

register_tool(
    ToolDefinition(
        name="asset_reuse",
        # A read under the current grant must be checked again on every call.
        replayable_read=lambda args: args.get("operation") in ("discover", "reuse"),
        description=(
            "discover 分页查询当前工作区的已登记冻结轨迹，next_cursor 用作下一页 cursor。"
            "候选不代表可用。按目标任务独立核对并提交完整 protocol、"
            "asset_id 和 purpose 调用 reuse。"
            "exact 要求协议一致，reanalysis 可选子网格和变量。仅支持数值 CSV 与均值。"
            "rows 每页至多 64 行，next_offset 续读，每次核验原件和依赖，均值覆盖全部选中行。"
            "decision=recompute 时不可复用。旧轨迹永不算独立重复。"
        ),
        parameters_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["operation"],
            "properties": {
                "operation": {"type": "string", "enum": ["discover", "reuse"]},
                "purpose": {"type": "string", "enum": ["exact", "reanalysis", "replicate"]},
                "asset_id": _HASH,
                "cursor": _HASH,
                "offset": {"type": "integer", "minimum": 0},
                "protocol": {
                    "type": "object",
                    "properties": _PROTOCOL,
                    "required": list(_PROTOCOL),
                    "additionalProperties": False,
                },
            },
        },
    ),
    asset_reuse,
)
