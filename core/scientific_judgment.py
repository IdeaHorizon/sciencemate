"""Transfer performance only after comparing it to the target's local decision rule.

The host owns pilot splits, context, units, a disjoint evaluation set, and the
meaning of a lineage. The agent commits a method and a probability of attaining
the minimum held-out loss. Neither pilot windows nor alternatives are replicates.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from statistics import fmean

from . import autonomous_learning as learn
from . import method_comparisons as pairs
from .research_learning import digest, encode

POLICY = "paired-local-v1"
MARGIN = 0.02
MAX_HARM = 0.10


@dataclass(frozen=True)
class Judgment:
    """Host-defined, pre-outcome covariates and matched, equally weighted pilots."""

    design: str
    baseline: str
    metric: str
    unit: str
    context: dict[str, str]
    pilots: list[dict[str, float]]

    def validate(self, choices):
        learn._label(self.design)
        learn._label(self.metric)
        if not isinstance(self.unit, str) or not re.fullmatch(r"[\w .%°/+^-]{0,32}", self.unit):
            raise ValueError("invalid units")
        if len(choices) != 1 or not isinstance(self.context, dict) or len(self.context) > 6:
            raise ValueError("one menu and bounded context required")
        for k, v in self.context.items():
            learn._label(k)
            learn._label(v)
        menu = set(next(iter(choices.values())))
        if not 2 <= len(menu) <= 12 or self.baseline not in menu:
            raise ValueError("invalid judgment menu")
        if not isinstance(self.pilots, list) or not 2 <= len(self.pilots) <= 16:
            raise ValueError("two to sixteen local pilots required")
        for row in self.pilots:
            _validate_losses(menu, row)

    def stratum(self):
        return digest(
            [
                POLICY,
                self.design,
                self.baseline,
                self.metric,
                self.unit,
                self.context,
                len(self.pilots),
            ]
        )

    def local(self):
        # Minimise mean local loss, with a predeclared baseline as tie-breaker.
        return min(
            self.pilots[0], key=lambda m: (fmean(r[m] for r in self.pilots), m != self.baseline, m)
        )


def _validate_losses(menu, row):
    if (
        not isinstance(row, dict)
        or row.keys() != menu
        or any(type(v) not in (int, float) or not 0 <= v <= 1e100 for v in row.values())
    ):
        raise ValueError("complete, finite, non-negative loss panel required")


def _gain(row, local, candidate, uncertainty=0):
    """Positive if switching from the local method improves held-out performance."""
    scale = (row[local] + row[candidate]) / 2
    difference = row[local] - row[candidate]
    if not scale or abs(difference) <= uncertainty:
        return 0.0
    return difference / scale


def _clusters(entries):
    """Pool connected observations conservatively, retaining every adverse window."""
    parents = {}

    def find(x):
        parents.setdefault(x, x)
        while parents[x] != x:
            parents[x] = parents[parents[x]]
            x = parents[x]
        return x

    for p, s, o in entries:
        for key in (("p", p), ("s", s)):
            parents[find(key)] = find(("o", o))
    groups = defaultdict(dict)
    for (p, s, o), sample in entries.items():
        groups[find(("o", o))][o] = sample
    return [list(rows.values()) for rows in groups.values()]


def assess(target, samples, blocked=()):
    """Stress-test fixed alternatives against what each donor's pilots would choose.

    These are descriptive guardrails, not a confidence bound or causal estimate.
    No method names from failed historical tests are sent to the model.
    """
    local = target.local()
    result = dict(policy=POLICY, independent=len(samples), action="abstain")
    if len(samples) < max(3, len(target.pilots[0])):
        return dict(result, reason="insufficient_replication")
    eligible = []
    reason = "no_stable_increment"
    for method in sorted(target.pilots[0]):
        if method in blocked:
            continue
        pilot_mean = {k: fmean(row[k] for row in target.pilots) for k in target.pilots[0]}
        gains = [
            fmean(_gain(row, base, method, noise) for base, row, noise in group)
            for group in samples
        ]
        # A method can beat each donor's pilot choice yet lose to the
        # specific alternative this target would give up.
        versus_local = [
            fmean(_gain(row, local, method, noise) for _, row, noise in group) for group in samples
        ]
        worst = min(
            _gain(row, b, method, noise)
            for group in samples
            for base, row, noise in group
            for b in (base, local)
        )
        wins = sum(x > MARGIN for x in gains)
        worst_loo = (math.fsum(gains) - max(gains)) / (len(gains) - 1)
        if wins < 2 or worst_loo <= MARGIN:
            continue
        if worst < -MAX_HARM or (
            method != local
            and (math.fsum(versus_local) - max(versus_local)) / (len(samples) - 1) <= MARGIN
        ):
            reason = "historical_harm"
            continue
        if method != local and (
            _gain(pilot_mean, local, method) < -MAX_HARM
            or all(_gain(p, local, method) < -MARGIN for p in target.pilots)
        ):
            reason = "consistent_local_counterevidence"
            continue
        eligible.append(
            (
                worst_loo,
                method,
                dict(
                    meaningful_wins=wins,
                    meaningful_harms=sum(x < -MARGIN for x in gains),
                    worst_gain=worst,
                    mean_gain_vs_target_method=fmean(versus_local),
                    mean_gain=fmean(gains),
                    min_leave_one_out_mean=worst_loo,
                ),
            )
        )
    if not eligible:
        return dict(result, reason=reason)
    _, winner, stats = max(eligible)
    result.update(
        action="corroborate" if winner == local else "consider", candidate=winner, **stats
    )
    return result


def challenge(target, samples, transfer):
    """Surface a replicated counterexample without endorsing a change in policy.

    Agreement with the donor's pilot is informative about the relative ordering
    of two methods, but contributes zero to the value of overriding that pilot.
    Keep these two estimands separate, including in the tool response.
    """
    if transfer.get("reason") != "no_stable_increment" or len(samples) < max(
        3, len(target.pilots[0])
    ):
        return transfer
    local = target.local()
    for alt in sorted(set(target.pilots[0]) - {local}):
        if not all(
            _gain(row, other, alt, noise) > 0
            for group in samples
            for _, row, noise in group
            for other in row
            if other != alt
        ):
            continue
        paired = [
            fmean(_gain(row, local, alt, noise) for _, row, noise in group) for group in samples
        ]
        floor = (math.fsum(paired) - max(paired)) / (len(paired) - 1)
        if sum(v > MARGIN for v in paired) < 2 or floor <= MARGIN:
            continue
        here = [_gain(p, local, alt) for p in target.pilots]
        if all(v < -MARGIN for v in here):
            continue
        return dict(
            transfer,
            action="compare",
            contrast_policy="unanimous-v1",
            comparator=alt,
            versus=local,
            stronger_on_all_matched_holdouts=True,
            min_leave_one_out_pair_gain=floor,
            donor_groups_where_pilot_differed=sum(
                any(base != alt for base, _, _ in group) for group in samples
            ),
            target_pilots_against=sum(x < -MARGIN for x in here),
            target_worst_gain=min(here),
            interpretation="Contrast only. Benefit from overriding pilots remains unproven.",
        )
    return transfer


def _history(db, binding, spec, node, target, allowed):
    """Reconstruct only intact, live, host-attested panels. Never infer missing arms."""
    if not pairs.exists(db):
        return {}
    rows = db.execute(
        """
        SELECT c.*, b.spec,b.cohort,b.protocol,g.body AS grant_body,
               e.body, p.body AS plan, r.body AS settlement,d.body AS decision_body
        FROM method_bindings b JOIN method_comparisons c USING(scope,actor)
        JOIN events g ON g.scope=c.scope AND g.id=b.actor AND g.kind='method_binding'
        JOIN events e ON e.scope=c.scope AND e.id=c.id AND e.kind='method_comparison'
        JOIN events p ON p.scope=c.scope AND p.id=c.decision AND p.kind='judgment_plan'
        JOIN events r ON r.scope=c.scope AND r.id=c.decision AND r.kind='judgment_result'
        JOIN events d ON d.scope=c.scope AND d.id=c.decision AND d.kind='decision'
        WHERE b.actor=? AND b.cohort=? AND b.protocol=? AND b.enabled=1
          AND c.retired=0 AND c.metric=? AND c.unit=?
          AND json_extract(p.body,'$.stratum')=?
        """,
        (
            binding["actor"],
            binding["cohort"],
            binding["protocol"],
            target.metric,
            target.unit,
            target.stratum(),
        ),
    )
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["scope"], row["decision"]].append(row)
    entries = {}
    for key, group in grouped.items():
        head = group[0]
        source = learn._validated_binding(head, head["grant_body"])
        project = learn._project_witness(db, head, source)
        if (
            node not in source["nodes"]
            or project in ("legacy", spec["project"])
            or source["lineage"] == spec["lineage"]
        ):
            continue
        plan = json.loads(head["plan"])
        settlement = json.loads(head["settlement"])
        decision = json.loads(head["decision_body"])
        receipt = digest([key, plan, settlement])
        if allowed is not None and receipt not in allowed:
            continue
        if sorted(r["id"] for r in group) != settlement["pairs"]:
            continue  # retired, superseded or incomplete
        if (
            digest(plan) not in decision["refs"]
            or plan["actor"] != binding["actor"]
            or plan["protocol"] != binding["protocol"]
            or settlement["plan"] != digest(plan)
        ):
            raise ValueError("invalid judgment provenance")
        losses = {}
        for row in group:
            body = pairs._check(row)
            if (
                encode(body["choice"]) != decision["choice"]
                or body["output"] != settlement["output"]
                or body["uncertainty"] != settlement["uncertainty"]
            ):
                raise ValueError("mixed panels")
            losses[body["baseline"]] = body["baseline_loss"]
            losses[next(iter(body["choice"].values()))] = body["loss"]
        _validate_losses(set(target.pilots[0]), losses)
        if digest(losses) != settlement["losses"]:
            raise ValueError("inconsistent held-out losses")
        # The measured output may include the selected method. Deduplicate on
        # the entire vector independently of what the originating agent chose.
        canonical = digest({k: float(v) or 0.0 for k, v in losses.items()})
        witness = (project, source["lineage"], canonical)
        entries[receipt] = (
            witness,
            (
                plan["local"],
                {k: float(v) or 0.0 for k, v in losses.items()},
                float(settlement["uncertainty"]) or 0.0,
            ),
        )
    return entries


def snapshot(book, db, target, allowed=None, *, show_contrasts=False):
    binding, spec = learn._bound(book, db)
    node = book.state.node_type
    if node not in spec["nodes"]:
        raise PermissionError("study node changed")
    spec = dict(spec, project=learn._project_witness(db, binding, spec))
    entries = _history(db, binding, spec, node, target, allowed)
    if allowed is not None and entries.keys() != allowed:
        raise PermissionError("judgment evidence withdrawn")
    # Never choose between conflicting accounts of an identical holdout.
    by_output = defaultdict(set)
    for (_, _, out), sample in entries.values():
        by_output[out].add(encode(sample))
    matched = {w: s for w, s in entries.values() if len(by_output[w[2]]) == 1}
    samples = _clusters(matched)
    checks = learn._view(db, binding, spec, node, full=True)
    blocked = [
        next(iter(r["choice"].values())) for r in checks["records"] if r["direction"] == "refutes"
    ]
    transfer = assess(target, samples, blocked)
    if any(len(values) > 1 for values in by_output.values()):
        transfer = dict(
            policy=POLICY, action="abstain", independent=len(samples), reason="disputed_panel"
        )
    if show_contrasts and not blocked:
        transfer = challenge(target, samples, transfer)
    view = dict(**vars(target), local=target.local(), transfer=transfer)
    if blocked:
        view["procedure_recheck_required"] = blocked
        if view["local"] in blocked:
            raise ValueError("local winner requires an independent procedure recheck")
    return view, frozenset(entries)


def verify(book, db, run):
    view, _ = snapshot(book, db, run.judgment, run.sources, show_contrasts=run.show_contrasts)
    if digest(view) != run.view_digest:
        raise PermissionError("judgment changed after binding")
    return view


def plan(book, run, probability):
    if type(probability) not in (int, float) or not 0 <= probability <= 1:
        raise ValueError("probability of attaining minimum held-out loss required")
    with book.transaction() as db:
        view = verify(book, db, run)
    return dict(
        actor=run.identity,
        protocol=run.protocol,
        stratum=run.judgment.stratum(),
        local=view["local"],
        view=view,
        sources=digest(sorted(run.sources)),
        probability=probability,
    )


def settle(book, db, key, panel, choice, output, receipts):
    record = db.execute(
        "SELECT body FROM events WHERE scope=? AND kind='judgment_plan' AND id=?", (book.scope, key)
    ).fetchone()
    if not record:
        return
    run = book.state._checked_run
    view = verify(book, db, run)
    frozen = json.loads(record[0])
    if frozen["view"] != view or (panel.metric, panel.unit) != (view["metric"], view["unit"]):
        raise ValueError("different judgment or metric")
    _validate_losses(set(view["pilots"][0]), panel.losses)
    selected = next(iter(choice.values()))
    best = min(panel.losses.values())
    attained = panel.losses[selected] == best
    book._append(
        db,
        "judgment_result",
        key,
        dict(
            plan=digest(frozen),
            pairs=sorted(receipts),
            output=output,
            uncertainty=panel.uncertainty,
            losses=digest(panel.losses),
            attained_minimum=attained,
            brier=(frozen["probability"] - int(attained)) ** 2,
            gain_over_local=_gain(panel.losses, view["local"], selected, panel.uncertainty),
        ),
    )
