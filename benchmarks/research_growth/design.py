"""Freeze a crossed design from authorized, time-bounded source and target manifests."""

import re
from collections import defaultdict
from random import Random

from core import scientific_judgment
from core.research_learning import digest, required

from .scoring import index


def _integer(x, minimum=0):
    if type(x) is not int or x < minimum:
        raise ValueError(f"expected integer >= {minimum}")
    return x


def _families(records):
    """Connected components of shared material and declared upstream sample/lineage IDs."""
    entries = {}
    for record in records:
        k = record["id"]
        roots = record.get("roots")
        if not isinstance(roots, list) or not roots:
            raise ValueError("unresolved lineage: merge conservatively or hold out")
        if not re.fullmatch("[0-9a-f]{64}", required(record.get("sha256"))):
            raise ValueError("expected material SHA-256")
        # The scientific-judgment clusterer joins by any shared attribute and
        # retains each distinct observation ID once, including conflicting analyses.
        for value in [k, *roots, record["sha256"]]:
            entries[required(value), record["sha256"], k] = record
    return scientific_judgment._clusters(entries)


def _order(groups, seed):
    # Randomize independent families, preserve chronology inside each family.
    rng = Random(seed)
    strata = defaultdict(list)
    for records in groups:
        records.sort(key=lambda r: (r["available_at"], r["id"]))
        strata[required(records[0].get("stratum", "all"))].append([r["id"] for r in records])
    for queue in strata.values():
        queue.sort()
        rng.shuffle(queue)
    result = []
    while strata:
        keys = sorted(strata)
        rng.shuffle(keys)
        for k in keys:
            result.append(strata[k].pop())
            if not strata[k]:
                del strata[k]
    return result


def dose(arm):
    match = re.fullmatch(r"[FRPNZ](0|[1-9][0-9]{0,5})", required(arm))
    if not match:
        raise ValueError("invalid arm")
    return int(match[1])


def design(plan, *, sequential=False):
    """Each registered batch tests one target domain and one history regime."""
    if plan["batch"] not in ("pilot", "confirm") or type(plan["transfer"]) is not bool:
        raise ValueError("expected batch and transfer mode")
    for k in ("model", "software", "tools", "protocol"):
        required(plan[k])
    for k in ("seed", "budget", "cutoff"):
        _integer(plan[k], 0 if k == "seed" else 1)
    if not isinstance(plan["reviewers"], list):
        raise ValueError("reviewers must be a roster")
    judges = [required(r) for r in plan["reviewers"]]
    if not judges or len(set(judges)) != len(judges):
        raise ValueError("expected distinct reviewers")
    if plan["batch"] == "confirm":
        if len(judges) < 3:
            raise ValueError("confirmation requires >=3 independent reviewers")
        for k in ("min_families", "min_streams"):
            _integer(plan[k], 10)
        if type(plan["max_severe"]) not in (float, int) or not 0 < plan["max_severe"] < 1:
            raise ValueError("missing severe risk limit")
        required(plan["power_analysis"])
        for t in plan["targets"]:
            if not isinstance(t.get("guards"), list) or set(t["guards"]) - {
                "false_stop",
                "false_expand",
            }:
                raise ValueError("declare eligible opportunities for each target")
    arms = set()
    pairs = plan["comparisons"]
    if not pairs or len(set(map(tuple, pairs))) != len(pairs):
        raise ValueError("register unique comparisons")
    for a, b in pairs:
        i, j = dose(a), dose(b)
        if b[0] == "Z":
            valid = j == i if sequential else j == 0
        elif b[0] == "F":
            valid = j < i
        else:
            valid = j == i and (not sequential or b[0] == "R")
        if a[0] != "F" or not valid:
            raise ValueError("cross-dose or reversed comparison")
        arms.update((a, b))
    records = plan["sources"] + plan["targets"]
    index(records, ("id",))
    if not plan["targets"] or not plan["sources"]:
        raise ValueError("need authorized sources and unseen targets")
    targets = {r["id"] for r in plan["targets"]}
    domain = required(plan["targets"][0]["domain"]).strip().casefold()
    for r in records:
        source = r["id"] not in targets
        same = required(r["domain"]).strip().casefold() == domain
        expected_same = not (source and plan["transfer"])
        if same != expected_same:
            raise ValueError("domain contamination")
        if source:
            if _integer(r["available_at"]) > plan["cutoff"]:
                raise ValueError("source unavailable at cutoff")
            if plan["transfer"]:
                origins = r.get("derived_from_domains")
                if not isinstance(origins, list) or domain in {
                    required(x).strip().casefold() for x in origins
                }:
                    raise ValueError("missing ancestry or target domain in source ancestry")
    target_groups, streams = {}, defaultdict(list)
    for group in _families(records):
        ids = {r["id"] for r in group}
        if ids & targets:
            if ids - targets:
                raise ValueError("source/target lineage leakage")
            target_groups.update(dict.fromkeys(ids, min(ids)))
            continue
        owners = {required(r["stream"]) for r in group}
        if len(owners) != 1:
            raise ValueError("shared lineage across history streams; merge before registration")
        streams[owners.pop()].append(group)
    if sequential:
        return dict(
            arms=sorted(arms),
            families=target_groups,
            streams={
                key: {r["id"]: min(item["id"] for item in group) for group in groups for r in group}
                for key, groups in streams.items()
            },
        )
    if min(map(len, streams.values())) < max(map(dose, arms)):
        raise ValueError("not enough independent source families")
    prefixes = {s: _order(g, digest([plan["seed"], s])) for s, g in streams.items()}
    return dict(arms=sorted(arms), families=target_groups, streams=prefixes)
