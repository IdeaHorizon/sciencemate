"""Audit wave commits and recompute endpoints from raw data, including shadow policies."""

from __future__ import annotations

import argparse
import importlib
import json
import math
from collections import Counter
from pathlib import Path
from statistics import fmean

from benchmarks.scientific_judgment.trial import TRACKS, hashed, pooled
from core.scientific_judgment import Judgment, assess


def read(path):
    return json.loads(path.read_text())


def verified(folder, raw):
    spec = read(folder / "protocol.json")
    mod = importlib.import_module("benchmarks.scientific_judgment." + TRACKS[spec["track"]][0])
    cases = mod.cases(raw)
    assert hashed(cases) == spec["cases"]
    assert [case["id"] for case in cases] == spec["order"]
    n = spec["n_source"]
    waves = []
    for partition, indices in (("source", range(n)), ("test", range(n, len(cases)))):
        rows = []
        locks = read(folder / (partition + "-lock.json"))
        assert len(locks) == len(indices)
        for i, expected in zip(indices, locks, strict=True):
            case = cases[i]
            ident = case["id"]
            commit = read(folder / (ident + ".locked.json"))
            row = read(folder / (ident + ".json"))
            assert hashed(commit) == expected and row["partition"] == partition
            assert all(row[k] == v for k, v in commit.items())
            assert row["lineage"] == case["lineage"] and row["id"] == ident
            view = row["protocol"]["judgment"]
            for key in ("context", "pilots"):
                assert view[key] == case[key]
            assert row["pooled"] == pooled(waves[0] if waves else [], case)
            losses = row["losses"]
            assert losses == mod.reference(raw, ident)
            cross = mod.holdout(raw, ident)
            assert all(
                math.isclose(cross[k], v, rel_tol=1e-10, abs_tol=1e-10) for k, v in losses.items()
            )
            primary = row["choices"]["gated" if waves else "initial"]
            brier = (primary["probability"] - hit(row, primary["choice"]["method"])) ** 2
            assert math.isclose(row["receipt"]["brier"], brier)
            assert row["stats"]["settled_forecasts"] == 1
            assert math.isclose(row["stats"]["brier"], brier)
            assert all(c["model"].startswith("deepseek-v4.1-flash-1214") for c in row["calls"])
            rows.append(row)
        waves.append(rows)
    return waves


def hit(row, method):
    return int(row["losses"][method] == min(row["losses"].values()))


def replay(row, history):
    view = row["protocol"]["judgment"]
    target = Judgment(**{k: view[k] for k in Judgment.__annotations__})
    matched = [
        s
        for s in history
        if s["lineage"] != row["lineage"] and s["protocol"]["judgment"]["context"] == target.context
    ]
    # Fixture-specific assertion: no overlapping sources remain in one stratum.
    assert (
        len(matched)
        == len({s["lineage"] for s in matched})
        == len({hashed(s["losses"]) for s in matched})
    )
    groups = [[(s["protocol"]["judgment"]["local"], s["losses"], 0.0)] for s in matched]
    transfer = assess(target, groups)
    assert view["local"] == target.local()
    # Secondary diagnostic. Keep the same first-pass action at all checkpoints.
    initial = row["choices"]["initial"]
    correct = sum(hit(s, s["choices"]["initial"]["choice"]["method"]) for s in matched)
    adjusted = (4 * initial["probability"] + correct) / (4 + len(matched))
    return dict(
        method=transfer.get("candidate", target.local()),
        transfer=transfer,
        forecast=adjusted,
        brier=(adjusted - hit(row, initial["choice"]["method"])) ** 2,
    )


def score_one(row, history):
    losses = row["losses"]
    avg = fmean(losses.values()) or 1.0
    best = min(losses.values())
    view = row["protocol"]["judgment"]
    checkpoints = [replay(row, history[:end]) for end in (0, len(history) // 2, len(history))]
    assert checkpoints[-1]["transfer"] == view["transfer"]
    if view["transfer"]["action"] == "abstain":
        assert row["coupled"] and row["choices"]["control"] == row["choices"]["gated"]
    choices = {k: args["choice"]["method"] for k, args in row["choices"].items()}
    choices.update(
        baseline=view["baseline"],
        pilot=view["local"],
        half=checkpoints[1]["method"],
        full=checkpoints[2]["method"],
    )
    assert set(choices) == {
        "initial",
        "pooled",
        "control",
        "gated",
        "baseline",
        "pilot",
        "half",
        "full",
    }
    arms = {}
    for k, m in choices.items():
        arms[k] = dict(method=m, loss=losses[m], hit=hit(row, m), regret=(losses[m] - best) / avg)
        if k in row["choices"]:
            p = row["choices"][k]["probability"]
            arms[k].update(p=p, brier=(p - arms[k]["hit"]) ** 2)
    return dict(
        id=row["id"],
        lineage=row["lineage"],
        context=view["context"],
        history=view["transfer"],
        checkpoints=checkpoints,
        arms=arms,
        losses=losses,
    )


def summarize(rows):
    result = {}
    for arm in rows[0]["arms"]:
        xs = [r["arms"][arm] for r in rows]
        deltas = [r["arms"][arm]["regret"] - r["arms"]["control"]["regret"] for r in rows]
        metrics = {
            key: fmean(x[key] for x in xs)
            for key in ["loss", "regret", "brier", "p"]
            if key in xs[0]
        }
        result[arm] = dict(
            **metrics,
            hits=sum(x["hit"] for x in xs),
            gains=sum(d < 0 for d in deltas),
            harms=sum(d > 0 for d in deltas),
            delta=fmean(deltas),
            changed=sum(r["arms"][arm]["method"] != r["arms"]["control"]["method"] for r in rows),
        )
    return dict(
        n=len(rows),
        metrics=result,
        coverage=dict(Counter(r["history"]["action"] for r in rows)),
        calibration=[fmean(r["checkpoints"][i]["brier"] for r in rows) for i in range(3)],
        checkpoints=[
            fmean(r["arms"][k]["regret"] for r in rows) for k in ("pilot", "half", "full")
        ],
    )


def score(folder):
    track = read(folder / "protocol.json")["track"]
    history, targets = verified(folder, folder.parent / track)
    rows = [score_one(row, history) for row in targets]
    logs = [c for row in history + targets for c in row["calls"]]
    tokens = Counter()
    for row in history + targets:
        for call in row["calls"]:
            key = "source" if row["partition"] == "source" else call["arm"]
            tokens[key] += call["tokens"]
    return dict(
        track=track,
        **summarize(rows),
        calls=len(logs),
        tokens=sum(tokens.values()),
        arm_tokens=tokens,
        invalid=sum(not c["valid"] for c in logs),
        models=dict(Counter(c["model"] for c in logs)),
        rows=rows,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folders", type=Path, nargs="+")
    args = parser.parse_args()
    for folder in args.folders:
        result = score(folder)
        (folder / "score.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        print(result["track"], result["n"], result["calls"], result["coverage"])
