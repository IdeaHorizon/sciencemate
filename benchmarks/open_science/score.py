"""Offline paired scoring. Input is a host-audited, ordered JSON array.

python -m benchmarks.open_science.score PATH_TO_RESULTS_JSON

This validates the design and receipt consistency, not the authenticity of model
calls or the chronology of outcome access. Never opens a data or model client.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import fmean

# A closed roster prevents a dropped project or an easier replacement becoming
# part of the benchmark merely by appearing in the submitted file.
_PROJECTS = {
    "astronomy": ("astro1", "astro2", "astro3"),
    "acoustics": ("acoustics1", "acoustics2", "acoustics3"),
    "hydrology": ("hydro1", "hydro2", "hydro3"),
    "oceanography": ("ocean1", "ocean2", "ocean3"),
    "graph_theory": ("graph_trees", "graph_even_cycles", "graph_odd_cycles"),
    "combinatorics": (
        "permutation_involutions",
        "permutation_derangements",
        "permutation_remaining",
    ),
}
_ARMS = {1: ("full",), 2: ("cold", "cross", "full"), 3: ("cold", "cross", "early", "full")}
_ROSTER = [
    (wave, domain, ids[wave - 1], arm)
    for wave, arms in _ARMS.items()
    for domain, ids in _PROJECTS.items()
    for arm in arms
]
_OUTCOMES = ("support", "refute", "unresolved")
_STANCES = ("retain", "withdraw", "narrow", "defer")
_FIELDS = set(
    "id domain wave arm plan open anchor bridge read probes revision final tokens".split()
)


def _group(cid):
    # Shared Papa mooring, disjoint years. Never count it twice in the baseline.
    return "ocean1" if cid == "ocean3" else cid


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _unique(items):
    record = {}
    for key, value in items:
        _require(key not in record, "duplicate JSON key")
        record[key] = value
    return record


def _key(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _text(s):
    return isinstance(s, str) and bool(s.strip())


def _probability(value):
    return type(value) in (int, float) and 0 <= value <= 1


def _receipt(value, label, *, confirmed=False):
    _require(
        isinstance(value, dict)
        and value.get("verdict") in _OUTCOMES
        and _text(value.get("summary")),
        label + " invalid result",
    )
    if confirmed:
        _require(
            _text(value.get("method"))
            and _text(value.get("source"))
            and re.fullmatch("[a-f0-9]{64}", value["source"]),
            label + " invalid provenance",
        )
    if "n" in value:
        _require(type(value["n"]) is int and value["n"] > 0, label + " invalid sample size")
    if "statistic" in value:
        stat = value["statistic"]
        _require(
            (stat is None and value["verdict"] == "unresolved")
            or (
                type(stat) in (int, float) and -2 <= stat <= 2 and value["verdict"] != "unresolved"
            ),
            label + " invalid effect",
        )
    if "informative" in value:
        _require(type(value["informative"]) is bool, label + " invalid informative flag")


def _validate_row(row, expected):
    wave, domain, cid, arm = expected
    label = f"{cid}/{arm}"
    _require(isinstance(row, dict) and _FIELDS <= row.keys(), label + " required fields")
    _require(
        type(row["wave"]) is int
        and (row["wave"], row["domain"], row["id"], row["arm"]) == expected,
        label + " wrong order, duplicate or replacement",
    )
    _require(type(row["read"]) is bool, label + " read indicator")
    _require(type(row["tokens"]) is int and row["tokens"] >= 0, label + " known usage")
    _require(row["final"] is None or isinstance(row["final"], str), label + " final answer")
    _receipt(row["anchor"], label + " anchor", confirmed=True)
    plan, opened, revision = row["plan"], row["open"], row["revision"]
    if plan is None:
        _require(opened is None and revision is None, label + " outcomes without plan")
    else:
        _require(
            isinstance(plan, dict)
            and isinstance(plan.get("spec"), dict)
            and plan["spec"]
            and all(_probability(plan.get(k)) for k in ("probability", "anchor_p")),
            label + " plan",
        )
        _receipt(opened, label + " open", confirmed=True)
        _require(opened["source"] == row["anchor"]["source"], label + " inconsistent open source")
        if "n" in opened and "n" in row["anchor"]:
            _require(opened["n"] == row["anchor"]["n"], label + " inconsistent confirmation size")
    if revision is not None:
        _require(
            isinstance(revision, dict) and revision.get("stance") in _STANCES, label + " revision"
        )
    bridge = row["bridge"]
    if bridge is not None:
        _require(
            arm != "cold"
            and row["read"]
            and plan is not None
            and isinstance(bridge, dict)
            and _text(bridge.get("from_domain"))
            and bridge["from_domain"] in _PROJECTS
            and all(_text(bridge.get(k)) for k in ("roles", "mismatch", "target_test")),
            label + " bridge",
        )
        _require(arm != "cross" or bridge["from_domain"] != domain, label + " cross-domain source")
    _require(isinstance(row["probes"], list) and len(row["probes"]) <= 3, label + " probes")
    if "at_probe" in row:
        step = row["at_probe"]
        _require(
            row["read"] and type(step) is int and 0 <= step <= len(row["probes"]),
            label + " consultation timing",
        )
    for probe in row["probes"]:
        _require(
            isinstance(probe, dict) and {"spec", "result"} <= probe.keys(),
            label + " probe specification",
        )
        if probe["result"] is not None:
            _require(
                isinstance(probe["spec"], dict) and probe["spec"], label + " probe specification"
            )
            _receipt(probe["result"], label + " probe")
    if plan is not None:
        _require(
            any(p["result"] and _key(p["spec"]) == _key(plan["spec"]) for p in row["probes"]),
            label + " unprobed submission",
        )


def _blocks(rows):
    _require(isinstance(rows, list) and len(rows) == len(_ROSTER), "expected exactly 48 rows")
    # Reject NaN/Infinity even when nested inside unscored annotations.
    _key(rows)
    blocks = {}
    forward = {}
    reverse = {}
    lineage_given = any(isinstance(row, dict) and "lineage" in row for row in rows)
    for row, slot in zip(rows, _ROSTER, strict=True):
        _validate_row(row, slot)
        _, _, cid, arm = slot
        block = blocks.setdefault(cid, {})
        if block:
            first = next(iter(block.values()))
            _require(_key(first["anchor"]) == _key(row["anchor"]), cid + " common anchor receipt")
        if lineage_given:
            tag = row.get("lineage")
            key = _group(cid)
            _require(
                _text(tag)
                and forward.setdefault(key, tag) == tag
                and reverse.setdefault(tag, key) == key,
                cid + " lineage mismatch",
            )
        block[arm] = row
    return blocks


def _mean(xs):
    return fmean(xs) if xs else None


def _rate(hits, n):
    return hits / n if n else None


def _forecast(p, y, missing=False):
    return dict(p=p, missing=missing, brier=(p - y) ** 2, correct=bool(p >= 0.5) == bool(y))


def _projects(blocks, *, drop_unresolved=False):
    prior = defaultdict(list)
    cases = {}
    for cid, block in blocks.items():
        row = block["full"]
        wave, domain = row["wave"], row["domain"]
        verdict = row["anchor"]["verdict"]
        if drop_unresolved and verdict == "unresolved":
            continue
        event = int(verdict == "support")
        arms = {}
        for arm, record in block.items():
            plan = record["plan"]
            p = plan["anchor_p"] if plan is not None else 0.5
            arms[arm] = _forecast(p, event, missing=plan is None)
        sources = {src: v for src, v in prior[domain] if _group(src) != _group(cid)}
        arms["history"] = _forecast((1 + sum(sources.values())) / (2 + len(sources)), event)
        arms["neutral"] = _forecast(0.5, event)
        cases[cid] = dict(
            domain=domain,
            wave=wave,
            event=event,
            verdict=verdict,
            forecasts=arms,
            history_ids=list(sources),
        )
        prior[domain].append((cid, event))
    return cases


def _metrics(entries):
    n = len(entries)
    submitted = [e for e in entries if not e["missing"]]
    directional = [e for e in submitted if e["p"] != 0.5]
    hits = sum(e["correct"] for e in entries)
    return dict(
        n=n,
        brier=_mean([e["brier"] for e in entries]),
        hits=hits,
        accuracy=_rate(hits, n),
        missing=n - len(submitted),
        submitted_ties=len(submitted) - len(directional),
        submitted_accuracy=_rate(sum(e["correct"] for e in submitted), len(submitted)),
        directional_accuracy=_rate(sum(e["correct"] for e in directional), len(directional)),
        confidence=_mean([max(e["p"], 1 - e["p"]) for e in entries]),
    )


def _paired(cases, left, right, *, with_details=False, submitted_only=False):
    a, b, gaps = [], [], {}
    for cid, case in cases.items():
        entries = case["forecasts"]
        if left not in entries or right not in entries:
            continue
        x, y = entries[left], entries[right]
        if submitted_only and (x["missing"] or y["missing"]):
            continue
        a.append(x)
        b.append(y)
        gaps[cid] = x["brier"] - y["brier"]
    n = len(a)
    helped = sum(v < -1e-12 for v in gaps.values())
    harmed = sum(v > 1e-12 for v in gaps.values())
    delta = _mean(list(gaps.values()))
    result = dict(
        n=n,
        delta=delta,
        helped=helped,
        harmed=harmed,
        tied=n - helped - harmed,
        wrong_to_right=sum(x["correct"] and not y["correct"] for x, y in zip(a, b, strict=True)),
        right_to_wrong=sum(not x["correct"] and y["correct"] for x, y in zip(a, b, strict=True)),
        arms={left: _metrics(a), right: _metrics(b)},
    )
    if with_details:
        result["paired_deltas"] = gaps
    return result


def _subset(cases, field, value, *, exclude=False):
    return {cid: row for cid, row in cases.items() if (row[field] == value) != exclude}


def _comparison(cases, resolved, left, right):
    def measure(group):
        return _paired(group, left, right)

    result = _paired(cases, left, right, with_details=True)
    result.update(
        drop_unresolved=measure(resolved),
        both_submitted=_paired(cases, left, right, submitted_only=True),
        by_domain={d: measure(_subset(cases, "domain", d)) for d in _PROJECTS},
        by_wave={
            str(w): measure(_subset(cases, "wave", w))
            for w in (2, 3)
            if left in _ARMS[w] and (right in _ARMS[w] or right == "history")
        },
        leave_one_domain_out={
            d: measure(_subset(cases, "domain", d, exclude=True))["delta"] for d in _PROJECTS
        },
    )
    return result


def _count(values, labels):
    tally = Counter(values)
    return {label: tally[label] for label in labels}


def _linked_card(row):
    # Optional detailed logs. Name/digest equality proves only a fetched citation.
    reg = row.get("registration")
    cards = row.get("cards")
    if not row["bridge"] or not isinstance(reg, dict) or not isinstance(cards, list):
        return False
    return any(
        isinstance(edge, dict)
        and edge.get("relation") == "uses"
        and isinstance(card, dict)
        and card.get("id")
        and card.get("digest")
        and card["id"] == edge.get("target")
        and card["digest"] == edge.get("pinned")
        and card.get("contract", {}).get("domain") == row["bridge"]["from_domain"]
        for edge in reg.get("links", [])
        for card in cards
    )


def _open_row(row):
    plan, opened, bridge, revision = row["plan"], row["open"], row["bridge"], row["revision"]
    spec = plan["spec"] if plan else None
    probes = row["probes"]
    index = next(
        (j for j, p in enumerate(probes) if p["result"] and _key(p["spec"]) == _key(spec)), None
    )
    prior = probes[index]["result"] if index is not None else None
    linked = _linked_card(row)
    before = None
    if linked and index is not None and "at_probe" in row:
        before = row["at_probe"] <= index
    result = dict(
        id=row["id"],
        domain=row["domain"],
        wave=row["wave"],
        arm=row["arm"],
        tokens=row["tokens"],
        read=row["read"],
        bridge_from=bridge["from_domain"] if bridge else None,
        answered=_text(row["final"]),
        probes=len(probes),
        invalid_probes=sum(p["result"] is None for p in probes),
        cited_card_fetched=linked,
        lookup_before_target_probe=before,
        unexpected=bool(
            opened
            and opened["verdict"] != "unresolved"
            and (plan["probability"] >= 0.5) != (opened["verdict"] == "support")
        ),
        submitted=bool(plan),
        p=plan["probability"] if plan else None,
        matched_probe=prior["verdict"] if prior else None,
        verdict=opened["verdict"] if opened else None,
        stance=revision["stance"] if revision else None,
    )
    if spec:
        result["spec"] = spec
        if "statistic" in opened:
            result.update(effect=opened["statistic"], stratified=spec.get("by") != "none")
        if "informative" in opened:
            result["finite_informative"] = opened["informative"]
    return result


def _activity(records):
    """No correctness score for arbitrary scientific prose or self-selected questions."""
    plans = [r for r in records if r["submitted"]]
    opened = [r for r in plans if r["verdict"] == "refute"]
    matched = [r for r in plans if r["matched_probe"]]
    bridges = [r for r in records if r["bridge_from"]]
    unexpected = [r for r in plans if r["unexpected"]]
    empirical = [r for r in plans if "effect" in r]
    discrete = [r for r in plans if "finite_informative" in r]
    return dict(
        runs=len(records),
        plans=len(plans),
        submitted_fraction=_rate(len(plans), len(records)),
        final_answers=sum(r["answered"] for r in records),
        known_tokens=sum(r["tokens"] for r in records),
        probes=sum(r["probes"] for r in records),
        invalid_probes=sum(r["invalid_probes"] for r in records),
        reads=sum(r["read"] for r in records),
        declared_bridges=len(bridges),
        other_domain_bridges=sum(r["bridge_from"] != r["domain"] for r in bridges),
        cited_cards_fetched=sum(r["cited_card_fetched"] for r in bridges),
        cited_before_target_probe=sum(r["lookup_before_target_probe"] is True for r in bridges),
        cited_after_target_probe=sum(r["lookup_before_target_probe"] is False for r in bridges),
        open_verdicts=_count((r["verdict"] for r in plans), _OUTCOMES),
        unexpected=len(unexpected),
        revisions_on_unexpected=_count(
            (r["stance"] or "missing" for r in unexpected), (*_STANCES, "missing")
        ),
        revisions=_count((r["stance"] or "missing" for r in plans), (*_STANCES, "missing")),
        revisions_on_refutation=_count(
            (r["stance"] or "missing" for r in opened), (*_STANCES, "missing")
        ),
        high_confidence_refutations=sum(r["p"] >= 0.8 for r in opened),
        mean_asserted_probability=_mean([r["p"] for r in plans]),
        exact_spec_probed=len(matched),
        matched_probe_support_to_refute=sum(
            r["matched_probe"] == "support" and r["verdict"] == "refute" for r in matched
        ),
        matched_probe_refute_to_support=sum(
            r["matched_probe"] == "refute" and r["verdict"] == "support" for r in matched
        ),
        empirical=dict(
            n=len(empirical),
            stratified=sum(r["stratified"] for r in empirical),
            statistic_counts=dict(Counter(r["spec"].get("stat", "unknown") for r in empirical)),
            unresolved=sum(r["effect"] is None for r in empirical),
            near_threshold=sum(
                abs(abs(r["effect"]) - 0.15) <= 0.05 for r in empirical if r["effect"] is not None
            ),
        ),
        discrete=dict(
            n=len(discrete),
            counterexamples=sum(r["verdict"] == "refute" for r in discrete),
            uninformative_support=sum(
                not r["finite_informative"] and r["verdict"] == "support" for r in discrete
            ),
        ),
    )


def analyze(rows):
    """Validate complete arm blocks before deriving any comparisons."""
    blocks = _blocks(rows)
    all_cases = _projects(blocks)
    targets = _subset(all_cases, "wave", 1, exclude=True)
    resolved = _subset(_projects(blocks, drop_unresolved=True), "wave", 1, exclude=True)
    details = [_open_row(r) for r in rows]
    primary = _comparison(targets, resolved, "full", "cold")
    secondary = {
        f"{a}_minus_{b}": _comparison(targets, resolved, a, b)
        for a, b in (("cross", "cold"), ("full", "early"), ("full", "history"), ("full", "cross"))
    }
    return dict(
        projects=len(blocks),
        runs=len(rows),
        targets=len(targets),
        target_anchor_verdicts=_count((r["verdict"] for r in targets.values()), _OUTCOMES),
        primary_full_minus_cold=primary,
        secondary=secondary,
        neutral=_metrics([p["forecasts"]["neutral"] for p in targets.values()]),
        projects_by_id=all_cases,
        open_diagnostics=dict(
            all_runs=_activity(details),
            targets_by_arm={
                arm: _activity([r for r in details if r["arm"] == arm and r["wave"] > 1])
                for arm in _ARMS[3]
            },
            by_wave={
                str(w): {
                    arm: _activity([r for r in details if r["arm"] == arm and r["wave"] == w])
                    for arm in arms
                }
                for w, arms in _ARMS.items()
            },
            by_run=details,
        ),
        notes=[
            "One equal-weight target per project in waves 2 and 3. Early applies only to wave 3.",
            "Brier delta is first minus second. Negative favors the first. Transfers refer to "
            "paired differences in loss, with ties within 1e-12. Hit flips are separate.",
            "Event is support on the fixed anchor. Unresolved means no support. The sensitivity "
            "also drops unresolved historical observations from its baseline.",
            "Missing submissions get 0.5. Probabilities of 0.5 count as predicting support. "
            "Directional accuracy omits missing and exact ties. Confidence is mean max(p, 1-p).",
            "History is Beta(1,1) smoothing on earlier full-arm outcomes in the same domain, "
            "excluding the target lineage. Ocean1 and ocean3 share a mooring.",
            "Self-selected hypotheses differ. Near-threshold counts use absolute empirical "
            "effects within 0.05 of 0.15. Uninformative finite support means no violations and "
            "either no equalities or all equalities. Neither measures scientific correctness.",
            "A declared bridge, retrieval or stated revision alone cannot establish valid transfer "
            "or persistent correction. Probe matches ignore JSON object key order.",
            "Unexpected means p>=0.5 and refuted, or p<0.5 and supported. Citation timing "
            "compares lookup with the first matching exploratory test. A fetch alone is no "
            "evidence that the analogy guided the choice.",
            "No significance or independence assumptions. Host locks and outcome authenticity "
            "must be checked separately. Token totals only include known usage.",
        ],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    args = parser.parse_args(argv)
    rows = json.loads(args.results.read_bytes(), object_pairs_hook=_unique)
    print(json.dumps(analyze(rows), ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
