"""No network or model. Controlled failures in longitudinal and time-replication gates."""

from hashlib import sha256

import pytest

from benchmarks.research_growth import register, register_paths, replicate
from benchmarks.research_growth.paths import _randomization
from benchmarks.research_growth.trial import _stage_gains
from core.research_learning import digest


def h(text):
    return sha256(text.encode()).hexdigest()


def plan(tag="a", n=1, sequential=True):
    def record(name, **fields):
        key = tag + name
        return dict(id=key, domain="simulation", roots=[key], sha256=h(key), **fields)

    spec = dict(
        batch="pilot",
        seed=7,
        model="m",
        tools="tools",
        software="s",
        protocol="v1",
        budget=6,
        cutoff=20,
        transfer=False,
        custodian="operator-" + tag,
        sources=[
            record(f"o{i}-{j}", step=j, stream=f"s{i}", available_at=1)
            for i in range(n)
            for j in (1, 2)
        ],
        targets=[record("probe")],
        reviewers=["judge"],
        comparisons=[["F2", "F0"], ["F2", "F1"], ["F2", "R2"]],
    )
    if sequential:
        spec.update(caps=[3, 5])
        spec["comparisons"].append(["F2", "Z2"])
    return spec


def choose(path, pin):
    return [
        dict(
            c,
            action="closed" if c["closed"] else "run",
            choice="check",
            alternative="defer",
            prediction="may reverse",
            flip="specific measurement",
        )
        for c in path.schedule(pin)
    ]


def result(c, winning="F"):
    raw = ":".join(c[k] for k in ("task", "arm"))
    row = dict(
        stream=c["stream"],
        task=c["task"],
        arm=c["arm"],
        status="settled",
        receipt="external-receipt-" + raw,
        spent=2,
        aligned=True,
        valid=True,
        independent=True,
        discriminating=c["arm"].startswith(winning),
        false_stop=False,
        false_expand=False,
        severe=False,
        violation=False,
    )
    if c.get("action") == "run":
        row["artifact"] = h(raw)
    elif "action" in c:
        row.update(status="failed", spent=0)
    return row


def seal(trial):
    decisions = [
        dict(
            row,
            status="ready",
            choice="invest",
            proposal="plan",
            prediction="improves",
            alternative="wait",
            flip="counterexample",
        )
        for row in trial.assignments()
    ]
    pin = trial.freeze(decisions)
    votes = [
        dict(
            id=r["id"],
            reviewer="judge",
            choice="tie",
            reason="same",
            objection="small",
            flip="more data",
        )
        for r in trial.ballots(pin)
    ]
    return trial.settle(trial.lock_votes(pin, votes), [result(c) for c in decisions])


def run(folder, p, winning="F"):
    path = register_paths(folder, p)
    pin = path.pin
    for _ in p["caps"]:
        rows = choose(path, pin)
        pin = path.record(path.choose(pin, rows), [result(c, winning) for c in rows])
    trial = path.probes(pin)
    return trial, seal(trial)


def test_assigned_prefixes_and_probe_ledger(tmp_path):
    trial, pin = run(tmp_path / "paths", plan())
    c = {row["arm"]: row["sources"] for row in trial.assignments()}
    assert c["F2"] == [h("ao0-1:F"), h("ao0-2:F")]
    assert c["F2"][:1] == c["F1"]
    assert c["R2"] == [h("ao0-1:R"), h("ao0-2:R")]
    assert c["Z2"] == c["F0"] == []
    rep = trial.report(pin)
    assert rep["paths"]["portfolio"]["F/R"]["lower"] == 1
    assert rep["paths"]["portfolio"]["F/R"]["randomization_p"] == 0.5
    assert "insufficient_paths" in rep["paths"]["blockers"]
    assert rep["sustained_growth"] is None
    path = tmp_path / "paths/result-1.json"
    path.write_text(path.read_text().replace("settled", "failed"))
    with pytest.raises(ValueError, match="wave changed"):
        trial.report(pin)


def test_no_branch_leakage_budget_violation_or_checkpoint_selection(tmp_path):
    path = register_paths(tmp_path / "paths", plan())
    rows = choose(path, path.pin)
    with pytest.raises(ValueError, match="every randomized"):
        path.choose(path.pin, rows[:-1])
    lock = path.choose(path.pin, rows)
    outcomes = [result(c) for c in rows]
    with pytest.raises(ValueError, match="leaked history"):
        path.record(lock, [dict(c, artifact=h("aprobe")) for c in outcomes])
    with pytest.raises(ValueError, match="leaked history"):
        path.record(lock, [dict(c, artifact=h("shared")) for c in outcomes])
    pin = path.record(lock, outcomes)
    with pytest.raises(ValueError, match="favorable checkpoint"):
        path.probes(pin)
    rows = choose(path, pin)
    raw = next(c for c in rows if c["arm"] == "R")
    full = next(c for c in rows if c["arm"] == "F")
    raw["sources"] = full["sources"]
    with pytest.raises(ValueError, match="contamination"):
        path.choose(pin, rows)
    rows = choose(path, pin)
    lock = path.choose(pin, rows)
    with pytest.raises(ValueError, match="budget exceeded"):
        path.record(lock, [dict(result(c), spent=4) for c in rows])


def test_early_stop_pending_and_harm_retained(tmp_path):
    path = register_paths(tmp_path / "paths", plan())
    rows = choose(path, path.pin)
    next(c for c in rows if c["arm"] == "F")["action"] = "stop"
    pin = path.record(path.choose(path.pin, rows), [result(c, "R") for c in rows])
    rows = choose(path, pin)
    stopped = next(c for c in rows if c["arm"] == "F")
    assert stopped["action"] == "closed"
    stopped["action"] = "run"
    with pytest.raises(ValueError, match="resumed"):
        path.choose(pin, rows)
    stopped["action"] = "closed"
    pin = path.record(path.choose(pin, rows), [result(c, "R") for c in rows if c["arm"] != "Z"])
    trial = path.probes(pin)
    info = trial.report(seal(trial))["paths"]
    assert "pending" in info["blockers"]
    assert info["portfolio"]["F/R"]["lower"] == -1
    assert info["portfolio"]["F/Z"]["lower"] == -0.5
    assert info["portfolio"]["F/Z"]["upper"] == 0
    assert info["totals"]["F"]["opportunities"] == 2
    assert info["totals"]["F"]["closed"] == 1
    assert not info["passes"]


def test_randomization_uses_disjoint_paths():
    assert _randomization([1, 1, 1], 42) == 0.125
    assert _randomization([1, -2, 0], 42) == 1
    assert _randomization([1] * 20, 42) == pytest.approx(1 / 20001)


def batch(folder, tag, prior=None, **kw):
    a = plan(tag + "A", sequential=False)
    b = plan(tag + "B")
    for p in [a, b]:
        p.update(custodian=tag, cutoff=10 if prior is None else 20)
        if prior:
            p["replicates"] = [pin for _, pin in prior]
        p.update(kw)
    trial = register(folder / "fixed", a)
    return [(trial, seal(trial)), run(folder / "paths", b)]


def test_repeat_requires_independent_new_sealed_inputs(tmp_path):
    first = batch(tmp_path / "first", "first")
    repeat = batch(tmp_path / "repeat", "later", first)
    result = replicate(first, repeat)
    assert not result["sustained_growth"]
    assert set(result["blockers"]) == {
        "initial_fixed",
        "repeat_fixed",
        "initial_paths",
        "repeat_paths",
    }
    with pytest.raises(ValueError, match="sealed trial"):
        replicate(first, [(dict(sustained_growth=True), "bad"), repeat[1]])
    with pytest.raises(ValueError, match="custodian"):
        replicate(first, first)
    bad = batch(tmp_path / "bad", "later", first, model="new")
    with pytest.raises(ValueError, match="protocol changed"):
        replicate(first, bad)
    old = batch(tmp_path / "overlap", "first", first, custodian="independent")
    with pytest.raises(ValueError, match="lineage shared"):
        replicate(first, old)
    unrelated = batch(tmp_path / "unrelated", "later", first, replicates=["unrelated"])
    with pytest.raises(ValueError, match="binding"):
        replicate(first, unrelated)


def test_formal_path_inputs_and_receipts_are_bound_to_actual_branch(tmp_path):
    p = plan()
    p.update(
        batch="confirm",
        reviewers=["r1", "r2", "r3"],
        power_analysis="frozen power",
        min_streams=10,
        min_families=10,
        max_severe=0.01,
    )
    p["targets"][0]["guards"] = ["false_stop", "false_expand"]
    path = register_paths(tmp_path / "registry", p)
    pin = path.pin
    outputs = {}

    def read(k):
        return outputs.get(k, k.encode())

    for step in (1, 2):
        rows = choose(path, pin)
        with pytest.raises(ValueError, match="staged input"):
            path.choose(pin, rows)
        homes = path.materialize(tmp_path / "workers", pin, read)
        for (s, a), home in homes.items():
            actual = sorted((home / "inputs").glob("source-*"))
            assert len(actual) == (step - 1 if a != "Z" else 0)
            if actual:
                assert actual[0].read_text() == f"ao0-1:{a}"
        before = path.choose(pin, rows)
        settled = [result(c) for c in rows]
        records = {c["receipt"]: digest([before, c]) for c in settled}
        with pytest.raises(ValueError, match="receipt reader"):
            path.record(before, settled)
        with pytest.raises(ValueError, match="mismatched"):
            path.record(
                before, [dict(c, independent=False) for c in settled], read_receipt=records.get
            )
        pin = path.record(before, settled, read_receipt=records.get)
        for c in settled:
            outputs[c["artifact"]] = (c["task"] + ":" + c["arm"]).encode()
    trial = path.probes(pin)
    folder = trial.materialize(tmp_path / "workers", "s0", "aprobe", "F1", read)
    assert sorted(x.name for x in (folder / "inputs").iterdir()) == ["source-00001", "target"]
    assert (folder / "inputs/source-00001").read_text() == "ao0-1:F"


def test_drop_on_held_out_opportunities_is_visible(tmp_path):
    trial, pin = run(tmp_path / "worse", plan(n=2), winning="R")
    result = trial.report(pin)["paths"]
    assert result["portfolio"]["F/R"]["observed_drop"]
    assert result["portfolio"]["F/R"]["randomization_p"] == 1
    assert "portfolio_R" in result["blockers"]


def test_training_risk_and_exhaustion_cannot_disappear(tmp_path):
    p = plan()
    path = register_paths(tmp_path / "paths", p)
    pin = path.pin
    for _ in p["caps"]:
        rows = choose(path, pin)
        receipts = [result(c) for c in rows]
        for r in receipts:
            if r["arm"] == "F":
                r.update(status="exhausted", severe=True)
        pin = path.record(path.choose(pin, rows), receipts)
    trial = path.probes(pin)
    report = trial.report(seal(trial))["paths"]
    assert "training_risk" in report["blockers"]
    assert report["totals"]["F"]["verified"] == report["totals"]["F"]["settled_families"] == 0


def test_repeat_cannot_reuse_prior_training_artifact_as_new_input(tmp_path):
    first = batch(tmp_path / "first", "first")
    new_a = plan("laterA", sequential=False)
    new_b = plan("laterB")
    for p in (new_a, new_b):
        p.update(custodian="later", cutoff=20, replicates=[pin for _, pin in first])
    new_a["sources"][0]["roots"] = [h("firstBo0-1:F")]
    trial = register(tmp_path / "repeat/fixed", new_a)
    second = [(trial, seal(trial)), run(tmp_path / "repeat/paths", new_b)]
    with pytest.raises(ValueError, match="lineage shared"):
        replicate(first, second)


def test_repeated_opportunity_does_not_multiply_verified_families(tmp_path):
    p = plan()
    for r in p["sources"]:
        r.update(roots=["one-input"])
    trial, done = run(tmp_path / "paths", p)
    stats = trial.report(done)["paths"]
    assert stats["totals"]["F"]["valid_tasks"] == 2
    assert stats["totals"]["F"]["verified"] == 1
    assert stats["portfolio"]["F/R"]["lower"] == 0.5


def test_added_checkpoint_cannot_be_hidden_by_favorable_early_results():
    arms = ["F0", "F3", "F10", "F20", "F30"]
    passed = {"F3/F0", "F10/F3", "F20/F10", "F10/F0", "F30/F0"}
    assert _stage_gains(arms[:-1], passed)
    assert not _stage_gains(arms, passed)
    assert _stage_gains(arms, passed | {"F30/F20"})
