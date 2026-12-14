"""Read historical receipts without re-entering effectful tools."""
from core.context_view import get
from core.tool_registry import ToolDefinition, register_tool


async def read_tool_result(state, result_ref: str, offset: int = 0, limit: int = 16000,
                           field: str | None = None, record_offset: int | None = None,
                           find: str | None = None, retain: bool = False, **_):
    from core.structured_results import read_records
    from core.tool_result_view import MAX_PAGE_BYTES

    try:
        if record_offset is not None:
            if field is not None or offset or find is not None or retain or limit != 16000:
                raise ValueError("Use record_offset alone with result_ref for record pages")
            return read_records(get(state), result_ref, record_offset, MAX_PAGE_BYTES)
        if retain:
            limit = min(limit, 800)
        return get(state).read_result(result_ref, offset=offset, limit=limit, field=field, find=find)
    except ValueError as exc:
        return dict(status="error", error=str(exc))


register_tool(
    ToolDefinition(
        name="read_tool_result",
        description=(
            "凭上下文压缩提示中的 result_ref 只读取回本 run 的历史工具回执，"
            "包括失败结果；不会重新执行原工具或提交作业。"
            "引用绑定原始记录的位置及摘要，worker 重启后仍有效。"
            "收到 result_page 时，用其中的 result_ref、field 和 next_offset 续读。"
            "field 可用字段名或 JSON Pointer 如 /papers/2、/returned_assessment/direction_choice。"
            "offset/limit 按字符分页。find 从 offset 起查找原文字串，retain=true 优先保留该短摘录（至多800字符）。"
            "record_page 的 rows 按 columns 排列，首列是从零开始的原记录序号。"
            "用 result_ref 和 record_offset=next_record_offset 续读，oversized_field 单独用 field 读。"
            "source_next_offset 仅用于原工具。核实关键数字和结论时请回读原文。"
            "历史回执不是当前状态；要知道作业现在怎样，仍需 remote_job status/wait。"
        ),
        replayable_read=True,
        parameters_schema=dict(
            type="object", additionalProperties=False,
            properties=dict(
                result_ref=dict(type="string"),
                field=dict(type=["string", "null"], minLength=1, maxLength=160),
                offset=dict(type="integer", minimum=0, default=0),
                record_offset=dict(type="integer", minimum=0),
                find=dict(type="string", minLength=1, maxLength=160),
                retain=dict(type="boolean", default=False),
                limit=dict(type="integer", minimum=1, maximum=16000, default=16000),
            ),
            required=["result_ref"],
        ),
    ),
    read_tool_result,
)
