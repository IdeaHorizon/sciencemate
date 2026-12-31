"""A pure four-operation calculator for project work and independent checks."""

from __future__ import annotations

from core.naming import canonical_node_type
from core.tool_registry import ToolDefinition, register_tool
from shared.lib.arithmetic import MAX_EXPRESSION, MAX_PLACES, exact_value, rounded_value

_NODES = ["analysis", "experiment", "writing", "_reviewer"]


async def calculate(state, expression: str, decimal_places: int = 2, **_) -> dict:
    if canonical_node_type(state.node_type) not in _NODES:
        return {
            "status": "error",
            "code": "node_not_allowed",
            "error": "本节点未授权使用 calculate。",
        }
    try:
        value = exact_value(expression)
        rounded = rounded_value(value, decimal_places)
    except (SyntaxError, ValueError, ZeroDivisionError):
        return {
            "status": "error",
            "code": "invalid_calculation",
            "error": "请用简短的十进制四则算式，去掉千位逗号和单位，检查括号和零除。"
            "每段数字至多 30 位，科学计数指数至多两位，decimal_places 须为 0–18 的整数。",
        }
    return {
        "status": "success",
        "expression": expression,
        "exact": str(value),
        "rounded": rounded,
        "decimal_places": decimal_places,
        "rounding": "half_even",
    }


register_tool(
    ToolDefinition(
        name="calculate",
        description=(
            "核算数值、分母、比例或预算。输入十进制常量、括号和 + - * /，不用千位逗号或单位。"
            "exact 为精确整数或分数，rounded 为指定小数位的结果，恰好中点取偶。"
            "仅计算给定算式，数据来源、统计口径及单位须另核。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "expression": {"type": "string", "minLength": 1, "maxLength": MAX_EXPRESSION},
                "decimal_places": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_PLACES,
                    "default": 2,
                },
            },
            "required": ["expression"],
            "additionalProperties": False,
        },
        allowed_node_types=_NODES,
        replayable_read=True,
        workspace_access="none",
    ),
    calculate,
)
