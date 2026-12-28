"""Selected advisory witnesses must still be valid after the last check."""
import pytest

from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_060_natural_task_verification import (
    _state, _close, _assert_frozen, _raw_and_clean, TASK,
)
from nodes.experiment.tools import finish, ledger


@pytest.mark.parametrize("task", [TASK, "Write independent.txt containing exactly stable."])
@pytest.mark.parametrize("kind", ["file", "glob"])
@pytest.mark.parametrize("command_first", [False, True], ids=["observation_first", "command_first"])
@pytest.mark.parametrize("mutation", ["unchanged", "other", "overwrite", "delete"])
def test_witness_at_close(tmp_path, monkeypatch, kind, command_first, mutation, task):
    state = _state(tmp_path, task=task)
    led = ledger.open_ledger(state, write=True)
    selected = _produce(state, led, "build/result.txt", b"49\n")
    other = _produce(state, led, "build/result_alt.txt", b"51\n", action_id="second")
    independent = _produce(state, led, "build/independent.txt", b"stable", action_id="third")
    witness = ({"kind": "file", "path": str(selected)} if kind == "file" else
               {"kind": "glob", "pattern": str(selected.parent / "result*.txt"), "min_count": 1})
    checker = {"kind": "check", "command": "echo inspected", "expect_exit": 0}
    methods = [checker, witness] if command_first else [witness, checker]
    methods.append({"kind": "file", "path": str(independent)})
    calls = []

    async def runner(state, ob):
        calls.append(ob["command"])
        if mutation == "overwrite":
            selected.write_bytes(b"forged")
        elif mutation == "delete":
            selected.unlink()
        elif mutation == "other":
            other.write_bytes(b"changed unselected")
        return {"exit_code": 0, "executed": True, "stdout_tail": "inspected", "stderr_tail": ""}

    monkeypatch.setattr(finish, "_check_runner", runner)
    result = _close(state, [{"requirement": task, "checks": methods}])
    # Losing an optional witness and losing the requested output differ,
    # even when both are read by the same optional method.
    impacted = mutation in {"overwrite", "delete"}
    _assert_frozen(state, result, "partial" if task == TASK and impacted else "success")
    _, clean = _raw_and_clean(state, result)
    evaluation = clean["evaluation"]
    rows = {row["name"]: row for row in evaluation["checks"]}
    item = rows[f"task_verification_{int(command_first)}"]
    cmd = rows[f"task_verification_{int(not command_first)}"]
    invalidated = [row["path"] for row in led.records()
                   if row["kind"] == "output_identity_invalidated"]
    assert calls == [checker["command"]]
    assert cmd["evidence"]["exit_code"] == 0
    assert item["source"] == "model_interpretation" and not item["required"]
    assert evaluation["required_total"] == 0 and rows["task_verification_2"]["passed"]
    assert item["passed"] is (not impacted)
    if kind == "glob":
        assert str(other) not in item["evidence"].get("selected", [])
    if impacted:
        assert item.get("gap")
        assert invalidated.count(str(selected)) == 1
    else:
        assert str(selected) not in invalidated
    assert str(independent) not in invalidated


@pytest.mark.parametrize("task", [TASK, "Write result.json."])
@pytest.mark.parametrize("kind", ["file", "glob"])
def test_failed_json_read_cannot_poison_an_unchanged_file(tmp_path, monkeypatch, kind, task):
    state = _state(tmp_path, task=task)
    led = ledger.open_ledger(state, write=True)
    data = _produce(state, led, "build/result.json", b'{"n":49}')
    monkeypatch.setattr(finish.content_verification, "MAX_BYTES", 4)
    witness = ({"kind": "file", "path": str(data)} if kind == "file" else
               {"kind": "glob", "pattern": str(data.parent / "*.json"), "min_count": 1})

    async def runner(state, ob):
        return {"exit_code": 0, "executed": True}

    monkeypatch.setattr(finish, "_check_runner", runner)
    methods = [witness, {"kind": "check", "command": "echo inspected"},
               {"kind": "file", "path": str(data), "json_value": "/n"}]
    result = _close(state, [{"requirement": task, "checks": methods}])
    _assert_frozen(state, result, "partial" if task == TASK else "success")
    _, clean = _raw_and_clean(state, result)
    rows = {row["name"]: row for row in clean["evaluation"]["checks"]}
    failed = rows["task_verification_2"]
    assert not failed["passed"] and failed["evidence"]["identity_now"]["hash_error"]
    assert rows["task_verification_0"]["passed"]
    assert not any(r["kind"] == "output_identity_invalidated" for r in led.records())


@pytest.mark.parametrize("task", [TASK, "Write first.txt containing exactly 49 followed by a newline."])
def test_unchanged_old_file_does_not_prove_a_retargeted_alias(tmp_path, monkeypatch, task):
    state = _state(tmp_path, task=task)
    led = ledger.open_ledger(state, write=True)
    first = _produce(state, led, "build/first.txt", b"49\n")
    second = _produce(state, led, "build/second.txt", b"93\n")
    target = first
    resolve = finish._obligations.resolve_path
    alias = "current-result.txt"

    def mapped(current, path):
        return target if path == alias else resolve(current, path)

    async def runner(state, ob):
        nonlocal target
        target = second
        return {"exit_code": 0, "executed": True}

    monkeypatch.setattr(finish._obligations, "resolve_path", mapped)
    monkeypatch.setattr(finish, "_check_runner", runner)
    methods = [{"kind": "file", "path": alias}, {"kind": "check", "command": "echo inspected"},
               {"kind": "file", "path": str(first)}, {"kind": "file", "path": str(second)}]
    result = _close(state, [{"requirement": task, "checks": methods}])
    _assert_frozen(state, result, "partial" if task == TASK else "success")
    _, clean = _raw_and_clean(state, result)
    rows = {row["name"]: row for row in clean["evaluation"]["checks"]}
    assert target == second
    assert not rows["task_verification_0"]["passed"] and rows["task_verification_0"].get("gap")
    assert rows["task_verification_2"]["passed"] and rows["task_verification_3"]["passed"]
    assert not any(r["kind"] == "output_identity_invalidated" for r in led.records())
