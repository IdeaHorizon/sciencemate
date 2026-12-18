from dataclasses import replace

import pytest

from core.learning_policy import Family, Pair, Target, screen
from core.research_learning import digest

F = Family("p", "observation", "v4", "short", "all", "empty")
A = Target("a", "A", "abc", digest("a"), 1)
B = Target("b", "B", "def", digest("b"), 1)
C = Target("c", "C", "ghi", digest("c"), 2)


def evaluate(lhs, rhs, target=C):
    return screen(F, target, roster=[lhs.target, rhs.target], pairs=[rhs, lhs])


a = Pair(A, "refute", 0.9, 0.1)
b = Pair(B, "support", 0.1, 0.2)


def test_stability():
    stable = evaluate(a, b)
    assert stable["offer"] and stable == evaluate(b, a)
    assert stable["mean_delta"] < 0
    adverse = evaluate(a, replace(b, policy=0))
    assert adverse["mean_delta"] < 0 and not adverse["offer"]
    assert stable["evidence"] != adverse["evidence"]
    assert not evaluate(a, replace(b, policy=0.1))["offer"]


def test_exclusions():
    for attr in ("domain", "source", "lineage"):
        result = evaluate(a, b, replace(C, **{attr: getattr(A, attr)}))
        assert result["excluded"] == 1 and not result["offer"]
        duplicate = replace(a, target=replace(A, **{attr: getattr(B, attr)}))
        assert not evaluate(duplicate, b)["offer"]
    for override in ({"control": None}, {"policy": None}, {"verdict": "unresolved"}):
        assert evaluate(a, replace(b, **override))["reason"] == "incomplete"


@pytest.mark.parametrize("p", [False, "0.4", float("nan"), -1, 1.01])
def test_invalid_probe(p):
    with pytest.raises(ValueError):
        replace(b, control=p)


def test_roster():
    for records in (
        [a],
        [b, b],
        [a, b, a],
        [a, replace(b, target=replace(B, lineage="different"))],
    ):
        with pytest.raises(ValueError):
            screen(F, C, roster=[A, B], pairs=records)
    with pytest.raises(ValueError):
        evaluate(a, b, replace(C, wave=1))
