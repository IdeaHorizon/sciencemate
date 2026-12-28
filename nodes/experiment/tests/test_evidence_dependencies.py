"""Cross-check dependent evidence through the public finish receipt and Core."""

import json

import pytest

from core.prereg_commitments import declared_measurements, unfulfilled_items
from nodes.experiment.tests.test_finish_claim_integration import _bound_state, _close, _produce
from nodes.experiment.tools import ledger


def _read(path, pointer="/sample_count", **extra):
    return dict(kind="file", path=str(path), json_value=pointer, **extra)


def _when(path, pointer="/sample_count"):
    return dict(path=str(path), json_value=pointer, below=200)


def _agree(*reads, **extra):
    return dict(requirement="Cross-check readings", agree=True, checks=list(reads), **extra)


def _metric(path, **extra):
    return {
        "requirement": "Report sample count",
        "commitment": "sample_count",
        "checks": [_read(path, **extra)],
    }


@pytest.fixture
def samples(tmp_path):
    state = _bound_state(tmp_path)
    writer = ledger.open_ledger(state, write=True)
    a = _produce(state, writer, "build/a.json", b'{"sample_count":42,"coverage":33}')
    b = _produce(state, writer, "build/b.json", b'{"sample_count":321,"coverage":999}')
    c = _produce(state, writer, "build/c.json", b'{"sample_count":42,"estimate":0}')
    return state, a, b, c


def _deliver(state, methods, *, expected=None):
    result = _close(state, methods, outcome="partial")
    assert result["status"] == "success" and result["outcome"] == "partial", result
    clean = json.loads(state.read_artifact(result["artifact_ids"]["clean_results"])["content"])
    log_id = result["artifact_ids"]["experiment_log"]
    log = state.read_artifact(log_id)
    evaluation = clean["evaluation"]
    claims = evaluation["claim_evidence"]
    expected_values = {} if expected is None else {"sample_count": expected}
    for metrics in (claims["measured_metrics"], log["metadata"].get("measured_metrics", {}),
                    declared_measurements(state)):
        assert {k: v["value"] for k, v in metrics.items()} == expected_values
    missing = [row["key"] for row in unfulfilled_items(state, "Q1")]
    assert missing == ([] if expected_values else ["sample_count"])
    assert result["claim_observations"]["measurements_visible_in_core"] == len(expected_values)
    return [item["status"] for item in claims["items"]], evaluation, (log_id, log)


@pytest.mark.parametrize("shape", ["group", "chain", "reversed"])
def test_equivalent_agreement_chains_expose_the_same_conflict(samples, shape):
    state, a, b, c = samples
    comparisons = [_agree(_read(a), _read(b)), _agree(_read(a), _read(c))]
    if shape == "group":
        comparisons = [_agree(_read(c), _read(a), _read(b))]
    elif shape == "reversed":
        comparisons.reverse()
    alias = f"{c.parent}/./{c.name}"
    branch = dict(requirement="Check fallback", when=_when(alias), checks=[_read(c, "/estimate")])
    statuses, _, _ = _deliver(state, [_metric(alias), branch, *comparisons])
    assert statuses == ["conflicting", "trigger_unknown"] + ["conflicting"] * len(comparisons)


@pytest.mark.parametrize("reverse", [True, False])
def test_trigger_may_supply_counterevidence_but_cannot_prove_its_own_branch(samples, reverse):
    state, a, b, _ = samples
    checks = [_read(a), _read(b)]
    if reverse:
        checks.reverse()
    statuses, _, _ = _deliver(state, [_metric(a), _agree(*checks, when=_when(a))])
    assert statuses[0] == "conflicting"
    assert statuses[1] in {"trigger_unknown", "conflicting"}


def test_inactive_conditional_comparison_cannot_dispute_the_trigger(samples):
    state, a, b, _ = samples
    inactive = _agree(_read(a), _read(b), when=_when(b))
    statuses, _, _ = _deliver(state, [_metric(b), inactive], expected=321)
    assert statuses == ["measured", "not_triggered"]


@pytest.mark.parametrize("extra_read", [True, False])
def test_failed_auxiliary_assertion_does_not_hide_a_disagreeing_number(samples, extra_read):
    state, a, b, _ = samples
    comparisons = [_agree(_read(a), _read(b, json_equals={"/absent": True}))]
    if extra_read:
        comparisons.append(dict(requirement="Read B separately", checks=[_read(b)]))
    statuses, evaluation, _ = _deliver(state, [_metric(a), *comparisons])
    assert statuses[:2] == ["conflicting", "conflicting"]
    failed = [r for r in evaluation["checks"] if not r["passed"]]
    assert len(failed) == 1
    observation = failed[0]["evidence"]["content_verification"]
    assert observation["failed_pointers"] == ["/absent"] and "json_value" not in observation
    assert observation["counter_observation"] == {
        "json_value": 321, "json_pointer": "/sample_count",
    }


def test_partial_read_does_not_certify_a_metric_or_an_agreement(samples):
    state, a, _, c = samples
    extra = {"json_equals": {"/absent": True}}
    statuses, _, _ = _deliver(state, [_metric(c, **extra), _agree(_read(a), _read(c, **extra))])
    assert statuses == ["unverified", "unverified"]


@pytest.mark.parametrize("reverse", [True, False])
def test_unknown_condition_does_not_invalidate_an_independent_metric(samples, reverse):
    state, a, b, c = samples
    # The first comparison is active. It disputes coverage, so the comparison
    # guarded by coverage cannot introduce a dispute about sample_count.
    upstream = _agree(_read(a, "/coverage"), _read(b, "/coverage"), when=_when(c, "/estimate"))
    downstream = _agree(_read(a), _read(b), when=_when(a, "/coverage"))
    checks = [upstream, downstream]
    if reverse:
        checks.reverse()
    statuses, _, _ = _deliver(state, [_metric(a), *checks], expected=42)
    expected = ["conflicting", "trigger_unknown"]
    assert statuses == ["measured"] + (expected[::-1] if reverse else expected)


def test_revision_retracts_and_restores_core_measurement_without_erasing_history(samples):
    state, a, b, c = samples
    _, _, original = _deliver(state, [_metric(a)], expected=42)
    missing = _read(c, "/absent")
    statuses, _, disputed = _deliver(state, [_metric(a), _agree(_read(a), _read(b), missing)])
    assert statuses == ["conflicting", "conflicting"]
    _produce(state, ledger.open_ledger(state, write=True), "build/b.json", b'{"sample_count":42}')
    statuses, _, corrected = _deliver(state, [_metric(a), _agree(_read(a), _read(b))], expected=42)
    assert statuses == ["measured", "observed_result"]
    assert original[0] == disputed[0] == corrected[0]
    assert len({log["version"] for _, log in (original, disputed, corrected)}) == 3
    for log_id, previous in (original, disputed):
        historical = state.artifact_version(log_id, previous["version"])
        assert historical["content"] == previous["content"]
