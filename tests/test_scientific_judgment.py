"""Negative transfer, selective labels, target rechecks and revocation boundaries."""

import json
from dataclasses import replace

import pytest

from core import autonomous_learning as learn
from core.checked_experiment import Comparison, LossPanel, Study
from core.research_learning import Notebook
from core.scientific_judgment import Judgment, _clusters, assess
from core.study_runtime import bind, describe, execute
from shared.tools.library.research_learning import research_learning as tool
from tests.test_daily_learning import project


def target(**kw):
    return replace(
        Judgment(
            "windows",
            "a",
            "MAE",
            "m",
            {"regime": "wet"},
            [dict(a=1, b=1.1, c=2), dict(a=1, b=0.91, c=3)],
        ),
        **kw,
    )


def attach(
    tmp_path,
    name,
    *,
    lineage=None,
    context=None,
    scores=None,
    hook=None,
    metric="MAE",
    cohort="lab",
    checker="v1",
    noise=0,
    actor=None,
    custom=None,
    show_contrasts=False,
):
    state = project(tmp_path, name)
    if actor:
        state.actor_id = actor
    study = Study(
        cohort,
        "flow",
        {"lag": "one"},
        {"method": ["a", "b", "c"]},
        lineage or name,
        checker,
        ["analysis"],
    )

    async def measure(choice):
        book = Notebook(state)
        plan = book.recent("judgment_plan")[0]["body"]
        decision = book.recent("decision")[0]["body"]
        assert plan["probability"] == 0.7
        assert json.loads(decision["choice"]) == choice
        if hook:
            hook()
        return choice

    async def reference():
        return scores or {"a": 1, "b": 0.5, "c": 1.5}

    def compare(choice, actual, expected):
        return custom or LossPanel(expected, metric, "m", noise)

    bind(
        state,
        study,
        key="attempt",
        measure=measure,
        reference=reference,
        compare=compare,
        judgment=context or target(),
        show_contrasts=show_contrasts,
        comparative=True,
    )
    return state


async def teach(tmp_path, n=3):
    states = []
    for i in range(n):
        state = attach(tmp_path, "source" + str(i), scores={"a": 1 + i * 0.02, "b": 0.5, "c": 2})
        await execute(state, {"method": "a"}, probability=0.7)
        states.append(state)
    return states


def policy(state):
    return describe(state)["judgment"]["transfer"]


@pytest.mark.asyncio
async def test_unselected_winner_delivered_only_in_matching_host_protocol(tmp_path):
    donors = await teach(tmp_path)
    dest = attach(tmp_path, "target")
    result = policy(dest)
    assert (result["candidate"], result["independent"], result["action"]) == ("b", 3, "consider")
    assert result["meaningful_wins"] == 3 and result["worst_gain"] > 0.5
    assert "source0" not in json.dumps(result)
    assert not learn.current(dest)["comparisons"]
    assert not learn.current(donors[0])["active"]
    assert "comparisons" not in Notebook(dest).retrieve("flow", {"lag": "one"})
    assert "pilots" in learn.briefing(dest)
    assert (await tool(dest, "protocol"))["protocol"] == describe(dest)
    response = await tool(dest, "measure", choice={"method": "b"}, probability=0.7)
    assert response["status"] == "success" and response["passed"] is None
    book = Notebook(dest)
    assert book.stats()["brier"] == pytest.approx(0.09) and book.stats()["failed"] == 0
    assert book.recent("judgment_result")[0]["body"]["gain_over_local"] > 0
    assert (await execute(dest, {"method": "b"}, probability=0.7))["repeated"]
    with pytest.raises(ValueError, match="closed"):
        await execute(dest, {"method": "b"}, probability=0.2)
    assert len(book.recent("decision")) == 1


@pytest.mark.asyncio
async def test_history_is_matched_snapshot_excluding_aliases_and_wrong_context(tmp_path):
    await teach(tmp_path)
    other = attach(tmp_path, "same", lineage="source0")
    assert policy(other)["independent"] == 2
    assert policy(other)["action"] == "abstain"
    for i, args in enumerate(
        [
            dict(cohort="other"),
            dict(checker="v2"),
            dict(actor="someone"),
            dict(context=target(context={"regime": "dry"})),
            dict(context=target(unit="ft")),
            dict(context=target(metric="RMSE")),
            dict(context=target(design="other")),
            dict(context=target(baseline="b")),
        ]
    ):
        assert policy(attach(tmp_path, f"alias{i}", **args))["independent"] == 0
    dest = attach(tmp_path, "frozen")
    view = describe(dest)
    view["judgment"]["pilots"][0]["b"] = 80
    view["judgment"]["transfer"]["candidate"] = "c"
    new = attach(tmp_path, "reversal", scores=dict(a=0.4, b=4, c=5))
    await execute(new, {"method": "a"}, probability=0.7)
    assert policy(dest)["candidate"] == "b"
    assert policy(attach(tmp_path, "later"))["action"] == "abstain"


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during", "workspace", "supersede"])
async def test_withdrawn_or_partly_corrected_panel_invalidates_transfer(tmp_path, when):
    donor = (await teach(tmp_path))[1]
    book = Notebook(donor)
    event = book.recent("method_comparison")[0]

    def withdraw():
        if when == "supersede":
            body = event["body"]
            keys = ("choice", "loss", "metric", "unit", "baseline", "uncertainty", "output")
            learn.submit_comparison(
                donor,
                decision_id=body["decision"],
                **{k: body[k] for k in keys},
                baseline_loss=8,
                reason="recalibration",
                supersedes=event["id"],
            )
        else:
            learn.revoke(donor, receipt=event["id"] if when != "workspace" else None)

    dest = attach(tmp_path, "waiting", hook=withdraw if when == "during" else None)
    assert policy(dest)["candidate"] == "b"
    if when != "during":
        withdraw()
    with pytest.raises(PermissionError):
        await execute(dest, {"method": "b"}, probability=0.7)
    assert not Notebook(dest).recent("method_comparison")
    assert book.stats()["settled_forecasts"] == 0
    assert (await tool(dest, "protocol"))["status"] == "error"
    assert policy(attach(tmp_path, "after"))["independent"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, True, -0.1, 1.1, float("nan"), "0.8"])
async def test_invalid_forecast_not_executed(tmp_path, bad):
    state = attach(tmp_path, "new")
    with pytest.raises(ValueError):
        await execute(state, {"method": "a"}, probability=bad)
    assert not Notebook(state).recent("decision")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        dict(scores=dict(a=-1, b=2, c=3)),
        dict(scores=dict(a=1, b=2, c=None)),
        dict(metric="MSE"),
        dict(custom=Comparison(1, 2, "MAE", "a")),
    ],
)
async def test_malformed_panel_rolls_back_without_second_guess(tmp_path, bad):
    state = attach(tmp_path, "new", **bad)
    with pytest.raises(ValueError):
        await execute(state, {"method": "b"}, probability=0.7)
    assert not Notebook(state).recent("method_comparison")
    assert not Notebook(state).recent("judgment_result")
    with pytest.raises(ValueError, match="immutable"):
        await execute(state, {"method": "a"}, probability=0.7)


@pytest.mark.asyncio
async def test_duplicate_vectors_collapsed_even_with_different_selected_methods(tmp_path):
    for i, zero in enumerate([0, 0.0, -0.0]):
        donor = attach(tmp_path, f"d{i}", scores=dict(a=1.0, b=zero, c=2.0))
        await execute(donor, dict(method="abc"[i]), probability=0.7)
    assert policy(attach(tmp_path, "later"))["independent"] == 1


def test_counterexamples_and_scale_invariance():
    trials = [[("a", dict(a=1, b=0.8, c=2), 0)] for _ in range(4)]
    assert assess(target(), trials)["candidate"] == "b"
    assert assess(target(), trials, ["b"])["action"] == "abstain"
    weak = [[("a", dict(a=1, b=0.8, c=2), 0.3)] for _ in range(5)]
    assert assess(target(), weak)["action"] == "abstain"
    scaled = [[("a", dict(a=100, b=80, c=200), 0)] for _ in range(4)]
    assert assess(target(), scaled)["mean_gain"] == pytest.approx(
        assess(target(), trials)["mean_gain"]
    )
    unanimous = target(pilots=[dict(a=1, b=1.03, c=2)] * 2)
    assert assess(unanimous, trials)["action"] == "abstain"
    strong = target(pilots=[dict(a=1, b=100, c=2)] * 2 + [dict(a=1, b=0.99, c=2)])
    assert assess(strong, trials)["action"] == "abstain"
    deceptive = [[("c", dict(a=a, b=0.95, c=1), 0)] for a in (0.1, 0.12, 1.25)]
    assert assess(target(), deceptive)["action"] == "abstain"
    trials[0].extend([trials[1][0]] * 10 + [("a", dict(a=1, b=1.2, c=2), 0)])
    assert assess(target(), trials)["action"] == "abstain"


def test_transitive_dependence_and_large_menu():
    assert (
        len(
            _clusters(
                {("1", "X", "a"): 1, ("1", "Y", "b"): 2, ("2", "Y", "c"): 3, ("3", "Z", "c"): 3}
            )
        )
        == 1
    )
    menu = dict.fromkeys("abcdefghijkl", 1)
    many = target(pilots=[menu, menu])
    samples = [[("a", dict(menu, b=0), 0)] for _ in range(11)]
    assert assess(many, samples)["reason"] == "insufficient_replication"
    assert assess(many, samples + samples[:1])["candidate"] == "b"


def _legacy(tmp_path, name, method):
    from core.research_learning import digest, encode

    donor = project(tmp_path, name)
    Study(
        "lab", "flow", {"lag": "one"}, {"method": ["a", "b", "c"]}, name, "v1", ["analysis"]
    ).enroll(donor)
    choice = dict(method=method)
    Notebook(donor).decide(
        "legacy", question="flow", choice=encode(choice), alternative="other", falsifier="worse"
    )
    return donor, dict(decision_id="legacy", choice=choice, output=digest(name))


def test_self_comparison_closes_decision_without_guiding_agent(tmp_path):
    donor, args = _legacy(tmp_path, "old", "a")
    learn.submit_comparison(donor, **args, loss=1, baseline_loss=1, baseline="a")
    assert not Notebook(donor).unresolved()
    assert not learn.comparisons(donor)["records"]
    assert len(Notebook(donor).recent("method_comparison")) == 1


@pytest.mark.asyncio
async def test_counterexample_cannot_turn_into_an_automatic_recommendation(tmp_path):
    await teach(tmp_path)
    old = attach(tmp_path, "old")
    donor, args = _legacy(tmp_path, "repro", "b")
    learn.submit(donor, **args, passed=False)
    with pytest.raises(PermissionError, match="judgment changed"):
        describe(old)
    state = attach(tmp_path, "later")
    assert policy(state)["action"] == "abstain"
    assert describe(state)["judgment"]["procedure_recheck_required"] == ["b"]
    with pytest.raises(ValueError, match="procedure recheck"):
        await execute(state, {"method": "b"}, probability=0.7)
    assert not Notebook(state).recent("decision")
    donor, args = _legacy(tmp_path, "second", "a")
    learn.submit(donor, **args, passed=False)
    with pytest.raises(ValueError, match="local winner"):
        attach(tmp_path, "blocked")


@pytest.mark.parametrize(
    "bad",
    [
        dict(pilots=[]),
        dict(pilots=[dict(a=0, b=1)] * 2),
        dict(pilots=[dict(a=0, b=float("inf"), c=2)] * 2),
        dict(context={"regime": "wet\nnew"}),
        dict(metric="../"),
        dict(unit="!"),
        dict(baseline="d"),
    ],
)
def test_invalid_design_rejected_before_enrollment(tmp_path, bad):
    with pytest.raises(ValueError):
        attach(tmp_path, "invalid", context=target(**bad))


@pytest.mark.asyncio
async def test_agreement_is_a_paired_contrast_but_never_qualifies_as_policy_gain(tmp_path):
    sources = []
    for i in range(3):
        donor = attach(
            tmp_path,
            f"s{i}",
            context=target(pilots=[dict(a=1, b=0.6, c=2)] * 2) if i else target(),
            scores=dict(a=1 + i * 0.01, b=0.7, c=2),
        )
        await execute(donor, dict(method="b"), probability=0.7)
        sources.append(donor)
    ordinary = attach(tmp_path, "ordinary")
    assert policy(ordinary)["reason"] == "no_stable_increment"
    dest = attach(tmp_path, "aware", show_contrasts=True)
    info = policy(dest)
    assert info["action"] == "compare"
    assert info["comparator"] == "b" and info["versus"] == "a"
    assert info["donor_groups_where_pilot_differed"] == 1 and "candidate" not in info
    assert not learn.current(dest)["active"] and not learn.current(dest)["comparisons"]
    assert info["target_pilots_against"] == 1
    # Even a valid warning leaves the final choice with the experiment agent.
    await execute(dest, dict(method="a"), probability=0.7)
    assert Notebook(dest).recent("judgment_result")[0]["body"]["gain_over_local"] == 0
    learn.revoke(sources[0])
    with pytest.raises(PermissionError):
        describe(dest)


@pytest.mark.parametrize("case", ["noise", "dissent", "weak", "local", "small", "dispute"])
def test_contrast_needs_independent_unanimous_evidence_without_local_veto(case):
    from core.scientific_judgment import challenge

    task = target()
    groups = [[("b", dict(a=1, b=0.6, c=2), 0)] for _ in range(3)]
    if case == "noise":
        groups[1] = [("b", dict(a=1, b=0.6, c=0.65), 0.1)]
    elif case == "dissent":
        groups[1].append(("a", dict(a=1, b=2, c=3), 0))
    elif case == "weak":
        groups[1:] = [[("b", dict(a=1, b=0.999, c=2), 0)]] * 2
    elif case == "local":
        task = target(pilots=[dict(a=1, b=1.3, c=2)] * 2)
    elif case == "small":
        groups.pop()
    verdict = assess(task, groups)
    if case == "dispute":
        verdict["reason"] = "disputed_panel"
    assert challenge(task, groups, verdict)["action"] == "abstain"
