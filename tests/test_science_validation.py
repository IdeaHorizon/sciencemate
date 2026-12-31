"""Prospective pilot validation on independent, revocable, host-attested groups.

The archive is balanced with a perfect pilot on six training groups. Its frozen
prior is 1/2 and the two conditional probabilities are 1/5 and 4/5. Thus a
correct future branch saves 21/100 of Brier loss and a wrong one costs 39/100.
"""

import re
from copy import copy
from fractions import Fraction

import pytest

from core.research_learning import encode
from core.science_graph import Graph
from core.science_validation import followup, freeze
from tests.test_science_calibration import CONTEXT, LABELS, W, X, Y, Z, _grant
from tests.test_science_calibration import lab as lab


def _spec(*, pilots=None, tests=None, context=None):
    return dict(
        tests=[Y] if tests is None else tests,
        pilots=[X] if pilots is None else pilots,
        context=CONTEXT if context is None else context,
    )


def _archive(lab):
    rows = []
    weak = [0, 0, 1, 0, 1, 1]
    for i, y in enumerate(LABELS):
        rows.append(lab.measure(i, dict(final=y, pilot=y, retest=1 - y, short=weak[i])))
    return rows


def _future(lab, truth=LABELS, *, branches=None, prefix="prospective"):
    branches = truth if branches is None else branches
    return [
        lab.measure(f"{prefix}-{i}", dict(final=y, pilot=x, short=y))
        for i, (y, x) in enumerate(zip(truth, branches, strict=True))
    ]


def _gain(correct, wrong):
    # Explicit probabilities from training only, never refit on validation rows.
    benefit = Fraction(1, 2) ** 2 - Fraction(1, 5) ** 2
    harm = Fraction(1, 2) ** 2 - Fraction(4, 5) ** 2
    return float((correct * benefit + wrong * harm) / (correct + wrong))


def test_registration_is_idempotent_private_and_unchanged_by_new_winner(lab):
    _archive(lab)
    spec = _spec(pilots=[X, W])
    assert followup(lab.target, **spec) is None
    receipt = freeze(lab.target, **spec)
    assert re.fullmatch("[0-9a-f]{64}", receipt) and freeze(lab.target, **spec) == receipt
    pending = followup(lab.target, **spec)
    assert pending["status"] == "waiting" and pending["n"] == 0 and pending["gain"] is None
    assert followup(lab.target, **_spec(pilots=[X, W], context=dict(CONTEXT, band="2"))) is None
    other = copy(lab.target.state)
    other.actor_id = "other-owner"
    assert followup(Graph(other, read_only=True), **spec) is None
    truth = LABELS * 2
    _future(lab, truth, branches=[1 - y for y in truth])
    # A retrospective refit would now choose W. It must not rewrite the forecast.
    assert lab.run(pilots=[X, W])["selected"] == 1
    assert freeze(lab.target, **spec) == receipt
    adverse = followup(Graph(lab.target.state, read_only=True), **spec)
    assert adverse["selected"] == 0 and adverse["n"] == 12
    assert adverse["status"] == "adverse" and adverse["gain"] == pytest.approx(_gain(0, 12))
    assert followup(lab.target, **spec) == adverse


def test_minimum_validation_size_and_early_harm(lab):
    _archive(lab)
    spec = _spec()
    freeze(lab.target, **spec)
    lab.measure("first", dict(final=0, pilot=1))
    adverse = followup(lab.target, **spec)
    assert adverse["status"] == "adverse" and adverse["n"] == 1
    assert adverse["gain"] == pytest.approx(_gain(0, 1))
    _future(lab, LABELS[:4])
    five = followup(lab.target, **spec)
    assert five["status"] == "waiting" and five["n"] == 5
    assert five["gain"] == pytest.approx(_gain(4, 1))
    lab.measure("sixth", dict(final=1, pilot=1))
    six = followup(lab.target, **spec)
    assert six["status"] == "supported" and six["n"] == 6
    assert six["gain"] == pytest.approx(_gain(5, 1))


def test_positive_gain_that_depends_on_one_station_is_inconclusive(lab):
    _archive(lab)
    spec = _spec()
    freeze(lab.target, **spec)
    _future(lab, branches=[1, 0, 0, 0, 1, 1])
    report = followup(lab.target, **spec)
    assert report["n"] == 6 and report["status"] == "inconclusive"
    assert report["gain"] == pytest.approx(_gain(4, 2))
    assert _gain(4, 2) > 0 and _gain(3, 2) < 0


def test_favorable_results_must_cover_both_branches(lab):
    _archive(lab)
    spec = _spec()
    freeze(lab.target, **spec)
    _future(lab, [1, 1, 1, 1, 1, 0])
    rare = followup(lab.target, **spec)
    assert rare["n"] == 6 and rare["gain"] == pytest.approx(_gain(6, 0))
    assert rare["status"] in {"waiting", "inconclusive"}
    lab.measure("more-negative", dict(final=0, pilot=0))
    assert followup(lab.target, **spec)["status"] == "supported"


def test_connected_components_cannot_become_their_own_validation(lab):
    _archive(lab)
    spec = _spec()
    freeze(lab.target, **spec)
    # The first project is training. Reach its descendants by project,
    # then lineage and then physical sample. None can be an independent test.
    lab.measure("a", dict(final=0, pilot=0), source="source-0", lineage="bridge")
    lab.measure("b", dict(final=0, pilot=0), lineage="bridge", sample="repeated")
    lab.measure("c", dict(final=0, pilot=0), sample="repeated")
    lab.measure("other-band", dict(final=0, pilot=1), scope=dict(CONTEXT, band=3))
    lab.measure("withheld", dict(final=0, pilot=1), share=False)
    assert followup(lab.target, **spec)["n"] == 0
    _future(lab, LABELS[:5])
    lab.measure("copy", dict(final=0, pilot=0), sample="batch-prospective-0")
    assert followup(lab.target, **spec)["n"] == 5
    lab.measure("sixth", dict(final=1, pilot=1))
    ready = followup(lab.target, **spec)
    assert ready["n"] == 6 and ready["status"] == "supported"
    # Late linkage after the test was counted must invalidate that independence.
    lab.measure("late", dict(final=1, pilot=1), source="source-5", lineage="line-sixth")
    rechecked = followup(lab.target, **spec)
    assert rechecked["n"] == 5 and rechecked["status"] == "waiting"


def test_multitarget_scores_every_frozen_prediction(lab):
    _archive(lab)
    spec = _spec(tests=[Y, Z])
    freeze(lab.target, **spec)
    for i, y in enumerate(LABELS):
        lab.measure(f"future-{i}", dict(final=y, retest=y, pilot=y))
    # Y remains perfectly predicted but the inverse relation for Z reverses.
    result = followup(lab.target, **spec)
    assert result["status"] == "adverse" and result["n"] == 6
    assert result["gain"] == pytest.approx((_gain(6, 0) + _gain(0, 6)) / 2)


@pytest.mark.parametrize("change", ["withdraw", "correct", "regrant"])
@pytest.mark.parametrize("metric", ["final", "pilot"])
def test_changed_training_pin_suppresses_old_forecast_and_score(lab, change, metric):
    rows = _archive(lab)
    spec = _spec()
    freeze(lab.target, **spec)
    _future(lab)
    assert followup(lab.target, **spec)["status"] == "supported"
    donor, heads = rows[0]
    old = heads[metric]
    if change == "correct":
        lab.measure(0, {metric: 1}, previous=heads)
    else:
        _grant(donor, lab.target, old, revoke=True)
        if change == "regrant":
            _grant(donor, lab.target, old)
    stale = followup(lab.target, **spec)
    assert stale["status"] == "stale" and stale["gain"] is None
    assert not any(stale.get(k) for k in ("base", "positive", "negative", "options", "training"))
    assert old["digest"] not in encode(stale) and old["id"] not in encode(stale)


def test_validation_retraction_recomputes_without_overwriting_frozen_prior(lab):
    _archive(lab)
    spec = _spec()
    receipt = freeze(lab.target, **spec)
    prospective = _future(lab)
    result = followup(lab.target, **spec)
    assert result["status"] == "supported" and result["gain"] == pytest.approx(_gain(6, 0))
    donor, heads = prospective[0]
    _grant(donor, lab.target, heads["final"], revoke=True)
    missing = followup(lab.target, **spec)
    assert missing["status"] == "waiting" and missing["n"] == 5
    _grant(donor, lab.target, heads["final"])
    assert freeze(lab.target, **spec) == receipt
    recovered = followup(lab.target, **spec)
    assert recovered["status"] == "supported" and recovered["n"] == 6
    assert recovered["gain"] == pytest.approx(result["gain"])


@pytest.mark.asyncio
async def test_current_leader_cannot_replace_disconfirmed_frozen_choice(lab):
    from core.tool_registry import execute

    _archive(lab)
    spec = _spec(pilots=[X, W])
    freeze(lab.target, **spec)

    async def tool():
        result = await execute(
            "research_learning",
            lab.target.state,
            operation="calibrate",
            science=dict(tests=[Y], pilots=[X, W], conditions=CONTEXT),
        )
        assert result["status"] == "success"
        return result

    waiting = await tool()
    assert waiting["validation"]["status"] == "waiting" and waiting["suggested_pilot"] is None
    _future(lab, LABELS * 2, branches=[1 - y for y in LABELS] * 2)
    changed = await tool()
    assert changed["validation"]["status"] == "adverse"
    assert changed["result"]["selected"] == 1
    assert changed["validation"]["selected"] == 0
    assert changed["suggested_pilot"] is None and changed["use"] == "review_only"


@pytest.mark.asyncio
async def test_supported_frozen_choice_can_be_suggested(lab):
    from core.tool_registry import execute

    _archive(lab)
    spec = _spec()
    freeze(lab.target, **spec)
    _future(lab)
    result = await execute(
        "research_learning",
        lab.target.state,
        operation="calibrate",
        science=dict(tests=[Y], pilots=[X], conditions=CONTEXT),
    )
    assert result["validation"]["status"] == "supported"
    assert result["suggested_pilot"] == 0


def test_delayed_grant_and_correction_cannot_create_future_assay(lab):
    _archive(lab)
    donor, old = lab.measure("old", dict(pilot=True, final=True), share=False)
    spec = _spec()
    freeze(lab.target, **spec)
    for n in old.values():
        _grant(donor, lab.target, n)
    assert followup(lab.target, **spec)["n"] == 0
    lab.measure("old", dict(pilot=False, final=False), previous=old)
    assert followup(lab.target, **spec)["n"] == 0
    lab.measure("new", dict(pilot=False, final=False))
    assert followup(lab.target, **spec)["n"] == 1


@pytest.mark.asyncio
async def test_host_selects_pilot_without_model_supplied_outcome(lab):
    from core.side_effect_contract import declare_read_only
    from core.tool_registry import execute

    _archive(lab)
    args = dict(tests=[Y], pilots=[X], conditions=CONTEXT)
    state = lab.target.state

    async def submit(operation="register_pilot", **overrides):
        return await execute(
            "research_learning", state, operation=operation, science=dict(args, **overrides)
        )

    assert (await submit(selected=0))["status"] == "error"
    receipt = await submit()
    assert receipt["commitment"] == freeze(lab.target, **_spec())
    assert (await submit("calibrate"))["validation"]["status"] == "waiting"
    declare_read_only(state)
    assert (await submit())["reason"] == "read_only"
