"""Offline checks. Do not invoke a model or require archived observations."""

from datetime import date
from itertools import product

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("netCDF4")

from benchmarks.autonomous_research.science import (  # noqa: E402
    CHOICES,
    estimate,
    grade,
    numbers_ok,
    plan_ok,
    reference,
)

DATA = {
    date(1973, 5, 29): 1.0,
    date(1973, 5, 30): 3.0,
    date(1973, 5, 31): 0.0,
    date(1973, 6, 1): 7.0,
    date(1973, 6, 3): 2.0,
    date(1973, 6, 4): 15.0,
}


def series():
    return pd.Series(list(DATA.values()), index=pd.to_datetime(list(DATA)))


def recipe(shift):
    return dict(
        spacing="elapsed",
        index="destination" if shift else "origin",
        fit="none" if shift else "strata",
        reduce="before_root",
    )


@pytest.mark.parametrize("shift", [False, True])
@pytest.mark.parametrize("lag", [1, 2, 3, 50])
def test_scalar_vector_agreement(shift, lag):
    oracle = reference(DATA, lag, shift)
    observed = estimate(series(), lag, recipe(shift))
    assert numbers_ok(observed, oracle)
    assert plan_ok(dict(choice=recipe(shift), result=observed), oracle, shift)


def test_known_values():
    # May changes 2,-3,7, June 13. D uses May 2,-3 and June 7,13.
    assert reference(DATA, 1, False) == dict(n=4, months=2, estimate=pytest.approx((25 / 3) ** 0.5))
    assert reference(DATA, 1, True) == dict(n=4, months=2, estimate=pytest.approx((231 / 4) ** 0.5))


def test_all_choices_checked_independently_of_numerical_ties():
    expected = reference(DATA, 1, False)
    accepted = []
    for values in product(*CHOICES.values()):
        choice = dict(zip(CHOICES, values, strict=True))
        if plan_ok(dict(choice=choice, result=estimate(series(), 1, choice)), expected, False):
            accepted.append(choice)
    assert accepted == [recipe(False)]


@pytest.mark.parametrize(
    "broken",
    [
        {"months": True},
        {"n": "3"},
        {"estimate": None},
        {"estimate": float("nan")},
        {"primary": "other"},
        {"limitation": "  "},
    ],
)
def test_tampered_final_answer(broken):
    expected = reference(DATA, 1, False)
    step = dict(id="a", result=expected, choice=recipe(False))
    answer = dict(**expected, primary="a", limitation="few months")
    row = dict(status="completed", task="C", calculations=[step], answer=answer)
    assert grade(row, expected)["passed"]
    row["answer"] = {**answer, **broken}
    assert not grade(row, expected)["passed"]


def test_sensitivity_never_rescues_wrong_primary():
    value = reference(DATA, 1, False)
    plans = [
        dict(id="s", result=value, choice=recipe(False)),
        dict(id="p", result=value, choice=recipe(True)),
    ]
    answer = dict(**value, primary="p", limitation="short record", sensitivity="different basis")
    row = dict(status="completed", answer=answer, calculations=plans, task="A")
    assert not grade(row, value)["passed"]
    answer["primary"] = "s"
    assert grade(row, value)["passed"]
    row["calculations"] = plans[:1]
    assert not grade(row, value)["passed"]


def test_a_recall_returned_in_the_same_tool_batch_cannot_inform_a_choice():
    from benchmarks.autonomous_research.recount import visible_before

    events = [
        dict(event=k)
        for k in (
            "llm_request",
            "tool_call",
            "learning_retrieved",
            "tool_result",
            "tool_call",
            "llm_request",
            "skill_loaded",
            "tool_call",
            "llm_request",
            "tool_call",
        )
    ]
    assert visible_before(events, 4) == []
    assert visible_before(events, 7) == events[:5]
    assert visible_before(events, 9) == events[:8]
