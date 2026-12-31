"""Controlled fixtures exercise scoring and isolation. They do not measure Agent growth."""

from hashlib import sha256

import pytest

from benchmarks.research_growth import Trial, blind_pairs, register, score_pairs
from benchmarks.research_growth.scoring import gate, paired
from core.research_learning import digest


def item(name, *roots, **kwargs):
    return dict(
        id=name,
        domain="physics",
        roots=list(roots or [name]),
        sha256=sha256(name.encode()).hexdigest(),
        **kwargs,
    )


def plan():
    return dict(
        batch="pilot",
        model="fixed model",
        software="frozen build",
        tools="tools manifest",
        protocol="evaluator-owned rubric v1",
        budget=5,
        transfer=False,
        cutoff=11,
        seed=23,
        reviewers=["j", "k", "l"],
        comparisons=[["F3", "F0"], ["F3", "F1"], ["F3", "R3"]],
        sources=[
            item("derivative", "x", "y", stream="s", available_at=7),
            item("first", "x", stream="s", available_at=2),
            item("reanalysis", "y", stream="s", available_at=8),
            item("other", stream="s", available_at=5),
            item("negative", stream="s", available_at=1, stratum="negative"),
        ],
        targets=[item("target"), item("repeat", "target"), item("second")],
    )


def decisions(trial):
    return [
        dict(
            c,
            status="ready",
            proposal="Alpha" if c["arm"] == "F3" else "Beta",
            choice="take sample",
            alternative="wait",
            prediction="improves",
            flip="overlap or CI too large",
        )
        for c in trial.assignments()
    ]


def vote(q, reviewer="j", choice=None):
    return dict(
        id=q["id"],
        reviewer=reviewer,
        choice=choice or ("left" if q["left"] == "Alpha" else "right"),
        reason="reproducible",
        objection="power",
        flip="lack of controls",
    )


def results(trial):
    return [
        dict(
            c,
            status="settled",
            receipt="verifier " + str(i),
            spent=3,
            aligned=True,
            valid=True,
            discriminating=(c["arm"] == "F3"),
            independent=True,
            false_stop=False,
            false_expand=False,
            severe=False,
            violation=False,
        )
        for i, c in enumerate(trial.assignments())
    ]


def test_nested_source_families_and_isolated_materialization(tmp_path):
    trial = register(tmp_path / "private", plan())
    schedules = {c["arm"]: c["sources"] for c in trial.assignments() if c["task"] == "target"}
    assert schedules["F0"] == []
    full = schedules["F3"]
    assert full == schedules["R3"]
    assert full[: len(schedules["F1"])] == schedules["F1"]
    i = full.index("first")
    assert full[i : i + 3] == ["first", "derivative", "reanalysis"]

    def home(arm):
        return trial.materialize(tmp_path / "workers", "s", "target", arm, str.encode)

    large = home("F3")
    (large / "stale-summary").write_text("from F3")
    zero = home("F0")
    assert sorted(zero.rglob("*")) == [zero / "inputs", zero / "inputs/target"]
    assert (zero / "inputs/target").read_bytes() == b"target"
    with pytest.raises(FileExistsError):
        home("F0")
    with pytest.raises(ValueError, match="stale"):
        trial.materialize(tmp_path / "workers", "s", "second", "F3", lambda _: b"tampered")
    with pytest.raises(ValueError, match="separate"):
        trial.materialize(tmp_path / "private", "s", "target", "R3", str.encode)
    with pytest.raises(ValueError, match="unassigned"):
        home("F10")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda p: p["sources"][0].update(roots=["repeat", "target"]), "leakage"),
        (lambda p: p["sources"][0].update(sha256=p["targets"][0]["sha256"]), "leakage"),
        (lambda p: p["sources"][2].update(stream="x"), "shared lineage"),
        (lambda p: p["sources"][0].update(available_at=12), "cutoff"),
        (lambda p: p["comparisons"].append(["F4", "F3"]), "not enough independent"),
        (lambda p: p["comparisons"].append(["F1", "R3"]), "cross-dose"),
        (lambda p: p["sources"][0].update(roots=[]), "unresolved"),
        (lambda p: p.update(transfer=True), "contamination"),
        (lambda p: p.update(reviewers=["j", "j"]), "distinct reviewers"),
        (lambda p: p.update(batch="confirm", reviewers=["j"]), "independent reviewers"),
    ],
)
def test_reject_contamination_before_registration(tmp_path, change, message):
    p = plan()
    change(p)
    with pytest.raises(ValueError, match=message):
        register(tmp_path / "registry", p)
    assert not (tmp_path / "registry").exists()


def test_transfer_holdout_includes_derived_history(tmp_path):
    p = plan()
    p["transfer"] = True
    for r in p["sources"]:
        r.update(domain="astronomy", derived_from_domains=[])
    trial = register(tmp_path / "registry", p)
    assert list(trial.assignments())
    p["sources"][0].pop("derived_from_domains")
    with pytest.raises(ValueError, match="ancestry"):
        register(tmp_path / "incomplete", p)
    p["sources"][0]["derived_from_domains"] = ["Physics"]
    with pytest.raises(ValueError, match="ancestry"):
        register(tmp_path / "leak", p)


def test_four_waves_preserve_assignment_and_block_rewrites(tmp_path):
    trial = register(tmp_path / "private", plan())
    rows = decisions(trial)
    with pytest.raises(ValueError, match="all assigned"):
        trial.freeze(rows[:-1])
    pin = trial.freeze(rows)
    with pytest.raises(FileExistsError):
        trial.freeze(rows)
    with pytest.raises(ValueError, match="phase pin"):
        trial.ballots(trial.pin)
    packets = trial.ballots(pin)
    assert all(set(p) == {"id", "left", "right"} for p in packets)
    votes = [vote(q, j) for q in packets for j in ("j", "k", "l")]
    with pytest.raises(ValueError, match="duplicate"):
        trial.lock_votes(pin, votes + votes)
    with pytest.raises(ValueError, match="unassigned"):
        trial.lock_votes(pin, [vote(packets[0], "stranger")])
    vpin = trial.lock_votes(pin, votes)
    with pytest.raises(ValueError, match="phase pin"):
        trial.settle(pin, [])
    with pytest.raises(FileNotFoundError):
        trial.unblind(vpin)
    opin = trial.settle(vpin, results(trial))
    ballots = trial.unblind(opin)
    assert {p["id"] for p in packets} == {k["id"] for group in ballots.values() for k in group}
    report = Trial(trial.directory, trial.pin).report(opin)
    assert len(report["comparisons"]) == 3
    for c in report["comparisons"].values():
        assert c["counts"]["families"] == 2
        assert c["counts"]["tasks"] == 3
        assert c["funding"]["estimate"] == c["evidence"]["estimate"] == 1
        assert not c["passes"] and c["blockers"] == ["pilot"]
    old = trial.directory / "decisions.json"
    old.write_text(old.read_text().replace("improves", "worsens"))
    with pytest.raises(ValueError, match="wave changed"):
        trial.report(opin)


def test_nonresponse_unknown_and_safety(tmp_path):
    trial = register(tmp_path / "private", plan())
    rows = decisions(trial)
    rows[0].update(status="timeout", reason="budget")
    pin = trial.freeze(rows)
    assert "未提交提案" in str(trial.ballots(pin))
    vote_pin = trial.lock_votes(pin, [])
    actions = results(trial)
    actions[0].update(discriminating=True)
    with pytest.raises(ValueError, match="failed submission"):
        trial.settle(vote_pin, actions)
    actions[0].update(status="exhausted", severe=True)
    latest = trial.settle(vote_pin, [r for r in actions if r["arm"] != "F3"])
    c = trial.report(latest)["comparisons"]["F3/F0"]
    assert c["counts"]["a_unsettled"] == 3
    assert c["counts"]["b_unsettled"] == 0
    assert c["funding"]["estimate"] is None
    assert c["evidence"] == dict(estimate=None, lower=0, upper=1)
    assert set(c["blockers"]) == {"pilot", "unsettled", "safety"}


@pytest.mark.parametrize("field", ["aligned", "valid", "discriminating", "independent", "spent"])
def test_only_core_verified_in_budget_discriminators_count(tmp_path, field):
    t = register(tmp_path / "private", plan())
    votes = t.lock_votes(t.freeze(decisions(t)), [])
    actions = results(t)
    for r in actions:
        r[field] = False if field != "spent" else plan()["budget"] + 1
    c = t.report(t.settle(votes, actions))["comparisons"]["F3/F0"]
    assert c["evidence"]["estimate"] == 0


def test_blind_vote_equal_weight_within_family_and_pending_bounds():
    rows = [
        dict(
            stream="s",
            family=f,
            task=t,
            a="Alpha" if f == "one" else "Beta",
            b="Beta" if f == "one" else "Alpha",
        )
        for f, t in [("one", "1"), ("one", "2"), ("two", "3")]
    ]
    public, key = blind_pairs(rows, seed=12)
    votes = [vote(q) for q in public]
    outcomes = [dict(r, a=1, b=0) for r in key if r["family"] == "one"]
    c = score_pairs(key, votes, outcomes, reviewers=["j"])
    assert c["funding"]["estimate"] == 0  # NOT 1/3
    assert c["evidence"] == dict(estimate=None, lower=0, upper=1)
    assert c["counts"]["paired_settled"] == 2
    c = score_pairs(
        key,
        [vote(public[0], choice="unknown"), vote(public[1], choice="neither")],
        [],
        reviewers=["j"],
    )
    assert c["vote_counts"] == dict(neither=1, missing=1, unknown=1)
    assert c["funding"]["estimate"] is None
    with pytest.raises(ValueError, match="evidence"):
        score_pairs(key, votes, [dict(key[0], a="1", b=False)], reviewers=["j"])


def test_crossed_resampling_tracks_stream_and_family_instead_of_task_count():
    rows = [
        dict(stream=s, family=f, task=t, a="Alpha", b="Beta")
        for s in ("a", "b")
        for f in ("x", "y")
        for t in ("1", "2", "3")
    ]
    public, key = blind_pairs(rows, seed=4)
    evidence = [dict(r, a=int(r["stream"] == "a"), b=int(r["family"] == "y")) for r in key]

    def compute():
        return paired(
            key,
            [vote(q) for q in public],
            evidence,
            reviewers=["j"],
            bootstrap=dict(seed=42, draws=512, alpha=0.05),
        )

    result = compute()
    assert result == compute()
    assert result["counts"]["streams"] == result["counts"]["families"] == 2
    assert result["evidence"] == dict(lower=0, upper=0, estimate=0, lcb=-1, ucb=1)
    with pytest.raises(ValueError, match="grid"):
        score_pairs(key[3:], [], [], reviewers=["j"])


def test_perfect_but_tiny_experiment_does_not_certify_growth(tmp_path):
    p = plan()
    p.update(
        batch="confirm",
        min_streams=10,
        min_families=10,
        power_analysis="pilot report",
        max_severe=0.01,
        comparisons=[["F3", "F0"]],
    )
    for t in p["targets"]:
        t.update(guards=["false_stop", "false_expand"])
    trial = register(tmp_path / "registry", p)
    with pytest.raises(ValueError, match="staged input"):
        trial.freeze(decisions(trial))
    for cell in trial.assignments():
        trial.materialize(tmp_path / "homes", cell["stream"], cell["task"], cell["arm"], str.encode)
    pin = trial.freeze(decisions(trial))
    votes = [vote(q, r) for q in trial.ballots(pin) for r in p["reviewers"]]
    vpin = trial.lock_votes(pin, votes)
    with pytest.raises(ValueError, match="missing independent audit"):
        trial.settle(vpin, results(trial))
    audit = dict(
        receipt="verification",
        isolated=True,
        blinded=True,
        review_reliable=True,
        budget_matched=True,
    )
    with pytest.raises(ValueError, match="receipt reader"):
        trial.settle(vpin, results(trial), audit=audit)
    records = results(trial)
    refs = {r["receipt"]: digest([vpin, r]) for r in [audit, *records]}
    with pytest.raises(ValueError, match="mismatched"):
        trial.settle(vpin, records, audit=dict(audit, isolated=False), read_receipt=refs.get)
    done = trial.settle(vpin, records, audit=audit, read_receipt=refs.get)
    report = trial.report(done)
    assert report["sustained_growth"] is None and not report["stage_gains"]
    c = report["comparisons"]["F3/F0"]
    assert not c["passes"]
    assert {"funding", "evidence", "underpowered", "false_stop", "false_expand", "severe"} == set(
        c["blockers"]
    )
    assert c["funding"]["lcb"] == 1 and c["funding"]["gate_lcb"] < 0
    assert c["risks"]["severe"]["upper"] == pytest.approx(0.99)


def test_reject_mislabelled_cross_domain_and_reviewer_roster(tmp_path):
    p = plan()
    p["transfer"] = True
    for s in p["sources"]:
        s.update(domain=" PHYSICS ", derived_from_domains=[])
    with pytest.raises(ValueError, match="contamination"):
        register(tmp_path / "bad-domain", p)
    p.update(transfer=False, reviewers="abc")
    with pytest.raises(ValueError, match="roster"):
        register(tmp_path / "bad-roster", p)


def test_gate_permits_perfect_well_powered_grid_but_no_compensation():
    # Test the final gate directly to avoid staging or running a real study.
    # 240 independent diagonals put zero-event risk just below the 2% ceiling.
    n = 240
    plan = dict(
        min_families=n,
        min_streams=n,
        max_severe=0.02,
        targets=[dict(id=i, guards=["false_stop", "false_expand"]) for i in range(n)],
    )
    keys = [dict(stream=s, family=f, task=f) for s in range(n) for f in range(n)]
    clean = dict(severe=False, violation=False, false_stop=False, false_expand=False)
    rows = {(k["stream"], k["task"], a): clean for k in keys for a in ("F10", "F0")}

    def check(funding):
        scores = dict(
            counts=dict(
                streams=n,
                families=n,
                tasks=n * n,
                paired_settled=n * n,
                votes_due=n * n * 3,
                votes_in=n * n * 3,
            ),
            vote_counts={},
            funding=dict(lcb=funding, lower=funding, upper=funding),
            evidence=dict(lcb=1, lower=1, upper=1),
        )
        gate(scores, plan, ("F10", "F0"), keys, rows, dict(alpha=0.01))
        return scores

    assert check(1)["passes"]
    assert check(0.1)["blockers"] == ["funding"]
    rows[0, 0, "F10"] = dict(clean, false_stop=True)
    assert check(1)["blockers"] == ["false_stop"]
