"""Paired station confirmation. Run only after locking all 48 decisions.

python -m benchmarks.research_continuity.confirm_score ROOT
"""

from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import fmean

from . import analyze as paired
from . import fresh_data as data
from ._audit import check, equal
from .decisions import fingerprint

ARMS = ("blind", "summary", "calibrated")
RULES = ("base", "estimate")
SITES = 16
PRIMARY = "calibrated_minus_summary"
PAIRS = (
    ("calibrated", "summary"),
    ("calibrated", "blind"),
    ("summary", "blind"),
    *((arm, rule) for arm in ARMS for rule in RULES),
    ("estimate", "base"),
)


def _verify(root):
    from .confirm import verify

    return verify(root)


def _probabilities(p):
    check(isinstance(p, dict) and p.keys() == set(data.ANCHORS), "anchor keys")
    for v in p.values():
        check(type(v) in (int, float) and 0 <= v <= 1, "anchor probability")


def _blocks(rows):
    """Second gate before opening any outcome, including cross-arm invariants."""
    check(isinstance(rows, list) and len(rows) == SITES * len(ARMS), "48 locked decisions")
    blocks = {}
    for row in rows:
        case, arm = row["case"], row["arm"]
        cid = case["id"]
        check(isinstance(cid, str) and cid and arm in ARMS, "case and arm")
        block = blocks.setdefault(cid, {})
        check(arm not in block, "duplicate station and arm")
        check(case["context"]["flashiness"] in ("low", "high"), "flashiness")
        if block:
            first = next(iter(block.values()))
            for field in ("case", "observed", *RULES):
                equal(row[field], first[field], f"{cid} common {field}")
        for key in RULES:
            _probabilities(row[key])
        pilot = row["observed"]
        check(pilot["action"] in data.ACTIONS, "unknown pilot")
        check(type(pilot["n"]) is int and pilot["n"] >= 0, "pilot size")
        if pilot["n"] == 0:
            equal(row["estimate"], row["base"], "missing pilot fallback")
        final = row["final"]
        check(isinstance(final, dict), "missing final answer")
        _probabilities(final["prediction"])
        for name in ("limitation", "next_test"):
            check(isinstance(final.get(name), str) and final[name].strip(), "incomplete response")
        calls = row["calls"]
        check(isinstance(calls, list) and len(calls) in (1, 2), "attempt budget")
        for i, call in enumerate(calls):
            check(call["valid"] is (i == len(calls) - 1), "first valid commitment")
            t = call["tokens"]
            check(t is None or (type(t) is int and t >= 0), "invalid usage")
            check(isinstance(call["model"], str) and call["model"].strip(), "receipt model")
        block[arm] = row
    check(
        len(blocks) == SITES and all(b.keys() == set(ARMS) for b in blocks.values()),
        "complete station blocks",
    )
    return dict(sorted(blocks.items()))


def _outcomes(folder, blocks):
    result = {}
    for cid in blocks:
        primary = data.holdout(folder, cid)
        other = data.reference(folder, cid)
        equal(primary, other, "two independent outcome implementations")
        for key in data.ANCHORS:
            item = primary[key]
            check(type(item["positive"]) is bool, "binary outcome")
            check(type(item["n"]) is int and item["n"] > 0, "no matched observations")
            check(
                type(item["estimate"]) in (int, float) and -1 <= item["estimate"] <= 1,
                "invalid measured difference",
            )
        result[cid] = primary
    return result


def _station(block, truth):
    ref = block["blind"]
    pp = {arm: block[arm]["final"]["prediction"] for arm in ARMS}
    pp.update({key: ref[key] for key in RULES})
    events = {k: truth[k]["positive"] for k in data.ANCHORS}
    forecasts = {}
    for label, p in pp.items():
        score = data.score(p, truth)
        recomputed = fmean((p[k] - y) ** 2 for k, y in events.items())
        check(
            math.isclose(score["brier"], recomputed, rel_tol=0, abs_tol=paired.EPS),
            "Brier arithmetic",
        )
        forecasts[label] = dict(probabilities=p, events=events, **score)
    return dict(
        flashiness=ref["case"]["context"]["flashiness"],
        observed=ref["observed"],
        outcomes={key: truth[key] for key in data.ANCHORS},
        forecasts=forecasts,
        models={arm: block[arm]["calls"][-1]["model"] for arm in ARMS},
    )


def _compare(left, right):
    stats = paired._pair(left, right, details=True)
    stats["harmed_projects"] = [
        cid for cid, change in stats["by_project"].items() if change > paired.EPS
    ]
    for key in data.ANCHORS:
        better, worse = [], []
        for cid, new in left.items():
            actual = new["events"][key]
            good = (new["probabilities"][key] >= 0.5) == actual
            old = (right[cid]["probabilities"][key] >= 0.5) == actual
            if good != old:
                (better if good else worse).append(cid)
        stats["by_anchor"][key].update(
            incorrect_to_correct=len(better),
            correct_to_incorrect=len(worse),
            corrected=better,
            reversed=worse,
        )
    return stats


def _group(stations):
    grouped = {
        arm: {cid: row["forecasts"][arm] for cid, row in stations.items()}
        for arm in (*ARMS, *RULES)
    }
    return dict(
        n=len(stations),
        arms={name: paired._summary(points.values()) for name, points in grouped.items()},
        comparisons={a + "_minus_" + b: _compare(grouped[a], grouped[b]) for a, b in PAIRS},
        probes=Counter(row["observed"]["action"] for row in stations.values()),
    )


def _usage(rows):
    attempts = [c for row in rows for c in row["calls"]]
    missing = sum(c["tokens"] is None for c in attempts)
    return dict(
        decisions=len(rows),
        calls=len(attempts),
        retries=len(attempts) - len(rows),
        invalid=sum(not c["valid"] for c in attempts),
        length_stops=sum(c["finish"] == "length" for c in attempts),
        tokens=sum(c["tokens"] or 0 for c in attempts),
        unknown_token_counts=missing,
        token_total_complete=not missing,
        models=Counter(c["model"] for c in attempts),
        accepted_models=Counter(c["model"] for c in attempts if c["valid"]),
        pilots=len(rows),
        distinct_sites=len({r["case"]["id"] for r in rows}),
        no_overlap=sum(not row["observed"]["n"] for row in rows),
    )


def analyze(root: Path):
    rows = _verify(root)
    blocks = _blocks(rows)
    row_hash = fingerprint(rows)
    # All input, lock and structural checks must precede the first holdout read.
    outcomes = _outcomes(root / "fresh" / "real", blocks)
    stations = {cid: _station(b, outcomes[cid]) for cid, b in blocks.items()}
    groups = sorted({x["flashiness"] for x in stations.values()})
    return dict(
        primary=PRIMARY,
        metadata=dict(
            stations=len(blocks),
            decisions=len(rows),
            events_per_station=len(data.ANCHORS),
            rows_sha256=row_hash,
            outcomes_sha256=fingerprint(outcomes),
            scorer_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
            design_sha256=sha256(Path(__file__).with_name("CONFIRM.md").read_bytes()).hexdigest(),
            conventions=[
                "Lower mean Brier is better. Average three events within each station first.",
                "Negative left-minus-right favors left. Descriptive ties use 1e-12.",
                "A probability of 0.5 predicts positive. Ties are also counted separately.",
                "base is the stratum smoothed rate. estimate is the frozen pilot branch rule.",
                "Deletion omits one scored station. The historical selector is never refitted.",
                "Stations share calendar periods. No independence or time-transfer claim.",
                "The blind arm shares the archive-selected pilot. Costs count recorded attempts.",
            ],
        ),
        overall=_group(stations),
        by_flashiness={
            k: _group({cid: x for cid, x in stations.items() if x["flashiness"] == k})
            for k in groups
        },
        usage=dict(
            overall=_usage(rows),
            by_arm={arm: _usage([r for r in rows if r["arm"] == arm]) for arm in ARMS},
        ),
        stations=stations,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args(argv).root
    result = analyze(root)
    target = root / "fresh" / "scores.json"
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=target.parent, delete=False
    ) as fp:
        try:
            json.dump(result, fp, ensure_ascii=False, indent=2, allow_nan=False)
            fp.write("\n")
            fp.close()
            os.replace(fp.name, target)
        finally:
            Path(fp.name).unlink(missing_ok=True)
    print("Verified 48 decisions and 16 paired stations. Saved", target)


if __name__ == "__main__":
    main()
