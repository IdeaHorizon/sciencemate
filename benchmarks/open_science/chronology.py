"""Descriptive, post hoc checks on an audited results.json. No data or API access.

A turn is one assistant response. The host executes calls in sequence but their
arguments were all generated before *any* result from that turn was available.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from pathlib import Path

from . import score

_STANCES = ("retain", "defer", "withdraw", "narrow")
_COMPARISONS = (("full", "cold"), ("cross", "cold"), ("full", "early"), ("full", "cross"))


def _check(ok, msg):
    if not ok:
        raise ValueError(msg)


def _spec(spec):
    """Match trial.identity, including positive integer rescalings of finite tests."""
    if "terms" not in spec:
        return score._key(spec)
    terms = sorted(spec["terms"], key=lambda t: t["feature"])
    divisor = math.gcd(spec["offset"], *(t["weight"] for t in terms))
    return score._key(
        dict(
            offset=spec["offset"] // divisor,
            terms=[dict(feature=t["feature"], weight=t["weight"] // divisor) for t in terms],
        )
    )


def _timing(lookup, step):
    if lookup is None or step is None:
        return None
    return "earlier" if lookup < step else "same_turn" if lookup == step else "later"


def _trace(row):
    """Use successful calls only. Verify alignment to avoid crediting rejected actions."""
    consult = freeze = reflect = cited = at = None
    valid = []
    explored = []
    calls = same_turn = rejected = 0
    for i, turn in enumerate(row["turns"], 1):
        events = turn["calls"]
        if "receipt" in turn:
            _check(turn["receipt"]["tools"] == [c["name"] for c in events], "turn receipt")
        calls += len(events)
        same_turn += int(len(events) > 1)
        for event in events:
            name, result = event["name"], event["result"]
            if "error" in result:
                rejected += 1
                continue
            args = json.loads(event["args"], object_pairs_hook=score._unique)
            if name == "consult":
                _check(consult is None and freeze is None, "consult order")
                consult, at = i, len(explored)
                cards = row["cards"]
                _check(len(cards) == len(result["cases"]), "card count")
                for j, (card, shown) in enumerate(zip(cards, result["cases"], strict=True), 1):
                    _check(
                        shown["card"] == j
                        and all(
                            card[k] == shown[k]
                            for k in ("contract", "summary", "forecast", "verdict")
                        ),
                        "card display",
                    )
            elif name == "explore":
                batch = result["probes"]
                _check(freeze is None and args["tests"] == [p["spec"] for p in batch], "explore")
                explored.extend(batch)
                valid.extend((i, p) for p in batch if p["result"])
            elif name == "freeze":
                link = args.pop("bridge", None)
                _check(
                    freeze is None
                    and result["frozen"] is True
                    and result["confirmation"] == row["open"]
                    and args == row["plan"],
                    "lock",
                )
                freeze = i
                if link:
                    _check(
                        consult
                        and type(link["card"]) is int
                        and 1 <= link["card"] <= len(row["cards"]),
                        "citation index",
                    )
                    cited = link["card"]
                    _check(
                        row["bridge"]
                        and all(
                            link[k].strip() == row["bridge"][k]
                            for k in ("roles", "target_test", "mismatch")
                        ),
                        "bridge declaration",
                    )
            elif name == "reflect":
                _check(
                    freeze and not reflect and result["stored"] is True and args == row["revision"],
                    "reassessment",
                )
                reflect = i
            else:
                raise ValueError("unknown successful tool")
    _check(score._key(explored) == score._key(row["probes"]), "probe trace")
    _check(
        bool(consult) == row["read"]
        and at == row.get("at_probe")
        and (consult or not row["cards"]),
        "consult trace",
    )
    _check(
        bool(freeze) == bool(row["plan"])
        and bool(cited) == bool(row["bridge"])
        and bool(reflect) == bool(row["revision"]),
        "missing action",
    )
    if row["final"] is not None:
        _check(row["turns"] and not row["turns"][-1]["calls"], "final turn")
    selected = probe = None
    if freeze:
        identity = _spec(row["plan"]["spec"])
        selected, probe = next((t, p) for t, p in valid if _spec(p["spec"]) == identity)
    return dict(
        consult=consult,
        first_valid=valid[0][0] if valid else None,
        selected=selected,
        selection_probe_verdict=probe["result"]["verdict"] if probe else None,
        freeze=freeze,
        reflect=reflect,
        cited_index=cited,
        calls=calls,
        batched_turns=same_turn,
        rejected=rejected,
        consult_with_valid_probe=any(t == consult for t, _ in valid),
    )


def _sources(row, previous, index):
    """Only full results in earlier waves can contribute a displayed card."""
    grants = {}
    for grant in row["grants"]:
        key = (grant["id"], grant["digest"])
        _check(key in index and key not in grants, "unknown or duplicate grant")
        cid, kind = index[key]
        origin = previous[cid]
        _check(
            cid == grant["project"]
            and origin["wave"] < row["wave"]
            and origin["lineage"] != row["lineage"]
            and row["arm"] != "cold"
            and (row["arm"] != "cross" or origin["domain"] != row["domain"])
            and (row["arm"] != "early" or origin["wave"] == 1),
            "grant policy",
        )
        grants[key] = (cid, kind)
    fetched = {}
    for card in row["cards"]:
        key = (card["id"], card["digest"])
        _check(key in grants, "card without grant")
        cid, kind = grants[key]
        _check(
            card["contract"]["domain"] == previous[cid]["domain"]
            and card["contract"]["scope"]["population"] == cid
            and cid not in fetched,
            "card provenance",
        )
        fetched[cid] = "open" if kind == "finding" else "anchor"
    return fetched


def _citation(row, trace, kinds):
    if not row["bridge"]:
        return None
    idx = trace["cited_index"] - 1
    card, bridge = row["cards"][idx], row["bridge"]
    uses = [
        (e["target"], e["pinned"]) for e in row["registration"]["links"] if e["relation"] == "uses"
    ]
    _check(
        uses == [(card["id"], card["digest"])]
        and bridge["from_domain"] == card["contract"]["domain"],
        "unpinned citation",
    )
    spec = row["plan"]["spec"]
    fields = (
        {t["feature"] for t in spec["terms"]}
        if "terms" in spec
        else {spec["x"], spec["y"], spec["by"]} - {"none"}
    )
    words = set(re.findall(r"[a-z0-9_]+", bridge["target_test"].lower()))
    return dict(
        project=list(kinds)[idx],
        source_kind=list(kinds.values())[idx],
        **bridge,
        spec=spec,
        source_spec=card["contract"]["spec"],
        other_domain=row["domain"] != bridge["from_domain"],
        curator_idea=bool(card.get("proposal")),
        fields_not_named=sorted(f for f in fields if f.lower() not in words),
    )


def _record(row, previous, index):
    trace = _trace(row)
    kinds = _sources(row, previous, index)
    fetched = list(kinds)
    citation = _citation(row, trace, kinds)
    plan = row["plan"]
    outcome = row["open"]["verdict"] if plan else None
    looked = trace["consult"] if fetched else None
    forecast_seen = _timing(looked, trace["freeze"]) == "earlier"
    choice_seen = _timing(looked, trace["selected"]) == "earlier"
    saw_probe = bool(plan and trace["selected"] < trace["freeze"])
    stance = row["revision"]["stance"] if trace["reflect"] else None
    post = stance if stance and trace["reflect"] > trace["freeze"] else None
    answered = score._text(row["final"])
    return dict(
        id=row["id"],
        wave=row["wave"],
        arm=row["arm"],
        domain=row["domain"],
        lineage=row["lineage"],
        turns=trace,
        fetched=fetched,
        card_types=kinds,
        visible_before_freeze=fetched if forecast_seen else [],
        lookup_vs_selection=_timing(looked, trace["selected"]),
        lookup_vs_first_probe=_timing(looked, trace["first_valid"]),
        lookup_vs_freeze=_timing(looked, trace["freeze"]),
        citation=citation,
        application_opportunity=bool(citation and choice_seen and saw_probe),
        probe_visible_at_freeze=saw_probe,
        submitted=bool(plan),
        answered=answered,
        complete=bool(plan and answered),
        verdict=outcome,
        unexpected=bool(
            plan
            and outcome != "unresolved"
            and (plan["probability"] >= 0.5) != (outcome == "support")
        ),
        stance=stance,
        post_result_stance=post,
        correction_action=post in ("narrow", "withdraw"),
    )


def _paths(record, previous):
    """Two visible edges, not merely two grants or a claimed dependence."""
    paths = []
    for src in record["visible_before_freeze"]:
        middle = previous[src]
        for upstream in middle["visible_before_freeze"]:
            origin = previous[upstream]
            if origin["domain"] == record["domain"] or origin["lineage"] == record["lineage"]:
                paths.append(
                    dict(
                        upstream=upstream,
                        via=src,
                        via_card=record["card_types"][src],
                        upstream_card=middle["card_types"][upstream],
                        same_domain=origin["domain"] == record["domain"],
                        same_lineage=origin["lineage"] == record["lineage"],
                        upstream_cited=(middle["citation"] or {}).get("project") == upstream,
                        via_cited=(record["citation"] or {}).get("project") == src,
                        visible_before_both_probes=(
                            record["lookup_vs_selection"]
                            == middle["lookup_vs_selection"]
                            == "earlier"
                        ),
                    )
                )
    return paths


def _corrections(records):
    after = Counter(r["post_result_stance"] for r in records)
    return dict(
        n=len(records),
        no_reassessment=sum(not r["stance"] for r in records),
        same_turn=sum(bool(r["stance"] and not r["post_result_stance"]) for r in records),
        after_result={k: after[k] for k in _STANCES},
        actions=sum(r["correction_action"] for r in records),
    )


def _counts(records):
    cited = [r for r in records if r["citation"]]
    opened = [r for r in records if r["submitted"]]

    def timings(items):
        return {
            k: sum(r["lookup_vs_selection"] == k for r in items)
            for k in ("earlier", "same_turn", "later")
        }

    def paths(kind, cited_only=False):
        return sum(
            any(p[kind] and (not cited_only or p["via_cited"]) for p in r["indirect"])
            for r in records
        )

    return dict(
        runs=len(records),
        submitted=len(opened),
        answered=sum(r["answered"] for r in records),
        complete=sum(r["complete"] for r in records),
        probe_visible_at_freeze=sum(r["probe_visible_at_freeze"] for r in opened),
        rejected_calls=sum(r["turns"]["rejected"] for r in records),
        lookups=sum(r["turns"]["consult"] is not None for r in records),
        nonempty=sum(bool(r["fetched"]) for r in records),
        lookup_batched_with_valid_probe=sum(
            r["turns"]["consult_with_valid_probe"] for r in records
        ),
        archive_before_first_probe=sum(r["lookup_vs_first_probe"] == "earlier" for r in records),
        archive_vs_selected_probe=timings(opened),
        archive_before_freeze=sum(bool(r["visible_before_freeze"]) for r in records),
        archive_same_turn_as_freeze=sum(r["lookup_vs_freeze"] == "same_turn" for r in records),
        visible_cards_at_freeze=dict(
            Counter(r["card_types"][cid] for r in records for cid in r["visible_before_freeze"])
        ),
        cited=len(cited),
        anchor_citations=sum(r["citation"]["source_kind"] == "anchor" for r in cited),
        cited_vs_selected_probe=timings(cited),
        other_domain_citations=sum(r["citation"]["other_domain"] for r in cited),
        cited_with_curator_idea=sum(r["citation"]["curator_idea"] for r in cited),
        cited_missing_literal_field=sum(bool(r["citation"]["fields_not_named"]) for r in cited),
        application_opportunities=sum(r["application_opportunity"] for r in cited),
        other_domain_opportunities=sum(
            r["application_opportunity"] and r["citation"]["other_domain"] for r in cited
        ),
        indirect_same_domain=paths("same_domain"),
        indirect_same_lineage=paths("same_lineage"),
        cited_intermediary_same_domain=paths("same_domain", True),
        cited_intermediary_same_lineage=paths("same_lineage", True),
        reassessment=dict(
            all_submitted=_corrections(opened),
            refuted=_corrections([r for r in opened if r["verdict"] == "refute"]),
            unexpected=_corrections([r for r in opened if r["unexpected"]]),
            unexpected_refuted=_corrections(
                [r for r in opened if r["unexpected"] and r["verdict"] == "refute"]
            ),
        ),
    )


def _paired(blocks, records, projects, left, right):
    eligible, submitted, complete, same, exact, clean = [], [], [], [], [], []
    for cid, group in blocks.items():
        if left not in group or right not in group:
            continue
        eligible.append(cid)
        a, b = records[cid, left], records[cid, right]
        if not (a["indirect"] or b["indirect"]):
            clean.append(cid)
        if not (a["submitted"] and b["submitted"]):
            continue
        submitted.append(cid)
        if a["complete"] and b["complete"]:
            complete.append(cid)
        x, y = group[left]["plan"]["spec"], group[right]["plan"]["spec"]
        if score._key(x) == score._key(y):
            exact.append(cid)
        if _spec(x) == _spec(y):
            _check(a["verdict"] == b["verdict"], "same test changed verdict")
            same.append(cid)

    def coverage(field):
        counts = Counter(
            (records[cid, left][field], records[cid, right][field]) for cid in eligible
        )
        return dict(
            both=counts[True, True],
            first_only=counts[True, False],
            second_only=counts[False, True],
            neither=counts[False, False],
        )

    def subset(ids):
        paired = score._paired({cid: projects[cid] for cid in ids}, left, right)
        return dict(ids=ids, **{k: paired[k] for k in ("n", "delta", "helped", "harmed", "tied")})

    return dict(
        coverage={k: coverage(k) for k in ("submitted", "answered", "complete")},
        all_targets=subset(eligible),
        both_submitted=subset(submitted),
        both_complete=subset(complete),
        exact_spec_ids=exact,
        both_submitted_same_test=subset(same),
        both_submitted_different_test=subset([cid for cid in submitted if cid not in same]),
        both_complete_same_test=subset([cid for cid in complete if cid in same]),
        both_complete_different_test=subset([cid for cid in complete if cid not in same]),
        no_observed_indirect_path=subset(clean),
    )


def _analyze(rows):
    blocks = score._blocks(rows)
    projects = score._projects(blocks)
    records, previous, index = {}, {}, {}
    for row in rows:
        r = _record(row, previous, index)
        r["indirect"] = _paths(r, previous)
        records[r["id"], r["arm"]] = r
        if r["arm"] == "full" and r["wave"] < 3:
            previous[r["id"]] = r
            if row["plan"]:
                for kind in ("finding", "common_finding"):
                    node = row[kind]
                    key = node["id"], node["digest"]
                    _check(key not in index, "duplicate source")
                    index[key] = (r["id"], kind)
    details = list(records.values())
    return dict(
        all_runs=_counts(details),
        targets_by_arm={
            arm: _counts([r for r in details if r["arm"] == arm and r["wave"] > 1])
            for arm in score._ARMS[3]
        },
        by_wave={
            str(w): {
                arm: _counts([r for r in details if r["arm"] == arm and r["wave"] == w])
                for arm in arms
            }
            for w, arms in score._ARMS.items()
        },
        paired_anchor={
            f"{a}_minus_{b}": _paired(blocks, records, projects, a, b) for a, b in _COMPARISONS
        },
        by_run=details,
        notes=[
            "Post hoc descriptions of audited logs. Check locks and data independently. "
            "Turn numbers start at 1. Same-response tool results cannot guide sibling calls.",
            "Timing uses nonempty returns and the first valid probe of the chosen test. "
            "Finite tests ignore term order and common positive integer scale including offset.",
            "An application opportunity needs a pinned citation, a card before that probe, "
            "and the probe before freeze. It does not demonstrate use. Literal missing field "
            "names in target_test are review prompts, not a semantic mismatch score.",
            "Narrow or withdraw after confirmation counts as an action, not proof of repair. "
            "An unexpected result is support below .5 or refutation at or above .5.",
            "Indirect counts are affected runs, not paths. Both source and target saw the "
            "respective cards before freeze. The intermediary may only transmit a forecast. "
            "No inference that the first case was quoted or changed either decision.",
            "Delta is paired anchor Brier, first minus second. Missing forecasts get .5. "
            "Complete means submitted with final answer. Subsets conditioned on behavior "
            "are descriptive, not randomized. No comparison of open outcomes as scores.",
        ],
    )


def analyze(rows):
    try:
        return _analyze(rows)
    except (
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        StopIteration,
        ZeroDivisionError,
    ) as exc:
        raise ValueError("incomplete chronology") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    args = parser.parse_args(argv)
    rows = json.loads(args.results.read_bytes(), object_pairs_hook=score._unique)
    print(json.dumps(analyze(rows), ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
