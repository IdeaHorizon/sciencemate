"""Offline calibration with exact leave-one-group-out scores and revocable host evidence."""

from copy import copy
from fractions import Fraction
from types import SimpleNamespace

import pytest

from core.research_learning import digest
from core.science_calibration import calibrate
from core.science_graph import Graph
from core.science_inference import attest
from core.side_effect_contract import declare_read_only
from core.state import State

CONTEXT = {"instrument": "interferometer", "band": 2}
SPEC = dict(protocol="offset-v2", unit="mm", relation="gt", threshold=0)
Y = dict(SPEC, metric="final")
Z = dict(SPEC, metric="retest")
X = dict(SPEC, metric="pilot")
W = dict(SPEC, metric="short")
LABELS = [0, 0, 0, 1, 1, 1]


def _grant(source, recipient, node, *, revoke=False):
    def approve(actor, origin, target):
        return (
            actor == "owner"
            and origin["owner"] == source.owner
            and origin["digest"] == node["digest"]
            and origin["id"] == node["id"]
            and target["owner"] == recipient.owner
        )

    return source.grant(
        recipient,
        node["id"],
        expected_digest=node["digest"],
        actor="owner",
        authorize=approve,
        revoke=revoke,
    )


@pytest.fixture
def lab(tmp_path, monkeypatch):
    from core.bootstrap import bootstrap

    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "owner")
    # The public tool must also resolve when this file runs alone in a clean worker.
    bootstrap()
    projects = {}

    def project(name):
        if name not in projects:
            state = State.new("analysis", tmp_path / "runs", project_id=str(name))
            state.actor_id = "owner"
            projects[name] = Graph(state)
        return projects[name]

    recipient = project("recipient")

    def measure(
        index,
        values,
        *,
        source=None,
        lineage=None,
        sample=None,
        scope=CONTEXT,
        unit="mm",
        share=True,
        previous=None,
    ):
        donor = project(source if source is not None else f"source-{index}")
        data = {}
        for metric, observation in values.items():
            if observation is None:
                continue
            if isinstance(observation, tuple):
                estimate, width = observation
            else:
                estimate, width = (1 if observation else -1), 0
            data[metric] = dict(estimate=estimate, uncertainty=width, n=7)
        correction = {}
        if previous is not None:
            correction = dict(
                expected={k: previous[k]["digest"] for k in data}, reason="instrument log"
            )
        nodes = attest(
            donor,
            protocol=SPEC["protocol"],
            unit=unit,
            context=scope,
            lineage=lineage or f"line-{index}",
            sample=digest(sample or f"batch-{index}"),
            measure=lambda: data,
            reference=lambda: {k: dict(v) for k, v in data.items()},
            notify=False,
            **correction,
        )
        if share:
            for node in nodes:
                _grant(donor, recipient, node)
        return donor, {node["measurement"]["metric"]: node for node in nodes}

    def run(*, tests=None, pilots=None, scope=CONTEXT, view=None):
        return calibrate(
            view or recipient,
            tests=[Y] if tests is None else tests,
            pilots=[X] if pilots is None else pilots,
            context=scope,
        )

    return SimpleNamespace(measure=measure, run=run, target=recipient)


def _score(pairs):
    """Independent oracle. Rebuild each training set without its held group, using rationals."""

    def fit(train, branch):
        prior = Fraction(1 + sum(y for y, _ in train), len(train) + 2)
        if branch is None:
            return prior
        subset = [y for y, x in train if x == branch]
        return (sum(subset) + 2 * prior) / (len(subset) + 2)

    saved = Fraction(0)
    for left_out, (truth, pilot) in enumerate(pairs):
        train = pairs[:left_out] + pairs[left_out + 1 :]
        saved += (fit(train, None) - truth) ** 2 - (fit(train, pilot) - truth) ** 2
    return saved / len(pairs), fit(pairs, None), fit(pairs, 1), fit(pairs, 0)


def _pairs(truth, pilot):
    return list(zip(truth, pilot, strict=True))


def test_six_independent_exactly_paired_and_reordered_pilots(lab):
    weak = [0, 0, 1, 0, 1, 1]
    for i, (y, w) in enumerate(_pairs(LABELS, weak)):
        lab.measure(i, dict(final=y, pilot=y, short=w))
    report = lab.run(pilots=[W, X])
    assert report["independent"] == 6 and report["status"] == "ready" and report["selected"] == 1
    assert report["base"] == [0.5]
    bad, good = report["options"]
    # Fitting the old cases to themselves gives a misleading gain +7/300.
    naive = (
        sum(
            (Fraction(1, 2) - y) ** 2 - (Fraction(2 + x, 5) - y) ** 2
            for y, x in _pairs(LABELS, weak)
        )
        / 6
    )
    assert naive == Fraction(7, 300)
    assert bad["gain"] == pytest.approx(float(-Fraction(83, 1176)), abs=1e-14)
    assert not bad["eligible"]
    assert good["eligible"] and good["gain"] == pytest.approx(float(Fraction(12, 49)), abs=1e-14)
    assert good["positive"] == [0.8] and good["negative"] == [0.2]
    assert lab.run(pilots=[W])["selected"] is None
    flipped = lab.run(pilots=[X, W])
    assert flipped["selected"] == 0
    assert flipped["options"] == [good, bad]
    assert lab.run(pilots=[W, X]) == report


def test_multitarget_missing_pilot_and_full_retraining_per_fold(lab):
    y = [1, 1, 1, 1, 1, 0, 0, 0, 0]
    z = [0, 0, 0, 0, 1, 1, 1, 1, 0]
    x = [1, 1, None, 1, 1, 0, 0, 0, None]
    for i, (a, b, c) in enumerate(zip(y, z, x, strict=True)):
        lab.measure(i, dict(final=a, retest=b, pilot=(0, 0.1) if i == 8 else c))
    # A missing component or a threshold-straddling target excludes that group altogether.
    lab.measure(10, dict(final=1, pilot=1))
    lab.measure(11, dict(final=(0.01, 0.04), retest=1, pilot=1))
    data = lab.run(tests=[Y, Z], pilots=[X, W])
    assert data["independent"] == len(y) and data["excluded"] == 2
    real, absent = data["options"]
    assert (real["n_positive"], real["n_negative"], real["missing"]) == (4, 3, 2)
    first, second = (_score(_pairs(series, x)) for series in (y, z))
    assert data["base"] == pytest.approx([float(first[1]), float(second[1])])
    assert real["positive"] == pytest.approx([float(first[2]), float(second[2])])
    assert real["negative"] == pytest.approx([float(first[3]), float(second[3])])
    assert real["gain"] == pytest.approx(float((first[0] + second[0]) / 2), abs=1e-14)
    assert absent["gain"] == 0 and not absent["eligible"] and absent["missing"] == len(y)
    assert absent["negative"] == absent["positive"] == data["base"]
    assert data["selected"] == 0
    reversed_targets = lab.run(tests=[Z, Y])
    assert reversed_targets["base"] == data["base"][::-1]
    assert reversed_targets["options"][0]["gain"] == real["gain"]


@pytest.mark.parametrize("pilot", [[1, 0, 0, 0, 0, 0], [1, 1, 1, 1, 1, 0]])
def test_one_group_branch_cannot_qualify_despite_gain(lab, pilot):
    for i, x in enumerate(pilot):
        lab.measure(i, dict(final=1, pilot=x))
    data = lab.run()
    [option] = data["options"]
    assert option["gain"] > 0 and not option["eligible"] and data["selected"] is None


def test_transitive_project_lineage_sample_chain_is_one_holdout(lab):
    for i, y in enumerate(LABELS[:5]):
        lab.measure(i, dict(final=y, pilot=y))
    # Link to sample 0 through the same project, then through shared lineage,
    # then through a shared sample. All extra entries must stay in its fold.
    lab.measure("a", dict(final=0, pilot=0), source="source-0", lineage="bridge")
    lab.measure("b", dict(final=0, pilot=0), lineage="bridge", sample="repeat")
    lab.measure("c", dict(final=0, pilot=0), sample="repeat")
    result = lab.run()
    assert result["independent"] == 5 and result["status"] == "insufficient"
    assert result["selected"] is None and not result["options"] and not result["base"]
    lab.measure(5, dict(final=1, pilot=1))
    complete = lab.run()
    assert complete["independent"] == 6 and complete["base"] == [0.5]
    assert complete["options"][0]["gain"] == pytest.approx(12 / 49, abs=1e-14)


def test_cross_sample_joins_and_label_ambiguity_never_make_a_pair(lab):
    for i, y in enumerate(LABELS):
        lab.measure(i, dict(final=y, pilot=y))
    lab.measure("split1", dict(final=1), lineage="split")
    lab.measure("split2", dict(pilot=1), lineage="split")
    lab.measure("mixed1", dict(final=1, pilot=1), lineage="mixed")
    lab.measure("mixed2", dict(final=0, pilot=1), lineage="mixed")
    result = lab.run()
    assert result["independent"] == 6 and result["excluded"] == 2
    # A missing pilot in one linked subsample forces the whole group to the prior.
    lab.measure("replicate", dict(final=1), lineage="line-5")
    changed = lab.run()
    assert changed["independent"] == 6 and changed["options"][0]["missing"] == 1
    assert changed["options"][0]["gain"] == pytest.approx(
        float(_score(_pairs(LABELS, LABELS[:-1] + [None]))[0]), abs=1e-14
    )


@pytest.mark.parametrize("metric", ["pilot", "final"])
def test_dispute_blocks_the_entire_panel_until_revocation(lab, metric):
    for i, y in enumerate(LABELS):
        lab.measure(i, dict(final=y, pilot=y))
    before = lab.run()
    # Same sample, conflicting instrument receipt under a different project name.
    donor, refs = lab.measure("copy", {metric: 1}, sample="batch-0")
    bad = lab.run()
    assert bad["status"] == "disputed" and bad["selected"] is None
    assert not bad["base"] and not bad["options"]
    _grant(donor, lab.target, refs[metric], revoke=True)
    assert lab.run() == before


def test_correction_requires_explicit_new_grant_and_invalidates_previous_digest(lab):
    for i, y in enumerate(LABELS):
        lab.measure(i, dict(final=y, pilot=y))
    before = lab.run()
    donor, original = lab.measure(5, dict(final=1), share=False)
    _, replacement = lab.measure(5, dict(final=0), share=False, previous=original)
    assert original["final"]["id"] == replacement["final"]["id"]
    hidden = lab.run()
    assert hidden["independent"] == 5 and hidden["selected"] is None
    assert hidden["digest"] != before["digest"]
    with pytest.raises(ValueError):
        _grant(donor, lab.target, original["final"])
    _grant(donor, lab.target, replacement["final"])
    revised = lab.run()
    assert revised["base"] == [3 / 8] and revised["independent"] == 6
    assert revised["digest"] != before["digest"]
    assert revised["options"][0]["gain"] == pytest.approx(
        float(_score(_pairs(LABELS[:-1] + [0], LABELS))[0]), abs=1e-14
    )
    _grant(donor, lab.target, replacement["final"], revoke=True)
    assert lab.run() == hidden
    _grant(donor, lab.target, replacement["final"])
    restored = lab.run()
    assert restored["digest"] != revised["digest"]
    assert restored["options"] == revised["options"]


def test_no_foreign_context_grant_or_curator_label_leakage(lab):
    for i, y in enumerate(LABELS):
        lab.measure(i, dict(final=y, pilot=y))
    before = lab.run()
    lab.measure("unit", dict(final=0, pilot=1), unit="m")
    lab.measure("secret", dict(final=0, pilot=1), share=False)
    lab.measure("scope", dict(final=1, pilot=0), scope=dict(CONTEXT, band="2"))
    idea = dict(
        kind="claim",
        title="Speculation",
        statement="The offset may reverse.",
        falsifier="Independent challenge",
        predicate=Y,
        conditions=CONTEXT,
    )
    node = lab.target.record(idea)
    lab.target.derive(node["id"], node["digest"], [dict(idea, title="Replication")])
    assert lab.run() == before
    other = copy(lab.target.state)
    other.actor_id = "visitor"
    assert lab.run(view=Graph(other, read_only=True))["independent"] == 0
    assert lab.run(scope=dict(CONTEXT, band="2"))["independent"] == 1
    assert lab.run(scope=dict(CONTEXT, extra="new"))["independent"] == 0


@pytest.mark.parametrize(
    ("tests", "pilots"),
    [
        ([Y], [Y]),
        ([Y], [dict(Y, threshold=99)]),
        ([Y], [dict(Y, relation="le")]),
        ([Y, Z], [Z]),
        ([Y], [X, dict(X, threshold=0.2)]),
        ([Y, Y], [X]),
        ([], [X]),
        ([Y], []),
        ([Y], [dict(X, metric=f"extra-{i}") for i in range(7)]),
        ([dict(Y, threshold=True)], [X]),
    ],
)
def test_cannot_use_target_or_threshold_variant_as_pilot(lab, tests, pilots):
    with pytest.raises(ValueError):
        lab.run(tests=tests, pilots=pilots)


@pytest.mark.asyncio
async def test_registry_read_only_calibration_matches_host(lab):
    from core.bootstrap import bootstrap
    from core.tool_registry import execute

    bootstrap()
    for i, y in enumerate(LABELS):
        lab.measure(i, dict(final=y, pilot=1 - y))
    expected = lab.run()
    assert expected["selected"] == 0 and expected["options"][0]["negative"] == [0.8]
    declare_read_only(lab.target.state)
    response = await execute(
        "research_learning",
        lab.target.state,
        operation="calibrate",
        science=dict(tests=[Y], pilots=[X], conditions=CONTEXT),
    )
    assert response["status"] == "success", response
    assert response["result"] == expected
    assert response["suggested_pilot"] is None and response["use"] == "review_only"


def test_attested_same_batch_pairs_across_providers_but_never_counts_twice(lab):
    # The host attests the same physical sample ID for all providers of this pair.
    for i, y in enumerate(LABELS):
        batch = f"common-batch-{i}"
        lab.measure(f"assay-{i}", dict(final=y), sample=batch)
        lab.measure(f"pilot-{i}", dict(pilot=y), sample=batch)
        lab.measure(f"copy-{i}", dict(pilot=y, final=y), sample=batch, share=False)
    paired = lab.run()
    assert paired["independent"] == 6 and paired["selected"] == 0
    for i, y in enumerate(LABELS):
        lab.measure(f"copy-{i}", dict(pilot=y, final=y), sample=f"common-batch-{i}")
    copied = lab.run()
    assert copied["independent"] == 6 and copied["digest"] != paired["digest"]
    assert paired["options"] == copied["options"]


def test_equal_cost_tie_has_reproducible_order_and_keeps_missing_rows(lab):
    for i, y in enumerate(LABELS):
        # Four known pilots, exactly two per branch. Both missing groups stay
        # in the held-out risk denominator. Opposite codings are equally useful.
        unknown = i in (1, 4)
        lab.measure(
            i, dict(final=y, pilot=None if unknown else y, short=None if unknown else 1 - y)
        )
    result = lab.run(pilots=[X, W])
    left, right = result["options"]
    assert left["eligible"] and right["eligible"] and result["selected"] == 0
    assert left["positive"] == right["negative"] and left["negative"] == right["positive"]
    assert left["gain"] == right["gain"]
    assert left["missing"] == 2 and left["n_positive"] == left["n_negative"] == 2
    oracle = _score(_pairs(LABELS, [0, None, 0, 1, None, 1]))[0]
    assert left["gain"] == pytest.approx(float(oracle), abs=1e-14)
    assert lab.run(pilots=[W, X])["selected"] == 0


@pytest.mark.asyncio
async def test_constant_target_can_create_shrinkage_gain_without_any_information(lab):
    # A positive archived Brier gain alone must not be interpreted as a reason
    # to purchase an assay. Here the two branches predict exactly the same thing.
    from core.bootstrap import bootstrap
    from core.tool_registry import execute

    bootstrap()
    for i, x in enumerate(LABELS):
        lab.measure(i, dict(final=1, pilot=x))
    result = lab.run()
    [branch] = result["options"]
    assert result["base"] == [7 / 8]
    assert branch["gain"] == pytest.approx(3 / 196, abs=1e-14)
    assert branch["positive"] == branch["negative"] == [0.95]
    response = await execute(
        "research_learning",
        lab.target.state,
        operation="calibrate",
        science=dict(tests=[Y], pilots=[X], conditions=CONTEXT),
    )
    assert response["status"] == "success" and response["result"] == result
    assert response["suggested_pilot"] is None and response["caution"]


def test_unbalanced_panel_matches_fraction_oracle_for_every_candidate(lab):
    outcomes = [[], []]
    features = [[], [], []]
    for i in range(31):
        y = int(i % 5 < 2)
        z = int(i % 7 < 4)
        x = None if i % 11 == 0 else y ^ int(i % 13 == 0)
        w = None if i % 9 == 0 else int(i % 4 < 2)
        v = 1 - z
        outcomes[0].append(y)
        outcomes[1].append(z)
        for values, obs in zip(features, (x, w, v), strict=True):
            values.append(obs)
        lab.measure(i, dict(final=y, retest=z, pilot=x, short=w, reverse=v))
    result = lab.run(tests=[Y, Z], pilots=[X, W, dict(SPEC, metric="reverse")])
    gains = []
    for feature, option in zip(features, result["options"], strict=True):
        pairs = [_score(_pairs(target, feature)) for target in outcomes]
        gain = sum(pair[0] for pair in pairs) / len(pairs)
        gains.append(gain)
        assert option["gain"] == pytest.approx(float(gain), abs=1e-14)
        assert option["eligible"] == (gain > 0)
        for position, key in [(2, "positive"), (3, "negative")]:
            assert option[key] == pytest.approx([float(p[position]) for p in pairs], abs=1e-14)
    assert max(gains) > 0 and result["selected"] == gains.index(max(gains))
