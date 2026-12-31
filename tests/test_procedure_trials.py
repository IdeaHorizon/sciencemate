"""A checked experiment can learn to replicate without the host revealing its target."""

import itertools
import json
import random

import pytest

from core import autonomous_learning as learn
from core import study_runtime as runtime
from core.checked_experiment import Study
from core.procedure_trials import plan
from core.research_learning import Notebook, digest
from shared.tools.library.research_learning import research_learning as tool
from tests import test_autonomous_learning
from tests.test_autonomous_learning import BAD, GOOD, TASK, grade

workspace = test_autonomous_learning.workspace


def bind(s, attempts=3, *, menu=None, verdict=False, calls=None):
    async def measure(choice):
        if calls is not None:
            calls.append(choice)
        return {"observed": 17}

    async def reference():
        return {"secret": "hidden control"}

    study = Study(**{**TASK, "lineage": "data-" + s.project_id, "choices": menu or TASK["choices"]})
    runtime.bind(
        s,
        study,
        key="pilot",
        measure=measure,
        reference=reference,
        compare=verdict if callable(verdict) else lambda *_: verdict,
        attempts=attempts,
    )


@pytest.mark.asyncio
async def test_fresh_evidence_to_replication_to_skill_and_veto(workspace):
    a, b, c, d = map(workspace, "ABCD")
    bind(c)
    assert "next_check" not in await tool(c, "protocol")
    one = await grade(a)
    evidence = (await tool(c, "protocol"))["next_check"]
    assert evidence["action"] == "replicate" and evidence["trial"] == GOOD
    assert not learn.methods(c, "analysis")
    assert GOOD["axis"] not in learn.briefing(c)
    assert "next_check" not in await tool_for_other_conditions(workspace)
    await grade(b)
    guide = (await tool(c, "protocol"))["next_check"]
    assert guide["name"] == learn.methods(c, "analysis")[0].name and "trial" not in guide
    learn.correct(
        a, receipt=one["receipt"], passed=False, output=digest("change"), reason="unit error"
    )
    assert (await tool(c, "protocol"))["next_check"]["action"] == "reconsider"
    assert not learn.methods(c, "analysis") and not learn.current(d)["active"]


async def tool_for_other_conditions(workspace):
    other = workspace("different", bind=False)
    bind(other, menu={"axis": ["cutoff", "bin"]})
    return await tool(other, "protocol")


@pytest.mark.asyncio
async def test_no_method_without_reviewer_and_no_arbitration_on_conflict(workspace):
    a, b, c = map(workspace, "ABC")
    bind(c)
    await grade(a, budget=0)
    assert "next_check" not in await tool(c, "protocol")
    await grade(b, choice=BAD)
    assert (await tool(c, "protocol"))["next_check"]["trial"] == BAD
    await grade(workspace("D"))
    assert (await tool(c, "protocol"))["next_check"]["action"] == "resolve_conflict"


@pytest.mark.asyncio
async def test_more_failures_than_display_slots_preserve_only_live_candidate(workspace):
    menu = {"axis": list("abcdef")}
    s = workspace("target", choices=menu)
    bind(s, menu=menu)
    for value in "abcde":
        await grade(
            workspace("source-" + value, choices=menu), choice={"axis": value}, passed=False
        )
    guide = (await tool(s, "protocol"))["next_check"]
    assert guide["vary_one"] == {"axis": ["f"]}
    src = workspace("source-f", choices=menu)
    verified = await grade(src, choice={"axis": "f"})
    assert (await tool(s, "protocol"))["next_check"]["trial"] == {"axis": "f"}
    learn.revoke(src, receipt=verified["receipt"])
    assert (await tool(s, "protocol"))["next_check"] == guide


@pytest.mark.asyncio
async def test_failure_plans_do_not_probe_grade_or_consume_extra_attempts(workspace):
    s = workspace("target", bind=False)
    menu = {"axis": ["a", "b", "c"], "weight": ["x", "y"]}
    calls = []
    bind(s, menu=menu, calls=calls)
    for i, value in enumerate("abc"):
        choice = dict(axis=value, weight="x")
        result = await tool(s, "measure", choice=choice)
        assert result["passed"] is False and result["next_check"]["remaining"] == 2 - i
        assert "hidden control" not in json.dumps(result)
        if i == 0:
            assert result["next_check"]["vary_one"] == dict(axis=["b", "c"], weight=["y"])
        if i == 1:
            assert result["next_check"]["vary_one"] == dict(axis=["c"])
        assert (await tool(s, "measure", choice=choice))["repeated"]
        assert len(calls) == i + 1
    assert result["next_check"] == dict(action="stop", remaining=0)
    assert (await tool(s, "measure", choice={"axis": "a", "weight": "y"}))["status"] == "error"
    assert len(calls) == 3 and Notebook(s).stats()["failed"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("extra", [False, True])
async def test_unknown_attempt_is_not_a_failure_or_a_fresh_contrast(workspace, resume, extra):
    menu = {"axis": list("abc" if extra else "ab")}
    state = workspace("target", bind=False)
    calls = []

    def check(choice, *_):
        return None if choice["axis"] == "a" else False

    bind(state, menu=menu, verdict=check, calls=calls)
    unknown = await tool(state, "measure", choice={"axis": "a"})
    assert unknown["passed"] is None and "next_check" not in unknown
    if resume:
        del state._checked_run
        bind(state, menu=menu, verdict=check, calls=calls)
    guide = (await tool(state, "measure", choice={"axis": "b"}))["next_check"]
    assert guide["remaining"] == 1
    if extra:
        assert guide["vary_one"] == {"axis": ["c"]}
    else:
        assert guide["action"] == "reconsider" and "vary_one" not in guide
    assert learn.current(state)["counterexamples"] == [{"axis": "b"}]
    assert (await tool(state, "measure", choice={"axis": "a"}))["repeated"]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_attempted_tuple_is_skipped_only_for_this_run(workspace):
    source, second, target, other = map(workspace, "ABCD")
    bind(target, verdict=None)
    bind(other)
    assert (await tool(target, "measure", choice=GOOD))["passed"] is None
    await grade(source)
    assert "next_check" not in await tool(target, "protocol")
    assert (await tool(other, "protocol"))["next_check"]["trial"] == GOOD
    await grade(second)
    assert "next_check" not in await tool(target, "protocol")
    assert (await tool(other, "protocol"))["next_check"]["action"] == "load_skill"
    assert learn.current(target)["active"] == GOOD


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize("resume", [False, True])
async def test_prior_success_cannot_be_replayed_after_invalidation(workspace, revoke, resume):
    s = workspace("src")
    calls = []
    bind(s, verdict=True, calls=calls)
    assert (await tool(s, "measure", choice=GOOD))["passed"]
    with Notebook(s).transaction() as db:
        receipt = db.execute("SELECT id FROM method_checks WHERE decision='pilot.1'").fetchone()[0]
    if revoke:
        learn.revoke(s, receipt=receipt)
    else:
        learn.correct(
            s, receipt=receipt, passed=False, output=digest("fixed"), reason="data corrected"
        )
    if resume:
        del s._checked_run
        bind(s, verdict=True, calls=calls)
    assert (await tool(s, "protocol"))["status"] == "error"
    assert (await tool(s, "measure", choice=GOOD))["status"] == "error"
    assert len(calls) == 1


def test_contrasts_permutation_invariance_and_no_rejected_suggestions():
    rng = random.Random(751)
    menu = {axis: list("abc") for axis in ["first", "second", "third"]}
    universe = [dict(zip(menu, t, strict=True)) for t in itertools.product("abc", repeat=3)]
    for _ in range(120):
        failed = rng.sample(universe, rng.randint(1, len(universe)))
        rows = [dict(choice=f, eligible=False, direction="refutes") for f in failed]
        view = dict(records=rows, active=None, conflict=False)
        for last in (None, failed[-1]):
            guide = plan(menu, view, last=last)
            rng.shuffle(rows)
            assert guide == plan(menu, view, last=last)
            for axis, values in guide.get("vary_one", {}).items():
                for value in values:
                    candidate = {**(last or guide["hold"]), axis: value}
                    assert candidate in universe and candidate not in failed


def test_unknown_filters_only_the_exact_tuple_without_strengthening_contrasts():
    menu = {"axis": ["a", "b", "c"], "weight": ["x", "y"]}
    failed = dict(axis="b", weight="x")
    attempted = (dict(axis="a", weight="x"), dict(axis="c", weight="y"), failed)
    view = dict(
        active=None,
        conflict=False,
        records=[dict(choice=failed, eligible=False, direction="refutes")],
    )
    assert plan(menu, view, attempted=attempted)["action"] == "reconsider"
    guide = plan(menu, view, attempted=attempted, last=failed)
    assert guide["vary_one"] == {"axis": ["c"], "weight": ["y"]}
