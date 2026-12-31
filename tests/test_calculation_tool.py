"""Exact arithmetic does not grant a filesystem, an interpreter or a scientific verdict."""

from decimal import ROUND_DOWN, Decimal, localcontext
from fractions import Fraction

import pytest

from core import tool_catalog
from core.bootstrap import bootstrap
from core.loader import list_harnesses, load_harness
from core.state import State
from core.tool_registry import (
    execute,
    get_tool,
    is_read_only,
    list_tools_for_node,
    to_openai_schema,
)
from shared.lib.arithmetic import decimal_value, exact_value, rounded_value


@pytest.fixture
def state(tmp_path):
    bootstrap()
    return State.new("analysis", tmp_path / "runs")


def test_calculator_only_in_the_four_authorized_tool_sets(state):
    owners = {"analysis", "experiment", "writing", "_reviewer"}
    mounted = set()
    for node in list_harnesses():
        harness = load_harness(node)
        authorized = list_tools_for_node(node, harness.tools)
        if node not in owners:
            assert "calculate" not in harness.tools
            assert not list_tools_for_node(node, ["calculate"])
        schemas = [to_openai_schema(tool) for tool in authorized]
        if any(
            t["function"]["name"] == "calculate"
            for t in tool_catalog.project(harness, state, schemas)
        ):
            mounted.add(node)
    assert mounted == owners
    definition = get_tool("calculate")
    assert definition.workspace_access == "none" and is_read_only("calculate")
    assert set(definition.parameters_schema["properties"]) == {"expression", "decimal_places"}


@pytest.mark.asyncio
@pytest.mark.parametrize("node", ["analysis", "experiment", "writing", "_reviewer"])
async def test_research_totals_are_reported_with_the_actual_denominator(state, node):
    from core.side_effect_contract import declare_read_only

    state.node_type = node
    declare_read_only(state, "Read only")
    expression = "38603 / (183 + 199 + 110 + 67 + 247)"
    receipt = await execute("calculate", state, expression=expression)
    assert receipt == {
        "status": "success",
        "expression": expression,
        "exact": "38603/806",
        "rounded": "47.89",
        "decimal_places": 2,
        "rounding": "half_even",
    }
    checkpoint = await execute("calculate", state, expression="5 × 480", decimal_places=0)
    assert checkpoint["exact"] == checkpoint["rounded"] == "2400"
    # A different choice of denominator is also computable. No result certifies it.
    alternate = await execute("calculate", state, expression="38603/(5*10)")
    assert alternate["rounded"] == "772.06" and "verified" not in alternate


@pytest.mark.asyncio
async def test_direct_dispatch_respects_scope_and_recovers_from_invalid_input(state):
    state.node_type = "_curator"
    denied = await execute("calculate", state, expression="2+3")
    assert denied["code"] == "node_not_allowed" and "exact" not in denied
    state.node_type = "_reviewer"
    for expression in ("1 / (2-2)", "open('ledger.csv')", "38,603 / 806", "1/0", 1):
        result = await execute("calculate", state, expression=expression)
        assert result["status"] == "error" and "rounded" not in result
    corrected = await execute("calculate", state, expression="204/(204+102)*100", decimal_places=1)
    assert corrected["exact"] == "200/3" and corrected["rounded"] == "66.7"


@pytest.mark.parametrize(
    "expression, exact, places, expected",
    [
        ("0.1+0.2", "3/10", 4, "0.3000"),
        ("1.005", "201/200", 2, "1.00"),
        ("−1.015", "-203/200", 2, "-1.02"),
        ("-0.005", "-1/200", 2, "0.00"),
        ("1.5", "3/2", 0, "2"),
        ("-2.5", "-5/2", 0, "-2"),
        ("7 ⋅ 2 + 6 ÷ 3", "16", 0, "16"),
        ("1e-3 * +2.5E2", "1/4", 2, "0.25"),
        ("(-3 + 4) / .3", "10/3", 18, "3.333333333333333333"),
        ("9007199254740993.5 - 9007199254740993", "1/2", 1, "0.5"),
        ("1/3*3-1", "0", 2, "0.00"),
    ],
)
def test_round_once_including_midpoints_and_exact_decimal_tokens(
    expression, exact, places, expected
):
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 2, ROUND_DOWN
        value = exact_value(expression)
        assert str(value) == exact and rounded_value(value, places) == expected


def test_manuscript_path_retains_the_printed_decimal_context():
    with localcontext() as ctx:
        ctx.prec = 50
        assert decimal_value("1/3") == Decimal(1) / Decimal(3)
        assert decimal_value("9.99e-120 * 1e120") == Decimal("9.99")
        assert str(decimal_value("3.00 + 0.1")) == "3.10"


@pytest.mark.parametrize(
    "expression",
    [
        "True",
        "(1,2)",
        "2**8",
        "1 // 2",
        "2^3",
        "1_000",
        "nan",
        "1+2 # partial",
        "1e999999",
        "1e-100",
        "1" * 31,
        "1 " * 260,
        "+".join(["1"] * 14),
        "1e99*1e99*1e99*1e99*1e99",
        "2 + (3",
        "1 + x",
        "1/2 = 0.5",
        "1/3%",
    ],
)
def test_ambiguous_unsupported_or_unbounded_operations_do_not_run(expression):
    with pytest.raises((SyntaxError, ValueError)):
        exact_value(expression)


@pytest.mark.parametrize("places", [True, -1, 19, 2.0, "2", None])
def test_decimal_places_are_bounded_integers(places):
    with pytest.raises(ValueError):
        rounded_value(Fraction(1, 3), places)
