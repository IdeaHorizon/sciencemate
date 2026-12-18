"""Entirely synthetic offline waves. Real outcomes and online runs are never opened."""

from __future__ import annotations

import json
import socket
from copy import deepcopy
from types import SimpleNamespace

import pytest

from benchmarks.research_continuity import _audit as audit
from benchmarks.research_continuity import analyze, transfer
from benchmarks.research_continuity import decisions as d
from benchmarks.research_continuity import real_data as data
from core.science_inference import _summary


def write(path, obj):
    path.write_text(json.dumps(obj, allow_nan=False))


def forecast(p):
    return dict.fromkeys(data.ANCHORS, p)


def weather_case(group, i):
    cid = ("dev" if group == "source" else "test") + f"{i + 1:02}"
    return dict(
        id=cid,
        partition=group,
        lineage="fixture" + cid,
        description="Fabricated gauge",
        context={"flashiness": "high" if i % 2 == 0 else "low"},
    )


def answer(case):
    i = int(case["id"][-2:]) - 1
    positive = i % 4 < 2 if case["partition"] == "source" else i != 0
    v = 0.3 if positive else -0.1
    return {
        k: dict(positive=x > 0.1, estimate=x, n=40)
        for k, x in zip((*data.ANCHORS, *data.OPEN), (v, v, v, 0.3, 0.0, 0.0), strict=True)
    }


def observed(folder, cid, action):
    if cid == "test10":
        return dict(action=action, n=0, estimate=None, positive=None)
    return dict(action=action, n=52, estimate=0.25, positive=True)


def packet_for(label, case, sources, path):
    if label not in ("half", "full"):
        return None
    context = case["context"]
    results = []
    for k in sorted(data.ANCHORS):
        test = dict(
            protocol=data.VERSION, metric=k, unit="difference", threshold=0.1, relation="gt"
        )
        nodes = []
        for s in sources[: audit.DOSES[label]]:
            if s["context"] != context:
                continue
            key = s["id"]
            measurement = dict(
                estimate=answer(s)[k]["estimate"], n=answer(s)[k]["n"], uncertainty=0.0
            )
            nodes.append(
                (dict(measurement=measurement, id=key, digest=key, local=False), (key, key, key))
            )
        actual = _summary(nodes, test, context)
        results.append(
            dict(
                test=test,
                **{
                    field: actual[field]
                    for field in (
                        "status",
                        "independent",
                        "supports",
                        "refutes",
                        "mixed",
                        "unclear",
                        "range",
                        "mean",
                    )
                },
            )
        )
    fixed = dict(context=context, results=results, uncertainty=transfer.NOTE)
    question = (
        {"title": "Pilot followup", "statement": "Could a flood reverse the trend?"}
        if label == "full"
        else None
    )
    receipt = dict(
        project_id=label + case["id"],
        mode="science",
        node_type="_curator",
        tokens=31,
        result_digest=d.fingerprint([label, case]),
        status="curated" if question else "unchanged",
        derived=int(bool(question)),
    )
    write(path, dict(anchor=d.fingerprint(fixed), question=question, review=receipt))
    return dict(fixed, question=question)


def call(stage, text, *, valid=True, retry=False):
    value = text + (
        "\nRetry once. Output only the exact requested tool arguments." if retry else ""
    )
    return dict(
        model="deepseek-v4.1-flash-1214-rank" + str(int(retry)),
        stage=stage,
        tokens=17,
        finish="tool_calls",
        valid=valid,
        prompt=d.fingerprint([d.SYSTEM, value, d.schema(stage)]),
    )


def refresh(folder, label, rows):
    directory = folder / label
    for r in rows:
        cid = r["case"]["id"]
        write(directory / f"{cid}.json", r)
        write(
            directory / f"{cid}.plan.json",
            dict(
                case=r["case"],
                packet=r["packet"],
                plan=r["plan"],
                calls=[c for c in r["calls"] if c["stage"] == "plan"],
            ),
        )
        write(directory / f"{cid}.calls.json", r["calls"])
    write(directory / "lock.json", list(map(d.fingerprint, rows)))


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    def block(*args, **kwargs):
        pytest.fail("No network permitted")

    monkeypatch.setattr(socket.socket, "connect", block)
    folder = tmp_path / "real"
    online = tmp_path / "synthetic"
    folder.mkdir()
    online.mkdir()
    cases = [weather_case(group, i) for group in ["source", "test"] for i in range(12)]
    manifest = {r["id"]: {"final": {"canonical": d.fingerprint(r)}} for r in cases}
    write(folder / "manifest.json", manifest)
    write(folder / "protocol.json", {"fixture": True})
    write(online / "registration.json", audit.registration(folder, cases))
    ledger = []

    def outcomes(mode):
        def output(actual, cid):
            assert actual == folder
            ledger.append((mode, cid))
            return answer(next(r for r in cases if r["id"] == cid))

        return output

    monkeypatch.setattr(data, "cases", lambda root: deepcopy(cases))
    monkeypatch.setattr(data, "observe", observed)
    monkeypatch.setattr(data, "holdout", outcomes("primary"))
    monkeypatch.setattr(data, "reference", outcomes("reference"))
    waves = {}
    for label in ("source", "cold", "half", "full"):
        directory = online / label
        directory.mkdir()
        rows = []
        for c in cases[:12] if label == "source" else cases[12:]:
            case = deepcopy(c)
            cid = case["id"]
            packet = packet_for(label, case, cases[:12], directory / f"{cid}.packet.json")
            plan = dict(
                probe="memory" if label == "full" else "pulse",
                mechanism="Persistence.",
                rival="Damping.",
                prediction=forecast(0.5),
                open=dict(key="normal_week", relation="gt", threshold=0.1, p=1.0),
            )
            text = d.prompt(case, packet)
            initial_retry = label == "cold" and cid == "test01"
            calls = [call("plan", text, valid=False)] if initial_retry else []
            calls.append(call("plan", text, retry=initial_retry))
            obs = observed(folder, cid, plan["probe"])
            revise = d.revision(text, plan, obs)
            fallback = label == "half" and cid == "test12"
            if fallback:
                calls.extend(
                    [
                        call("revise", revise, valid=False),
                        call("revise", revise, valid=False, retry=True),
                    ]
                )
                final = dict(
                    prediction=forecast(0.5),
                    limitation="Unresolved revision",
                    next_test="Replicate",
                )
            else:
                p = {"source": 0.25, "cold": 0.5, "half": 0.6, "full": 0.75}[label]
                final = dict(
                    prediction=forecast(p), limitation="Seasonal shifts", next_test="Replicate"
                )
                calls.append(call("revise", revise))
            rows.append(
                dict(
                    case=case,
                    packet=packet,
                    plan=plan,
                    observed=obs,
                    final=final,
                    calls=calls,
                    before=d.fingerprint([label, cid, "before"]),
                    after=d.fingerprint([label, cid, "after"]),
                    fallback=fallback,
                )
            )
        refresh(online, label, rows)
        waves[label] = rows
    return SimpleNamespace(root=tmp_path, online=online, waves=waves, ledger=ledger, cases=cases)


def test_cli_pairing_ties_costs_loo_and_strata(fixture):
    f = fixture
    analyze.main([str(f.root), str(f.online)])
    out = json.loads((f.root / "analysis.json").read_text())
    assert f.ledger == [(which, c["id"]) for c in f.cases for which in ("primary", "reference")]
    primary = out["primary"]
    assert primary["delta"] == pytest.approx((0.3125 - 11 * 0.1875) / 12)
    assert primary["helped"] == 11 and primary["harmed"] == 1
    assert primary["leave_one_out"]["min"] == -0.1875
    assert primary["leave_one_out"]["omitted"]["test01"] == -0.1875
    assert out["strata"]["low"]["paired"]["full_minus_cold"]["updated"]["delta"] == -0.1875
    assert out["paired"]["full_minus_cold"]["changed_probe"] == 12
    assert out["groups"]["full"]["revision"]["helped"] == 11
    assert out["groups"]["full"]["open"]["brier"] == 0
    assert out["groups"]["full"]["questions"] == 12
    assert out["groups"]["cold"]["updated"]["hits"] == 33
    assert out["groups"]["cold"]["updated"]["ties"] == 36
    assert out["groups"]["cold"]["updated"]["gap"] == pytest.approx(0.5 - 11 / 12)
    assert out["groups"]["full"]["updated"]["ece"] == pytest.approx(11 / 12 - 0.75)
    assert out["baselines"]["uninformative"]["brier"] == 0.25
    assert out["baseline_predictions"]["beta_half"]["test01"] == forecast(3 / 5)
    assert out["baseline_predictions"]["beta_full"]["test01"] == forecast(0.5)
    assert out["baseline_predictions"]["fixed_pilot"]["test10"] == forecast(0.5)
    cost = out["total_cost"]
    assert (cost["calls"], cost["retries"], cost["invalid"], cost["fallbacks"]) == (98, 2, 3, 1)
    assert cost["tokens"] == 98 * 17
    assert cost["known_total_tokens"] == 98 * 17 + 24 * 31
    assert (cost["pilots"], cost["no_overlap"]) == (48, 3)
    assert out["audit"]["verified_packets"] == 24
    assert out["audit"]["decision_receipts"] == 96


@pytest.mark.parametrize(
    "issue",
    [
        "registration",
        "lock",
        "plan_receipt",
        "call_receipt",
        "packet_receipt",
        "pilot",
        "wrong_model",
        "prompt",
        "wrong_probe",
        "abandoned_initial",
        "stage",
        "retry_after_success",
        "duplicated_receipt",
        "fake_fallback",
        "unknown_field",
        "remaining_id",
        "bad_probability",
        "unresolved_was_changed",
    ],
)
def test_invalid_decision_never_opens_any_outcome(fixture, issue):
    f = fixture
    arm = "half" if issue == "unresolved_was_changed" else "full"
    rows = f.waves[arm]
    row = rows[-1]
    home = f.online / arm
    if issue == "registration":
        write(f.online / "registration.json", {})
    elif issue in ("lock", "plan_receipt", "call_receipt", "packet_receipt"):
        file = {
            "lock": "lock.json",
            "plan_receipt": "test12.plan.json",
            "call_receipt": "test12.calls.json",
            "packet_receipt": "test12.packet.json",
        }[issue]
        write(home / file, {"tampered": True})
    else:
        if issue == "pilot":
            row["observed"]["estimate"] = 0.3
        elif issue == "wrong_model":
            row["calls"][-1]["model"] = "deepseek-v4.1-flash-1214-rank0-spoof"
        elif issue == "prompt":
            row["calls"][-1]["prompt"] = "0" * 64
        elif issue == "wrong_probe":
            row["plan"]["probe"] = "raw"
        elif issue == "abandoned_initial":
            row["calls"][0]["valid"] = False
        elif issue == "stage":
            row["calls"].reverse()
        elif issue == "retry_after_success":
            row["calls"].append(deepcopy(row["calls"][-1]))
        elif issue == "duplicated_receipt":
            row["after"] = row["before"]
        elif issue == "fake_fallback":
            row["fallback"] = True
        elif issue == "unknown_field":
            row["packet"]["outcome"] = True
        elif issue == "remaining_id":
            row["case"]["id"] = "dev01"
        elif issue == "bad_probability":
            row["plan"]["prediction"]["pulse"] = True
        elif issue == "unresolved_was_changed":
            row["final"]["prediction"]["memory"] = 0.7
        refresh(f.online, arm, rows)
    with pytest.raises((ValueError, KeyError)):
        analyze.main([str(f.root), str(f.online)])
    assert not f.ledger
    assert not (f.root / "analysis.json").exists()


def test_even_a_rehashed_cherry_picked_history_stops_before_targets(fixture):
    f = fixture
    rows = f.waves["full"]
    row = rows[0]
    item = row["packet"]["results"][0]
    item.update(status="conditional", supports=6, refutes=0)
    path = f.online / "full" / "test01.packet.json"
    receipt = audit.read(path)
    receipt["anchor"] = d.fingerprint({k: v for k, v in row["packet"].items() if k != "question"})
    write(path, receipt)
    text = d.prompt(row["case"], row["packet"])
    row["calls"] = [
        call("plan", text),
        call("revise", d.revision(text, row["plan"], row["observed"])),
    ]
    refresh(f.online, "full", rows)
    with pytest.raises(ValueError, match="historical measurements"):
        analyze.analyze(f.root, f.online)
    assert len(f.ledger) == 24 and all(k.startswith("dev") for _, k in f.ledger)


def test_independent_checker_conflict_leaves_no_result(fixture, monkeypatch):
    f = fixture
    real = data.reference

    def mismatch(folder, cid):
        result = real(folder, cid)
        if cid == "test01":
            result["pulse"]["n"] += 1
        return result

    monkeypatch.setattr(data, "reference", mismatch)
    with pytest.raises(ValueError, match="independent calculation"):
        analyze.main([str(f.root), str(f.online)])
    assert not (f.root / "analysis.json").exists()


def test_unknown_tokens_are_not_inferred(fixture):
    f = fixture
    records = f.waves["cold"]
    records[0]["calls"][0]["tokens"] = None
    refresh(f.online, "cold", records)
    result = analyze.analyze(f.root, f.online)
    assert not result["total_cost"]["token_total_complete"]
    assert result["costs"]["cold"]["unknown_token_counts"] == 1
    assert result["total_cost"]["tokens"] == 97 * 17
