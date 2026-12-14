"""Curator scan dispatch and argument validation."""
import pytest


@pytest.mark.asyncio
async def test_curator_scan_unknown_type_returns_list(tmp_path):
    from core.bootstrap import bootstrap
    bootstrap()
    from core.tool_registry import execute as execute_tool
    from core.state import State
    state = State.new(node_type="_curator", base_dir=tmp_path,
                      project_id="p_scan")
    res = await execute_tool("curator_scan", state, scan_type="bogus_type")
    # 契约归 schema：scan_type 的 enum 在 parameters_schema，派发口核一次并把
    # 合法值写进报错；工具体内不再手写 available_scan_types。
    assert res["status"] == "error"
    assert res["parameter_violations"]
    assert "stale_dead_end" in res["error"]


@pytest.mark.asyncio
async def test_curator_scan_mode3_requires_target(tmp_path):
    from core.bootstrap import bootstrap
    bootstrap()
    from core.tool_registry import execute as execute_tool
    from core.state import State
    state = State.new(node_type="_curator", base_dir=tmp_path,
                      project_id="p_scan")
    res = await execute_tool("curator_scan", state, scan_type="mode3")
    assert res["status"] == "error"
    assert "target_entity" in res["error"]


@pytest.mark.asyncio
async def test_curator_scan_dispatches_stale_dead_end(tmp_path):
    """走通 stale_dead_end 路径（空 KB）应返 success + 空列表。"""
    from core.bootstrap import bootstrap
    bootstrap()
    from core.tool_registry import execute as execute_tool
    from core.state import State
    state = State.new(node_type="_curator", base_dir=tmp_path,
                      project_id="p_scan")
    res = await execute_tool("curator_scan", state,
                             scan_type="stale_dead_end", days=30)
    assert res["status"] == "success"
