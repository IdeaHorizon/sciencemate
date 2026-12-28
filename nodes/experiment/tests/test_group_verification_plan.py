"""Group syntax errors must not silently erase independent observations."""
from copy import deepcopy
from itertools import permutations

import pytest

from nodes.experiment.tools import task_verification as tv


@pytest.fixture
def state(monkeypatch):
    monkeypatch.setattr(tv.obligations, "task_source", lambda _: "Verify the supplied results.")
    monkeypatch.setattr(tv.obligations, "frozen", lambda _: [{"id": "task_verification_0"}])
    return object()


def group(*checks, **kw):
    return {"requirement": "inspect", "checks": list(checks), **kw}


def field(pointer):
    return {"kind": "file", "path": "table.json", "json_value": pointer}


def test_atomic_groups_keep_original_error_positions_and_unique_names(state):
    bad = group({"kind": "check", "command": "false"}, {**field("/count"), "agree": True})
    pair = group(field("/a"), field("/b"), agree=True)
    conditional = group(field("/other"), when={"path": "table.json", "json_value": "/n", "below": 4})
    for order in permutations([bad, pair, conditional]):
        request = list(order)
        before = deepcopy(request)
        plan = tv.prepare(state, request)
        assert before == request
        assert plan["submitted_groups"] == 3
        index = request.index(bad)
        assert [x["index"] for x in plan["skipped_groups"]] == [index]
        assert f"verification[{index}].checks[1]" in plan["issues"][0]
        assert f"verification[{index}].agree" in plan["issues"][0]
        assert len(plan["requirements"]) == 2
        ids = {m["id"] for m in plan["checks"]}
        assert len(ids) == len(plan["checks"]) == 4
        assert "task_verification_0" not in ids
        assert {m["json_value"] for m in plan["checks"]} == {"/n", "/a", "/b", "/other"}
        assert all(not m["required"] for m in plan["checks"])


@pytest.mark.parametrize("bad", [None, [], group({"kind": []}), group({"kind": {}}),
                                  group(field("/n"), agree="true"), group(field("not-a-pointer"))])
def test_invalid_json_shapes_do_not_abort_valid_siblings(state, bad):
    plan = tv.prepare(state, [bad, group(field("/one")), bad])
    assert len(plan["checks"]) == 1
    assert [row["index"] for row in plan["skipped_groups"]] == [0, 2]
    assert len(plan["issues"]) == 2


def test_global_limit_counts_conditions_and_malformed_groups_before_isolating(state):
    condition = {"path": "table.json", "json_value": "/n", "below": 4}
    request = [group(*([field("/one")] * 98)), group(field("/two"), when=condition)]
    assert len(tv.prepare(state, request)["checks"]) == 100
    with pytest.raises(tv.VerificationError, match="at most 100"):
        tv.prepare(state, request + [group({"kind": "invalid"})])
    with pytest.raises(tv.VerificationError, match="at most 100"):
        tv.prepare(state, [group(field("/a"))] * 101)
