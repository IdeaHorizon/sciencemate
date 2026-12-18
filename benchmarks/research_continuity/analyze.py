"""Offline audit and paired analysis. No agent initialization or model calls.

Run python -m benchmarks.research_continuity.analyze ROOT ROOT/online.
The public and historical inputs are checked before opening the test outcomes.
The output is ROOT/analysis.json. Lower Brier and negative deltas are better.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import fmean

from . import _audit as audit
from . import real_data as data

TEST_ARMS = ("cold", "half", "full")
COMPARISONS = (("full", "cold"), ("half", "cold"), ("full", "half"))
EPS = 1e-12  # classify descriptive ties only, never round a score or mean


def _forecast(p, truth):
    result = data.score(p, truth)
    events = {k: truth[k]["positive"] for k in data.ANCHORS}
    independent = fmean((1 - p[k]) ** 2 if events[k] else p[k] ** 2 for k in data.ANCHORS)
    audit.check(abs(independent - result["brier"]) <= EPS, "Brier arithmetic")
    return dict(probabilities=p, events=events, **result)


def _project(row, truth, review):
    case = row["case"]
    forecast = row["plan"]["open"]
    receipt = data.score_open(forecast, truth)
    expected = truth[forecast["key"]]["estimate"]
    event = (
        expected > forecast["threshold"]
        if forecast["relation"] == "gt"
        else expected < forecast["threshold"]
    )
    audit.check(
        receipt["event"] is event and receipt["brier"] == (forecast["p"] - event) ** 2, "open score"
    )
    packet = row["packet"]
    return dict(
        id=case["id"],
        flashiness=case["context"]["flashiness"],
        initial=_forecast(row["plan"]["prediction"], truth),
        updated=_forecast(row["final"]["prediction"], truth),
        open=dict(**forecast, **receipt),
        observation=row["observed"],
        fallback=row["fallback"],
        mechanism=row["plan"]["mechanism"],
        rival=row["plan"]["rival"],
        limitation=row["final"]["limitation"],
        next_test=row["final"]["next_test"],
        question=bool(packet and packet["question"]),
        historical_projects=packet["results"][0]["independent"] if packet else 0,
        curator_status=review["status"] if review else None,
    )


def _events(pairs):
    """Descriptive calibration on predeclared event probabilities, no refitting."""
    n = len(pairs)
    bins = []
    for i in range(5):
        group = [(p, y) for p, y in pairs if min(4, int(p * 5)) == i]
        if group:
            pp, yy = map(fmean, zip(*group))
            bins.append(
                dict(lo=i / 5, hi=(i + 1) / 5, n=len(group), mean_p=pp, observed=yy, gap=pp - yy)
            )
    hits = sum((p >= 0.5) == y for p, y in pairs)
    pp, yy = map(fmean, zip(*pairs))
    return dict(
        n=n,
        brier=fmean((p - y) ** 2 for p, y in pairs),
        hits=hits,
        accuracy=hits / n,
        ties=sum(p == 0.5 for p, _ in pairs),
        predicted_positive=sum(p >= 0.5 for p, _ in pairs),
        events=sum(y for _, y in pairs),
        mean_p=pp,
        observed=yy,
        gap=pp - yy,
        ece=sum(b["n"] * abs(b["gap"]) for b in bins) / n,
        bins=bins,
    )


def _summary(points):
    by_anchor = {k: [(p["probabilities"][k], p["events"][k]) for p in points] for k in data.ANCHORS}
    overall = _events([pair for pairs in by_anchor.values() for pair in pairs])
    macro = fmean(p["brier"] for p in points)
    audit.check(abs(overall["brier"] - macro) <= EPS, "station weighting")
    overall["brier"] = macro
    return dict(
        projects=len(points), **overall, by_anchor={k: _events(xs) for k, xs in by_anchor.items()}
    )


def _delta(diffs):
    return dict(
        delta=fmean(diffs),
        helped=sum(d < -EPS for d in diffs),
        harmed=sum(d > EPS for d in diffs),
        unchanged=sum(abs(d) <= EPS for d in diffs),
    )


def _pair(left, right, *, details=False):
    """The pairing key is the held-out station, independent of prompt order."""
    audit.check(bool(left) and left.keys() == right.keys(), "paired project IDs")
    diffs = {}
    delta_by_key = {k: [] for k in data.ANCHORS}
    improved = worsened = changed = 0
    for cid, a in left.items():
        b = right[cid]
        audit.equal(a["events"], b["events"], "paired events")
        diffs[cid] = a["brier"] - b["brier"]
        changed += int(a["probabilities"] != b["probabilities"])
        for k in data.ANCHORS:
            outcome = a["events"][k]
            good = (a["probabilities"][k] >= 0.5) == outcome
            old = (b["probabilities"][k] >= 0.5) == outcome
            improved += int(good and not old)
            worsened += int(old and not good)
            delta_by_key[k].append(a["by_anchor"][k] - b["by_anchor"][k])
    result = dict(
        n=len(diffs),
        **_delta(diffs.values()),
        changed_projects=changed,
        incorrect_to_correct=improved,
        correct_to_incorrect=worsened,
        by_anchor={k: _delta(v) for k, v in delta_by_key.items()},
    )
    if details:
        result["by_project"] = diffs
        if len(diffs) > 1:
            loo = {cid: fmean(x for k, x in diffs.items() if k != cid) for cid in diffs}
            result["leave_one_out"] = dict(
                min=min(loo.values()), max=max(loo.values()), omitted=loo
            )
    return result


def _select(rows, key):
    return {p["id"]: p[key] for p in rows}


def _group(rows):
    before = _select(rows, "initial")
    after = _select(rows, "updated")
    opens = [p["open"] for p in rows]
    probes = {}
    for probe in data.ACTIONS:
        subset = [r for r in rows if r["observation"]["action"] == probe]
        if not subset:
            continue
        probes[probe] = dict(
            n=len(subset),
            no_overlap=sum(r["observation"]["n"] == 0 for r in subset),
            revision=_delta([r["updated"]["brier"] - r["initial"]["brier"] for r in subset]),
        )
    return dict(
        n=len(rows),
        initial=_summary(before.values()),
        updated=_summary(after.values()),
        revision=_pair(after, before, details=True),
        open=dict(
            **_events([(r["p"], r["event"]) for r in opens]),
            keys=Counter(r["key"] for r in opens),
            by_key={
                key: _events([(r["p"], r["event"]) for r in opens if r["key"] == key])
                for key in sorted({r["key"] for r in opens})
            },
        ),
        probes=probes,
        questions=sum(r["question"] for r in rows),
        history_counts=Counter(str(r["historical_projects"]) for r in rows),
    )


def _comparisons(groups):
    out = {}
    for a, b in COMPARISONS:
        name = a + "_minus_" + b
        probes = {p["id"]: p["observation"]["action"] for p in groups[b]}
        out[name] = dict(
            updated=_pair(
                _select(groups[a], "updated"), _select(groups[b], "updated"), details=True
            ),
            initial=_pair(_select(groups[a], "initial"), _select(groups[b], "initial")),
            changed_probe=sum(p["observation"]["action"] != probes[p["id"]] for p in groups[a]),
        )
    return out


def _historical(ids, truth):
    return {
        k: (1 + sum(truth[cid][k]["positive"] for cid in ids)) / (len(ids) + 2)
        for k in data.ANCHORS
    }


def _baselines(folder, waves, truth):
    points = {"fixed_pilot": {}, "uninformative": {}, "beta_half": {}, "beta_full": {}}
    for row in waves["cold"]:
        case = row["case"]
        cid = case["id"]
        p = data.baseline(folder, cid)
        points["fixed_pilot"][cid] = _forecast(p, truth[cid])
        points["uninformative"][cid] = _forecast(dict.fromkeys(data.ANCHORS, 0.5), truth[cid])
        for label in ("half", "full"):
            ids = audit.matched(waves["source"], case, audit.DOSES[label])
            points["beta_" + label][cid] = _forecast(_historical(ids, truth), truth[cid])
    return points


def _expenses(records, reviews):
    calls = [call for row in records for call in row["calls"]]
    active = [review for review in reviews.values() if review]
    work = [r for r in active if r["status"] != "skipped"]
    costs = [r.get("tokens") for r in work]
    used = sum(c["tokens"] or 0 for c in calls)
    missing = sum(c["tokens"] is None for c in calls)
    curator = sum(t or 0 for t in costs)
    unavailable = costs.count(None)
    return dict(
        projects=len(records),
        pilot_budget=len(records) * data.BUDGET,
        pilots=len(records),
        no_overlap=sum(row["observed"]["n"] == 0 for row in records),
        calls=len(calls),
        tokens=used,
        unknown_token_counts=missing,
        retries=len(calls) - 2 * len(records),
        invalid=sum(not c["valid"] for c in calls),
        length_stops=sum(c["finish"] == "length" for c in calls),
        fallbacks=sum(row["fallback"] for row in records),
        stage_calls=Counter(c["stage"] for c in calls),
        stage_tokens={
            stage: sum(c["tokens"] or 0 for c in calls if c["stage"] == stage)
            for stage in ("plan", "revise")
        },
        models=Counter(c["model"] for c in calls),
        curator=dict(
            receipts=len(active),
            statuses=Counter(r["status"] for r in active),
            tokens=curator,
            unknown_token_counts=unavailable,
            derived=sum(r.get("derived", 0) for r in active),
        ),
        known_total_tokens=used + curator,
        token_total_complete=not (missing or unavailable),
    )


def _totals(costs):
    values = list(costs.values())
    return dict(
        **{
            k: sum(c[k] for c in values)
            for k in (
                "calls",
                "tokens",
                "pilots",
                "retries",
                "invalid",
                "fallbacks",
                "no_overlap",
                "known_total_tokens",
            )
        },
        models=sum((Counter(c["models"]) for c in values), Counter()),
        curator_receipts=sum(c["curator"]["receipts"] for c in values),
        curator_tokens=sum(c["curator"]["tokens"] for c in values),
        token_total_complete=all(c["token_total_complete"] for c in values),
    )


def analyze(root: Path, online: Path):
    folder = root / "real"
    waves, reviews, checks = audit.verify_locks(folder, online)
    # Grade sources only after verifying all commitments. No target grades
    # can influence historical reconstruction or any choices.
    truth = audit.outcomes(folder, waves["source"])
    audit.verify_history(waves, truth)
    truth.update(audit.outcomes(folder, waves["cold"]))
    checks.update(
        verified_outcomes=len(truth),
        verified_packets=24,
        model_pattern=audit.MODEL.pattern,
        analyzer_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        verifier_sha256=sha256(Path(audit.__file__).read_bytes()).hexdigest(),
        limitations=[
            "Digests verify file consistency. Independent timestamps are unavailable.",
            "Notebook receipt checks cover format and reuse. Original stores were temporary.",
            "Investigator receipts identify models. Curator model IDs are unavailable.",
            "Counts cover persisted attempts. Curator costs are separate.",
        ],
    )
    projects = {
        label: [
            _project(r, truth[r["case"]["id"]], reviews[label][r["case"]["id"]]) for r in records
        ]
        for label, records in waves.items()
    }
    groups = {label: _group(rows) for label, rows in projects.items()}
    comparisons = _comparisons(projects)
    primary = dict(
        comparison="full_minus_cold",
        endpoint="updated project mean Brier",
        lower_is_better=True,
        full=groups["full"]["updated"]["brier"],
        cold=groups["cold"]["updated"]["brier"],
        **comparisons["full_minus_cold"]["updated"],
    )
    audit.check(
        abs(primary["delta"] - (primary["full"] - primary["cold"])) <= EPS, "paired endpoint"
    )
    simple = _baselines(folder, waves, truth)
    full = _select(projects["full"], "updated")
    baselines = {
        name: dict(
            **_summary(rows.values()),
            full_minus_baseline=_pair(full, rows),
            pilot_budget=len(rows) if name == "fixed_pilot" else 0,
        )
        for name, rows in simple.items()
    }
    strata = {}
    for key in sorted({r["flashiness"] for r in projects["cold"]}):
        split = {
            label: [r for r in projects[label] if r["flashiness"] == key] for label in TEST_ARMS
        }
        strata[key] = dict(
            n=len(split["cold"]),
            paired=_comparisons(split),
            groups={k: _group(rows) for k, rows in split.items()},
            baselines={
                k: _summary([rows[r["id"]] for r in split["cold"]]) for k, rows in simple.items()
            },
        )
    costs = {label: _expenses(records, reviews[label]) for label, records in waves.items()}
    return dict(
        primary=primary,
        groups=groups,
        paired=comparisons,
        strata=strata,
        baselines=baselines,
        costs=costs,
        total_cost=_totals(costs),
        rows=projects,
        baseline_predictions={
            k: {cid: p["probabilities"] for cid, p in rows.items()} for k, rows in simple.items()
        },
        outcomes=truth,
        audit=checks,
        interpretation=[
            "Source outcomes are exploratory and excluded from the primary contrast.",
            "Paired deltas use left minus right. Negative values favor the left arm.",
            "Absolute differences up to 1e-12 count as descriptive ties. Means are unrounded.",
            "Probabilities of 0.5 count as positives. ECE uses five equal-width bins, closed at 1.",
            "Fixed uses one pulse pilot. Beta frequencies match source flashiness.",
            "Open tests are self-selected. Probe frequencies are descriptive.",
            "Leave-one-out omits one station, keeping history and choices fixed.",
        ],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("online", type=Path)
    args = parser.parse_args(argv)
    result = analyze(args.root, args.online)
    target = args.root / "analysis.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.root, delete=False) as fp:
        try:
            json.dump(result, fp, ensure_ascii=False, allow_nan=False, indent=2)
            fp.write("\n")
            fp.close()
            os.replace(fp.name, target)
        finally:
            Path(fp.name).unlink(missing_ok=True)
    print("Saved", target, "after verifying all four waves.")


if __name__ == "__main__":
    main()
