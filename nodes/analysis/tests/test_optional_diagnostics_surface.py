from core.loader import load_harness
from core import tool_registry


def test_analysis_has_one_optional_diagnostic_entry_without_freeze_or_end_review():
    harness = load_harness("analysis")
    tools = {tool.name: tool for tool in tool_registry.list_tools_for_node("analysis", harness.tools)}
    assert "freeze_artifact" in tools
    checks = tools["validate_analysis_outputs"].parameters_schema["properties"]["checks"]["items"]["enum"]
    assert {"threshold_grounding", "definition_fidelity", "comparison_protocol_complete"} <= set(checks)
    assert "analysis_auto_validation" not in harness.loop_hooks

    # Old pending calls can still run by name. New model turns see the named checks above.
    legacy = [name for name in harness.tools if name.startswith("audit_")]
    assert "audit_threshold_grounding" in legacy
    assert all(name not in tools and tool_registry.get_tool(name) is not None for name in legacy)
