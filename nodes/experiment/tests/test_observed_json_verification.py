"""JSON assertions and numeric observations refer to the bytes actually read."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from nodes.experiment.tools import content_verification as content, task_verification


@pytest.fixture
def state(tmp_path):
    state = SimpleNamespace(root=tmp_path)
    snapshot = task_verification.obligations.obligations_path(state)
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text(json.dumps({"obligations": [], "task_source": {
        "source": "node_inputs.experiment_spec", "text": "Inspect results",
    }}), encoding="utf8")
    return state


def test_measurement_and_assertions_from_one_file(tmp_path):
    path = tmp_path / "results.json"
    raw = b'\xef\xbb\xbf{"strata":{"a/b":[321,452]}, "fallback":true}'
    path.write_bytes(raw)
    identity, data = content.observe(path)
    assert identity["sha256"] == hashlib.sha256(raw).hexdigest()
    assert data == raw
    result = content.compare(data, identity, {
        "json_value": "/strata/a~1b/0", "json_equals": {"/fallback": True},
    })
    assert result["passed"] and result["json_value"] == 321
    assert result["json_pointer"] == "/strata/a~1b/0"
    assert result["matched_pointers"] == ["/fallback"]
    assert "strata" not in result


@pytest.mark.parametrize("raw,pointer", [
    (b'{"n":true}', "/n"), (b'{"n":1}', "/missing"),
    (b'{"n":1,"n":2}', "/n"), (b'{"n":NaN}', "/n"),
    (b'{"n":1e400}', "/n"), (b'42', "/wrong"), (b'[1]', "/-1"),
    (b'not json', ""), (b'\xff', ""), (b'{"n":"11"}', "/n"),
])
def test_failed_observation_never_yields_a_measurement(tmp_path, raw, pointer):
    path = tmp_path / "raw.json"
    path.write_bytes(raw)
    identity, data = content.observe(path)
    result = content.compare(data, identity, {"json_value": pointer})
    assert not result["passed"] and "json_value" not in result


def test_false_and_zero_differ_even_when_nested(tmp_path):
    path = tmp_path / "test.json"
    path.write_text('{"value":0,"items":[false]}', encoding="utf8")
    identity, data = content.observe(path)
    result = content.compare(data, identity, {
        "json_value": "/value", "json_equals": {"/items": [0], "/value": 0},
    })
    assert not result["passed"] and "json_value" not in result
    assert result["matched_pointers"] == ["/value"] and result["failed_pointers"] == ["/items"]
    # Failed assertions are never measurements. The real zero can still
    # contradict another observation in a declared equality comparison.
    assert result["counter_observation"] == {"json_pointer": "/value", "json_value": 0}


def test_huge_and_sensitive_files_do_not_produce_bytes(tmp_path):
    path = tmp_path / "huge.json"
    path.write_bytes(b" " * (content.MAX_BYTES + 1))
    assert content.observe(path)[1] is None
    secret = tmp_path / ".env"
    secret.write_bytes(b"123")
    assert content.observe(secret)[1] is None


def test_identity_change_between_observation_and_open(tmp_path, monkeypatch):
    path = tmp_path / "measured.json"
    path.write_bytes(b'{"count":42}')
    initial = content.capture.identity(path, hash_small=False)
    monkeypatch.setattr(content.capture, "identity", lambda *a, **kw: {**initial, "size": initial["size"] + 1})
    identity, data = content.observe(path)
    assert data is None and "changed" in identity["hash_error"]


def test_task_methods_retain_measurement_and_optional_commitment(state):
    entry = {"requirement": "Count observations", "commitment": "Q3#10",
             "checks": [{"kind": "file", "path": "output.json", "json_value": "/n",
                         "json_equals": {"/group": "all"}}]}
    prepared = task_verification.prepare(state, [entry])
    assert prepared["requirements"][0]["commitment"] == "Q3#10"
    assert prepared["checks"][0]["json_value"] == "/n"
    assert prepared["checks"][0]["json_equals"] == {"/group": "all"}
    for invalid in (None, "", 7):
        prepared = task_verification.prepare(state, [dict(entry, commitment=invalid)])
        assert "commitment" not in prepared["requirements"][0] and len(prepared["checks"]) == 1


@pytest.mark.parametrize("fields", [
    {"json_value": 999}, {"json_value": "/a~bad"}, {"json_equals": []},
    {"json_equals": {}}, {"json_equals": {"/n": float("nan")}}, {"value": 999},
])
def test_task_methods_reject_invalid_selectors_and_self_reported_numbers(state, fields):
    with pytest.raises(task_verification.VerificationError):
        task_verification.prepare(state, [{
            "requirement": "observe sample count",
            "checks": [{"kind": "file", "path": "raw.json", **fields}],
        }])


def test_conditional_observation_distinguishes_trigger_and_result(state):
    prepared = task_verification.prepare(state, [{
        "requirement": "For fewer than 200 samples report the fallback as well",
        "commitment": "Q3#10",
        "when": {"path": "primary.json", "json_value": "/n", "below": 200},
        "checks": [{"kind": "file", "path": "fallback.json", "json_equals": {"/ran": True}}],
    }])
    entry, = prepared["requirements"]
    result, trigger = prepared["checks"]
    assert entry["check_names"] == [result["id"]]
    assert entry["condition"] == {"check_name": trigger["id"], "below": 200}
    assert trigger["path"] == "primary.json" and trigger["json_value"] == "/n"
    assert result["path"] == "fallback.json" and result["json_equals"] == {"/ran": True}
    assert not result["required"] and not trigger["required"]


@pytest.mark.parametrize("threshold,method", [
    (True, {"kind": "file", "path": "fallback.json", "json_value": "/count"}),
    (200, {"kind": "check", "command": "echo 123"}),
    (200, {"kind": "file", "path": "fallback.json"}),
])
def test_condition_only_accepts_numeric_threshold_and_readonly_result(state, threshold, method):
    with pytest.raises(task_verification.VerificationError, match="when"):
        task_verification.prepare(state, [{
            "requirement": "fallback", "when": {"path": "primary.json", "json_value": "/count", "below": threshold},
            "checks": [method],
        }])


def test_agreement_compares_the_two_result_values_excluding_trigger(state):
    entry = {"requirement": "Cross-check the two organized counts when the sample is small",
             "agree": True, "when": {"path": "primary.json", "json_value": "/n", "below": 200},
             "checks": [{"kind": "file", "path": p, "json_value": "/strata/organized"}
                        for p in ("primary.json", "diagnostics.json")]}
    result = task_verification.prepare(state, [entry])
    row, = result["requirements"]
    assert row["agree"] is True
    assert row["check_names"] == [m["id"] for m in result["checks"][:2]]
    assert row["condition"]["check_name"] == result["checks"][2]["id"]


@pytest.mark.parametrize("others", [
    [], [{"kind": "file", "path": "source.json ", "json_value": "/n"}],
    [{"kind": "file", "path": "other.json", "json_equals": {"/n": 7}}],
    [{"kind": "check", "command": "echo 7"}],
])
def test_agreement_rejects_missing_duplicate_or_unmeasured_sources(state, others):
    with pytest.raises(task_verification.VerificationError, match="agree"):
        task_verification.prepare(state, [{
            "requirement": "compare counts", "agree": True,
            "checks": [{"kind": "file", "path": "source.json", "json_value": "/n"}, *others],
        }])
