"""Paired, randomized history paths and independent replication of sealed experiments."""

from collections import Counter
from math import isfinite
from pathlib import Path
from random import Random

import numpy as np

from core.research_learning import digest, required
from shared.lib.private_files import mkdir_private

from .design import _integer, design, dose
from .scoring import index
from .trial import (
    CELL,
    RISKS,
    Trial,
    _record,
    _register,
    _scorer,
    _seal,
    _settled,
    _stage,
    _staged,
    _verify_receipts,
)

POLICIES = "FRZ"  # complete, raw only, reset at every opportunity


def register_paths(directory, plan):
    """Register an external opportunity sequence for each randomized block."""
    cfg = design(plan, sequential=True)
    caps = plan["caps"]
    if (
        not isinstance(caps, list)
        or not caps
        or any(_integer(b, 1) < a for a, b in zip([0] + caps[:-1], caps, strict=True))
        or max(map(dose, cfg["arms"])) != len(caps)
    ):
        raise ValueError("register cumulative opportunity budgets through the final probe")
    opportunity = {}
    for r in plan["sources"]:
        key = (r["stream"], _integer(r["step"], 1))
        if key in opportunity:
            raise ValueError("duplicate opportunity")
        opportunity[key] = r["id"]
    schedules = {}
    for stream in sorted(cfg["streams"]):
        rng = Random(digest([plan["seed"], stream]))
        schedule = [opportunity.get((stream, i)) for i in range(1, len(caps) + 1)]
        if None in schedule or len(cfg["streams"][stream]) != len(caps):
            raise ValueError("incomplete opportunity sequence")
        schedules[stream] = dict(tasks=schedule, allocation=rng.sample(list(POLICIES), 3))
    directory = Path(directory).resolve()
    mkdir_private(directory, exist_ok=False)
    record = dict(plan=plan, design=cfg, schedules=schedules, scorer=_scorer())
    return Paths(directory, _seal(directory, "paths", None, record))


class Paths:
    """Host-only log. An opportunity cannot disappear if it was skipped or stopped."""

    def __init__(self, directory, pin):
        self.directory = Path(directory).resolve()
        self.pin = pin
        self._registration()

    def _registration(self):
        reg, actual = _record(self.directory, "paths", None)
        if self.pin != actual or reg["scorer"] != _scorer():
            raise ValueError("path registration changed")
        return reg

    def _walk(self, pin, *, choosing=False):
        reg = self._registration()
        state = _State(reg)
        anchor = self.pin
        for step in range(1, len(reg["plan"]["caps"]) + 1):
            if not choosing and anchor == pin:
                return state, None
            choices, anchor = _record(self.directory, f"choice-{step}", anchor)
            if choosing and anchor == pin:
                return state, choices
            results, anchor = _record(self.directory, f"result-{step}", anchor)
            state.advance(choices, results)
        if choosing or pin != anchor:
            raise ValueError("wrong path phase")
        return state, None

    def schedule(self, pin):
        state, _ = self._walk(pin)
        return state.schedule()

    def materialize(self, root, pin, read):
        state, _ = self._walk(pin)
        if (self.directory / f"choice-{state.step}.json").exists():
            raise ValueError("already frozen")
        hashes = {r["id"]: r["sha256"] for r in state.plan["sources"]}
        return {
            (c["stream"], c["arm"]): _stage(self.directory, root, pin, c, hashes, read)
            for c in state.schedule()
            if not c["closed"]
        }

    def choose(self, pin, rows):
        state, _ = self._walk(pin)
        state.validate(rows)
        if state.plan["batch"] == "confirm":
            for c in state.schedule():
                if not c["closed"]:
                    _staged(self.directory, pin, c)
        return _seal(self.directory, f"choice-{state.step}", pin, rows)

    def record(self, pin, results, *, read_receipt=None):
        state, choices = self._walk(pin, choosing=True)
        step = state.step
        state.advance(choices, results)
        if state.plan["batch"] == "confirm":
            _verify_receipts(pin, results, read_receipt)
        return _seal(self.directory, f"result-{step}", pin, results)

    def probes(self, pin):
        """Stage one common held-out grid after locking the entire training wave."""
        state, _ = self._walk(pin)
        cfg = state.probes()
        return _register(
            self.directory / "probes", state.plan, cfg, training=dict(start=self.pin, end=pin)
        )


class _State:
    def __init__(self, reg):
        self.plan = reg["plan"]
        self.cfg = reg["design"]
        self.schedules = reg["schedules"]
        self.step = 1
        self.blockers = set()
        self.banned = {
            v
            for r in self.plan["targets"] + self.plan["sources"]
            for v in [r["id"], *r["roots"], r["sha256"]]
        }
        self.arms = {
            (s, a): dict(
                history=[],
                spent=0,
                closed=False,
                results=Counter(),
                families=set(),
                verified=set(),
                snapshots=[[]],
            )
            for s in self.schedules
            for a in POLICIES
        }

    def schedule(self):
        if self.step > len(self.plan["caps"]):
            raise ValueError("all opportunities already recorded")
        rows = []
        for s, spec in self.schedules.items():
            for slot, a in enumerate(spec["allocation"]):
                state = self.arms[s, a]
                rows.append(
                    dict(
                        stream=s,
                        task=spec["tasks"][self.step - 1],
                        arm=a,
                        slot=slot,
                        sources=state["history"].copy(),
                        closed=state["closed"],
                        remaining=self.plan["caps"][self.step - 1] - state["spent"],
                    )
                )
        return rows

    def validate(self, choices):
        proposed = index(choices, CELL)
        expected = index(self.schedule(), CELL)
        if proposed.keys() != expected.keys():
            raise ValueError("every randomized arm must account for the same opportunity")
        for k, row in proposed.items():
            if any(row.get(f) != v for f, v in expected[k].items()):
                raise ValueError("path or history contamination")
            allowed = {"closed"} if row["closed"] else {"run", "skip", "stop"}
            if row.get("action") not in allowed:
                raise ValueError("invalid action or resumed a stopped path")
            for field in ("choice", "alternative", "prediction", "flip"):
                required(row.get(field), 8000)
        return proposed

    def advance(self, choices, results):
        submitted = self.validate(choices)
        # Apply exactly the same independent evidence predicate as for external probes.
        decisions = [dict(c, status="ready") for c in choices]
        waves = dict(
            registration=dict(plan=dict(budget=self.plan["caps"][self.step - 1])),
            decisions=decisions,
        )
        settled = _settled(waves, results)
        for key, c in submitted.items():
            s, t, a = key
            branch = self.arms[s, a]
            outcome = settled.get(key)
            action = c["action"]
            if action == "stop":
                branch["closed"] = True
            branch["results"][action] += 1
            if outcome is None:
                self.blockers.add("pending")
                branch["results"]["pending"] += 1
                branch["closed"] = True
            else:
                if (
                    not isfinite(outcome["spent"])
                    or outcome["spent"] > c["remaining"]
                    or (action == "closed" and outcome["spent"])
                ):
                    raise ValueError("path budget exceeded")
                branch["spent"] += outcome["spent"]
                if any(outcome[k] for k in RISKS):
                    self.blockers.add("training_risk")
                if action != "run" and (outcome["success"] or "artifact" in outcome):
                    raise ValueError("no fabricated evidence or history after stopping")
                if action == "run":
                    artifact = required(outcome.get("artifact"))
                    if artifact in self.banned or not _is_digest(artifact):
                        raise ValueError("invalid, repeated or leaked history artifact")
                    self.banned.add(artifact)
                    if a != "Z":
                        branch["history"].append(artifact)
                    family = self.cfg["streams"][s][t]
                    if outcome["status"] == "settled":
                        branch["families"].add(family)
                    if outcome["success"]:
                        branch["verified"].add(family)
                        branch["results"]["valid_tasks"] += 1
            branch["snapshots"].append(branch["history"].copy())
        self.step += 1

    def probes(self):
        if self.step != len(self.plan["caps"]) + 1:
            raise ValueError("cannot select a favorable checkpoint and stop early")
        snapshots = {
            s: {a: self.arms[s, a[0]]["snapshots"][dose(a)] for a in self.cfg["arms"]}
            for s in self.schedules
        }
        return dict(self.cfg, snapshots=snapshots)


def _is_digest(value):
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _randomization(deltas, seed):
    """One-sided sharp-null test. Swap whole randomized paths within each matched block."""
    n = len(deltas)
    observed = sum(deltas)
    if observed <= 0:
        return 1.0
    if n <= 16:
        masks = np.arange(1 << n)[:, None]
        signs = 1 - 2 * ((masks >> np.arange(n)) & 1)
        return float(np.mean(signs @ deltas >= observed))
    rng = np.random.default_rng(seed)
    exceed = 0
    for _ in range(100):
        signs = rng.integers(0, 2, (200, n)) * 2 - 1
        exceed += int(np.count_nonzero(signs @ deltas >= observed))
    return (exceed + 1) / 20001


def _verified_history(directory, reg):
    link = reg["training"]
    state, _ = Paths(directory, link["start"])._walk(link["end"])
    if state.plan != reg["plan"] or state.probes() != reg["design"]:
        raise ValueError("held-out probes do not match registered histories")
    return state


def verify_paths(directory, reg, report):
    state = _verified_history(directory, reg)
    blocks = state.schedules
    count = len(state.plan["caps"])
    alpha = 0.05 / (5 * len(state.plan["comparisons"]) + 2)
    if report["batch"] != "confirm" or len(blocks) < state.plan.get("min_streams", 10):
        state.blockers.add("insufficient_paths")
    portfolio = {}
    totals = {}
    for a in POLICIES:
        branches = [state.arms[s, a] for s in blocks]
        summary = sum((r["results"] for r in branches), Counter())
        totals[a] = dict(
            {k: summary[k] for k in ("run", "skip", "stop", "closed", "pending", "valid_tasks")},
            opportunities=count * len(blocks),
            verified=sum(len(r["verified"]) for r in branches),
            settled_families=sum(len(r["families"]) for r in branches),
            spent=sum(r["spent"] for r in branches),
        )
    for control in "RZ":
        diffs = [
            len(state.arms[s, "F"]["verified"]) - len(state.arms[s, control]["verified"])
            for s in blocks
        ]
        p = None if "pending" in state.blockers else _randomization(diffs, state.plan["seed"])
        eligible = totals["F"]["opportunities"]
        lo = (sum(diffs) - totals[control]["pending"]) / eligible
        hi = (sum(diffs) + totals["F"]["pending"]) / eligible
        portfolio[f"F/{control}"] = dict(
            lower=lo, upper=hi, observed_drop=hi < 0, randomization_p=p, alpha=alpha
        )
        if lo <= 0 or p is None or p > alpha:
            state.blockers.add("portfolio_" + control)
    passed = {k for k, v in report["comparisons"].items() if v["passes"]}
    controls = {f"F{i}/{a}{i}" for i in (10, 20, count) for a in "RZ"}
    if not report["stage_gains"] or not controls <= passed:
        state.blockers.add("common_probes")
    report["paths"] = dict(
        streams=len(blocks),
        totals=totals,
        portfolio=portfolio,
        blockers=sorted(state.blockers),
        passes=not state.blockers,
    )


def _scope(records):
    return {v for r in records for v in [r["id"], *r["roots"], r["sha256"]]}


def _batch(entries):
    verified = []
    known = set()
    owners = set()
    for sequential, (trial, pin) in zip((False, True), entries, strict=True):
        # Reopen the actual sealed files. Never accept a user-supplied score or verdict.
        if type(trial) is not Trial:
            raise ValueError("expected sealed trial with external pin")
        trial = Trial(trial.directory, trial.pin)
        reg = trial._read("outcomes", pin)["registration"]
        if sequential != ("training" in reg):
            raise ValueError("one fixed trial and one path trial required")
        plan = reg["plan"]
        owners.add(required(plan.get("custodian")))
        verified.append((plan, pin, trial.report(pin)))
        if sequential:
            state = _verified_history(trial.directory.parent, reg)
            if (state.banned - _scope(plan["targets"])) & _scope(verified[0][0]["targets"]):
                raise ValueError("a probe entered the training stream")
            known.update(state.banned)
        else:
            known.update(_scope(plan["sources"] + plan["targets"]))
    if len(owners) != 1:
        raise ValueError("register a single custodian for each time batch")
    return verified, owners.pop(), known


def replicate(initial, repeat):
    """Recheck two batches of (fixed, paths) trial/pin pairs, with independent custody."""
    first, owner, old = _batch(initial)
    later, other, new = _batch(repeat)
    if owner == other:
        raise ValueError("independent replication custodian required")
    prior = [x[1] for x in first]
    if min(p["cutoff"] for p, _, _ in later) <= max(p["cutoff"] for p, _, _ in first):
        raise ValueError("replication must be later")

    if old & new:
        raise ValueError("lineage shared across time batches")
    for batch in (first, later):
        plans = [p for p, _, _ in batch]
        for k in ("model", "software", "tools", "transfer", "budget", "batch"):
            if plans[0][k] != plans[1][k]:
                raise ValueError("fixed and path conditions differ")
        if plans[0]["targets"][0]["domain"] != plans[1]["targets"][0]["domain"]:
            raise ValueError("target domains differ")
        if _scope(plans[1]["targets"]) & _scope(plans[0]["sources"]):
            raise ValueError("a probe entered the training stream")
    for (old_plan, _, _), (new_plan, _, _) in zip(first, later, strict=True):
        if new_plan.get("replicates") != prior:
            raise ValueError("replication lacked advance binding to both prior seals")
        volatile = {"sources", "targets", "seed", "cutoff", "reviewers", "custodian", "replicates"}
        if {k: v for k, v in old_plan.items() if k not in volatile} != {
            k: v for k, v in new_plan.items() if k not in volatile
        } or old_plan["targets"][0]["domain"] != new_plan["targets"][0]["domain"]:
            raise ValueError("protocol changed; start a fresh baseline")
    blockers = []
    for wave, items in (("initial", first), ("repeat", later)):
        fixed, paths = (r for _, _, r in items)
        if not fixed["stage_gains"]:
            blockers.append(wave + "_fixed")
        if not paths["paths"]["passes"]:
            blockers.append(wave + "_paths")
    return dict(
        sustained_growth=not blockers,
        blockers=blockers,
        added_curator_value=all(b[0][2]["added_curator_value"] for b in (first, later)),
        initial=prior,
        repeat=[x[1] for x in later],
    )
