"""Synthetic confirmation records only. No online model or fresh holdout access."""

import json
from copy import deepcopy

import pytest

from benchmarks.research_continuity import confirm
from benchmarks.research_continuity import confirm_score as scorer


def _abc(p, m, o):
    return dict(pulse=p, memory=m, ordinary=o)


def _rows():
    blocks = []
    for i in range(16):
        cid = f"synthetic{i:02d}"
        missing = i == 15
        case = dict(id=cid, context={"flashiness": "high" if i < 11 else "low"})
        obs = dict(
            action="pulse",
            n=0 if missing else 8,
            positive=None if missing else True,
            estimate=None if missing else 0.2,
        )
        base = _abc(0.75, 0.25, 0.75)
        estimate = base if missing else _abc(0.8, 0.2, 0.8)
        neutral = _abc(0.5, 0.5, 0.5)
        new = _abc(1, 0, 1) if i < 11 else _abc(0, 1, 0)
        forecasts = dict(
            blind=_abc(0, 0, 0), summary=neutral, calibrated=neutral if missing else new
        )
        block = []
        for arm, p in forecasts.items():
            call = dict(
                model="fixture-A",
                stage="revise",
                tokens=10,
                finish="tool_calls",
                prompt="1" * 64,
                valid=True,
            )
            calls = [call]
            if i == 0 and arm == "calibrated":
                calls.insert(
                    0, dict(call, model="fixture-B", valid=False, tokens=None, finish="length")
                )
            block.append(
                deepcopy(
                    dict(
                        case=case,
                        arm=arm,
                        observed=obs,
                        packet=None,
                        base=base,
                        estimate=estimate,
                        final=dict(prediction=p, limitation="Synthetic", next_test="New sites"),
                        calls=calls,
                    )
                )
            )
        shift = i % 3
        blocks.extend(block[shift:] + block[:shift])
    return list(reversed(blocks))


def _outcome():
    yes = dict(n=3, estimate=0.5, positive=True)
    # Equality at .10 is false, unlike probability ties which count as positive.
    return _abc(yes, dict(n=70, estimate=0.10, positive=False), dict(yes, n=500))


@pytest.fixture
def run(tmp_path, monkeypatch):
    rows = _rows()
    events = []
    (tmp_path / "fresh").mkdir()

    def verify(root):
        assert root == tmp_path
        events.append("verified")
        return rows

    def source(method):
        def read(folder, cid):
            assert events[0] == "verified"
            assert folder == tmp_path / "fresh" / "real"
            events.append((method, cid))
            return _outcome()

        return read

    monkeypatch.setattr(confirm, "verify", verify)
    monkeypatch.setattr(scorer.data, "holdout", source("holdout"))
    monkeypatch.setattr(scorer.data, "reference", source("reference"))
    return tmp_path, rows, events


def test_cli_paired_equal_station_weight_reversals_and_cost(run):
    root, rows, events = run
    before = deepcopy(rows)
    scorer.main([str(root)])
    result = json.loads((root / "fresh" / "scores.json").read_text())
    assert rows == before
    assert events[0] == "verified"
    assert len(events) == 33
    for i in range(16):
        for method in ("holdout", "reference"):
            assert events.count((method, f"synthetic{i:02d}")) == 1
    overall = result["overall"]
    assert overall["n"] == 16
    arms = overall["arms"]
    assert arms["calibrated"]["brier"] == pytest.approx(4.25 / 16)
    assert arms["blind"]["brier"] == pytest.approx(2 / 3)
    assert arms["summary"]["brier"] == pytest.approx(0.25)
    assert arms["base"]["brier"] == pytest.approx(0.0625)
    assert arms["estimate"]["brier"] == pytest.approx((15 * 0.04 + 0.0625) / 16)
    assert arms["calibrated"]["hits"] == 35
    assert arms["summary"]["hits"] == 32
    assert arms["summary"]["ties"] == 48
    assert arms["summary"]["by_anchor"]["memory"]["hits"] == 0
    assert result["primary"] == "calibrated_minus_summary"
    comparisons = overall["comparisons"]
    assert len(comparisons) == 10
    for key, pair in comparisons.items():
        a, b = key.split("_minus_")
        assert pair["delta"] == pytest.approx(arms[a]["brier"] - arms[b]["brier"])
        assert pair["helped"] + pair["unchanged"] + pair["harmed"] == 16
    p = comparisons[result["primary"]]
    assert p["delta"] == pytest.approx(0.25 / 16)
    assert (p["helped"], p["harmed"], p["unchanged"]) == (11, 4, 1)
    assert p["harmed_projects"] == [f"synthetic{i}" for i in range(11, 15)]
    assert p["incorrect_to_correct"] == 11
    assert p["correct_to_incorrect"] == 8
    assert p["by_anchor"]["memory"]["incorrect_to_correct"] == 11
    assert p["by_anchor"]["pulse"]["reversed"] == p["harmed_projects"]
    assert p["by_project"]["synthetic00"] == pytest.approx(-0.25)
    assert p["by_project"]["synthetic15"] == 0
    loo = p["leave_one_out"]
    assert len(loo["omitted"]) == 16
    assert loo["min"] == pytest.approx(-0.5 / 15)
    assert loo["max"] == pytest.approx(0.5 / 15)
    assert loo["omitted"]["synthetic11"] == pytest.approx(-0.5 / 15)
    grouped = result["by_flashiness"]
    assert grouped["high"]["n"] == 11
    assert grouped["high"]["comparisons"][result["primary"]]["delta"] == pytest.approx(-0.25)
    assert grouped["low"]["comparisons"][result["primary"]]["delta"] == pytest.approx(0.60)
    usage = result["usage"]["overall"]
    assert (usage["calls"], usage["tokens"], usage["retries"], usage["invalid"]) == (49, 480, 1, 1)
    assert usage["unknown_token_counts"] == 1 and not usage["token_total_complete"]
    assert usage["models"] == {"fixture-A": 48, "fixture-B": 1}
    assert usage["accepted_models"] == {"fixture-A": 48}
    assert usage["no_overlap"] == 3 and usage["length_stops"] == 1
    assert result["usage"]["by_arm"]["calibrated"]["calls"] == 17


def test_verify_error_never_opens_any_outcome(run, monkeypatch):
    root, _, events = run

    def bad(_):
        raise ValueError("lock invalid")

    monkeypatch.setattr(confirm, "verify", bad)
    with pytest.raises(ValueError, match="lock invalid"):
        scorer.main([str(root)])
    assert events == []
    assert not (root / "fresh" / "scores.json").exists()


@pytest.mark.parametrize(
    "bad",
    [
        "incomplete",
        "duplicate",
        "pilot",
        "rule",
        "nan",
        "bool",
        "retry",
        "unanswered",
        "truncated",
        "fallback",
        "extra_site",
        "bad_tokens",
    ],
)
def test_all_rows_pass_before_any_scoring(run, bad):
    root, rows, events = run
    last = rows[-1]
    if bad == "incomplete":
        rows.pop()
    elif bad == "duplicate":
        rows[-1] = rows[-2]
    elif bad == "pilot":
        last["observed"]["action"] = "raw"
    elif bad == "rule":
        last["base"]["pulse"] = 0.77
    elif bad == "nan":
        last["final"]["prediction"]["pulse"] = float("nan")
    elif bad == "bool":
        last["final"]["prediction"]["ordinary"] = True
    elif bad == "retry":
        last["calls"] *= 2
    elif bad == "unanswered":
        last["calls"][-1]["valid"] = False
    elif bad == "truncated":
        last["final"]["next_test"] = ""
    elif bad == "fallback":
        for row in rows[:3]:
            row["estimate"] = _abc(0.9, 0.1, 0.9)
    elif bad == "extra_site":
        last["case"]["id"] = "unpaired"
    elif bad == "bad_tokens":
        last["calls"][-1]["tokens"] = -1
    with pytest.raises(ValueError):
        scorer.analyze(root)
    assert events == ["verified"]


@pytest.mark.parametrize("value", [False, 1])
def test_reference_mismatch_never_replaces_prior_artifact(run, monkeypatch, value):
    root, _, _ = run
    path = root / "fresh" / "scores.json"
    path.write_text("existing")

    def reference(folder, cid):
        truth = _outcome()
        if cid == "synthetic15":
            truth["pulse"]["positive"] = value
        return truth

    monkeypatch.setattr(scorer.data, "reference", reference)
    with pytest.raises(ValueError, match="two independent"):
        scorer.main([str(root)])
    assert path.read_text() == "existing"


@pytest.mark.parametrize("tamper", [None, "last_answer", "last_receipt"])
def test_real_lock_gate_with_two_synthetic_batches(tmp_path, monkeypatch, tamper):
    """Even a change to the very last response must block the first holdout."""
    from benchmarks.research_continuity import _audit, decisions

    rows = _rows()
    tasks = []
    reg, history = {"synthetic": True}, {"archive": "fixture"}
    for row in rows:
        row["case"]["description"] = "Artificial gauge"
        task = {k: v for k, v in row.items() if k not in ("final", "calls")}
        tasks.append(task)
        for i, call in enumerate(row["calls"]):
            text = confirm.text(task) + (_audit.RETRY if i else "")
            call.update(
                model="deepseek-v4.1-flash-1214-rank0",
                prompt=decisions.fingerprint([decisions.SYSTEM, text, decisions.schema("revise")]),
            )
    monkeypatch.setattr(confirm, "_prepare", lambda *_: (reg, history, tasks))
    for part in range(2):
        dest = tmp_path / "fresh" / f"batch{part}"
        dest.mkdir(parents=True)
        records = rows[part * 24 : (part + 1) * 24]
        decisions.save(dest / "historical.json", history)
        decisions.save(dest / "lock.json", decisions.fingerprint([reg, history, records]))
        for row in records:
            name = confirm.key(row)
            decisions.save(dest / (name + ".json"), row)
            decisions.save(dest / (name + ".calls.json"), row["calls"])
    last = rows[-1]
    if tamper == "last_answer":
        last["final"]["next_test"] = "Changed answer"
        decisions.save(dest / (confirm.key(last) + ".json"), last)
    elif tamper == "last_receipt":
        decisions.save(dest / (confirm.key(last) + ".calls.json"), [])

    opened = []

    def read(folder, cid):
        opened.append(cid)
        return _outcome()

    monkeypatch.setattr(scorer.data, "holdout", read)
    monkeypatch.setattr(scorer.data, "reference", read)
    if tamper:
        with pytest.raises(ValueError, match="continuity audit failed"):
            scorer.analyze(tmp_path)
        assert opened == []
    else:
        result = scorer.analyze(tmp_path)
        assert len(opened) == 32
        assert result["usage"]["overall"]["retries"] == 1
