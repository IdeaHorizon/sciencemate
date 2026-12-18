"""Host-attested paired losses kept separate from procedural validity.

A relatively poor fit is evidence about performance in a sampled population.
It cannot veto an otherwise valid implementation, qualify a Skill, or prove
a universal ranking. Only aggregate differences leave the source workspace.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict

from .research_learning import digest, encode, required

_SCHEMA = """CREATE TABLE IF NOT EXISTS method_comparisons (
 scope TEXT NOT NULL, actor TEXT NOT NULL, decision TEXT NOT NULL, metric TEXT NOT NULL,
 unit TEXT NOT NULL, baseline TEXT NOT NULL, id TEXT NOT NULL, retired INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(scope,actor,decision,metric,unit,baseline), UNIQUE(scope,id))"""


def exists(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='method_comparisons'"
        ).fetchone()
        is not None
    )


def effective_outcomes(db):
    """One current outcome per decision, preserving all historical events.

    Comparison-only measurements settle a prediction without inventing a hard
    verdict. Revoking a hard check reopens that check even if a loss was logged.
    """
    tables = {
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'method_%'"
        )
    }
    if "method_checks" not in tables:
        return """SELECT id, json_extract(body,'$.passed') passed,
                    json_extract(body,'$.brier') brier
                    FROM events WHERE scope=:scope AND kind='outcome'"""
    sql = """SELECT o.id,
             CASE WHEN c.id IS NULL THEN json_extract(o.body,'$.passed')
                  WHEN c.verdict='pass' THEN 1 WHEN c.verdict='fail' THEN 0 END passed,
             json_extract(o.body,'$.brier') brier
             FROM events o LEFT JOIN method_checks c ON c.scope=o.scope AND c.decision=o.id
             LEFT JOIN method_bindings b ON b.scope=c.scope AND b.actor=c.actor
             WHERE o.scope=:scope AND o.kind='outcome'
               AND (c.id IS NULL OR (c.retired=0 AND b.enabled=1))"""
    if "method_comparisons" in tables:
        sql += """ UNION ALL SELECT DISTINCT c.decision, NULL,
                     json_extract(j.body,'$.brier') FROM method_comparisons c
                   JOIN method_bindings b USING(scope,actor)
                   LEFT JOIN events j ON j.scope=c.scope AND j.kind='judgment_result'
                     AND j.id=c.decision
                   WHERE c.scope=:scope AND b.enabled=1 AND c.retired=0
                   AND (j.id IS NULL OR NOT EXISTS (
                       SELECT 1 FROM json_each(j.body,'$.pairs') p WHERE NOT EXISTS (
                         SELECT 1 FROM method_comparisons x WHERE x.scope=c.scope
                           AND x.actor=c.actor AND x.id=p.value AND x.retired=0)))
                   AND NOT EXISTS (SELECT 1 FROM events e WHERE e.scope=c.scope
                        AND e.kind='outcome' AND e.id=c.decision)"""
    return sql


def retire(db, identity, receipt):
    if not exists(db):
        return False
    retired = bool(
        db.execute(
            """UPDATE method_comparisons SET retired=1 WHERE scope=? AND actor=?
           AND id=? AND retired=0""",
            (*identity, receipt),
        ).rowcount
    )
    if retired:
        db.execute(
            """UPDATE jobs SET status='archived' WHERE scope=? AND mode='review'
               AND status IN ('ready','deferred','proposed')
               AND json_extract(payload,'$[0].kind')='comparison'
               AND json_extract(payload,'$[0].ref')=?""",
            (identity[0], receipt),
        )
    return retired


def _performance(body):
    if body["loss"] is None or body["baseline_loss"] is None:
        return "unknown", None
    delta = body["loss"] - body["baseline_loss"]
    if not math.isfinite(delta):
        raise ValueError("non-finite loss difference")
    if abs(delta) <= body["uncertainty"]:
        return "indeterminate", delta
    return ("better" if delta < 0 else "worse"), delta


def _summary(body):
    # No raw values, raw data, paths, output digests or supersession reasons.
    return {
        **{k: body[k] for k in ("topic", "conditions", "choice", "metric", "unit", "baseline")},
        "relative_performance": _performance(body)[0],
        "interpretation": "Relative to this comparator only. No procedural verdict.",
    }


def _check(row):
    if not row["body"]:
        raise ValueError("missing comparison")
    body = json.loads(row["body"])
    if digest(body) != row["id"] or any(
        body[k] != row[k] for k in ("actor", "decision", "metric", "unit", "baseline", "protocol")
    ):
        raise ValueError("invalid comparison")
    return body


def submit_comparison(
    state,
    *,
    decision_id,
    choice,
    loss,
    baseline_loss,
    output,
    metric="loss",
    unit="",
    baseline="reference",
    uncertainty=0.0,
    supersedes=None,
    reason=None,
    queue_review=False,
):
    """Record loss minus baseline loss. Both values use the same data and units.

    Each decision may also have a separate procedural check. A replacement pins
    the exact current receipt, preserving its former data in immutable events.
    """
    from .autonomous_learning import _writable

    book = _writable(state)
    with book.transaction(write=True) as db:
        result, ref = _append_pair(
            book,
            db,
            decision_id,
            choice,
            output,
            metric,
            unit,
            loss,
            baseline,
            baseline_loss,
            uncertainty,
            supersedes,
            reason,
        )
    if queue_review:
        from .learning_review import queue

        result["review"] = queue(book, [ref])
    return result


def submit_panel(state, *, decision_id, choice, output, panel, queue_review=False):
    """All registered alternatives, on one frozen sample. One choice, one settlement."""
    from .autonomous_learning import _bound, _writable

    book = _writable(state)
    pairs, refs = [], []
    with book.transaction(write=True) as db:
        _, spec = _bound(book, db)
        if len(choice) != 1 or choice.keys() != spec["choices"].keys():
            raise ValueError("one categorical parameter required")
        name, selected = next(iter(choice.items()))
        alternatives = set(spec["choices"][name])
        if (
            not isinstance(panel.losses, dict)
            or selected not in alternatives
            or set(panel.losses) != alternatives
            or len(alternatives) < 2
        ):
            raise ValueError("complete registered loss panel required")
        for baseline in sorted(alternatives - {selected}):
            result, ref = _append_pair(
                book,
                db,
                decision_id,
                choice,
                output,
                panel.metric,
                panel.unit,
                panel.losses[selected],
                baseline,
                panel.losses[baseline],
                panel.uncertainty,
                None,
                None,
            )
            pairs.append(dict(result, baseline=baseline))
            refs.append(ref)
        from .scientific_judgment import settle

        settle(book, db, decision_id, panel, choice, output, [p["receipt"] for p in pairs])
    result = dict(receipt=digest([p["receipt"] for p in pairs]), pairs=pairs)
    if queue_review:
        from .learning_review import queue

        # Keep at most one paid review per decision. The deterministic view
        # retains all comparisons even for larger menus.
        result["review"] = queue(book, refs[:3])
    return result


def _append_pair(
    book,
    db,
    decision_id,
    choice,
    output,
    metric,
    unit,
    loss,
    baseline,
    baseline_loss,
    uncertainty,
    supersedes,
    reason,
):
    from .autonomous_learning import _bound, _label, _validate_choice

    _label(metric)
    _label(baseline)
    if not isinstance(unit, str) or not re.fullmatch(r"[\w .%°/+^-]{0,32}", unit):
        raise ValueError("invalid comparison units")
    for value in (loss, baseline_loss, uncertainty):
        if value is not None and (
            type(value) not in (int, float) or abs(value) > 1e100 or not math.isfinite(value)
        ):
            raise ValueError("expected finite measurements")
    if uncertainty is None or uncertainty < 0:
        raise ValueError("uncertainty must be nonnegative")
    binding, spec = _bound(book, db)
    _validate_choice(book, db, spec, decision_id, choice, output)
    body = dict(
        actor=binding["actor"],
        protocol=binding["protocol"],
        topic=spec["topic"],
        conditions=spec["conditions"],
        decision=decision_id,
        choice=choice,
        output=output,
        metric=metric,
        unit=unit,
        baseline=baseline,
        loss=loss,
        baseline_loss=baseline_loss,
        uncertainty=uncertainty,
    )
    if supersedes is not None:
        body.update(supersedes=required(supersedes), reason=required(reason, 1000))
    key = digest(body)
    identity = (book.scope, binding["actor"], decision_id, metric, unit, baseline)
    db.execute(_SCHEMA)
    current = db.execute(
        """SELECT id, retired FROM method_comparisons WHERE scope=? AND actor=?
           AND decision=? AND metric=? AND unit=? AND baseline=?""",
        identity,
    ).fetchone()
    if current and (current["retired"] or current["id"] not in (key, supersedes)):
        raise ValueError("stale comparison")
    if not current and supersedes is not None:
        raise ValueError("unknown comparison")
    changed = book._append(db, "method_comparison", key, body)
    if changed:
        db.execute(
            """INSERT OR REPLACE INTO method_comparisons
                (scope,actor,decision,metric,unit,baseline,id) VALUES (?,?,?,?,?,?,?)""",
            (*identity, key),
        )
        if current:
            db.execute(
                """UPDATE jobs SET status='archived' WHERE scope=?
                   AND status IN ('ready','deferred','proposed') AND mode='review'
                   AND json_extract(payload,'$[0].kind')='comparison'
                   AND json_extract(payload,'$[0].ref')=?""",
                (book.scope, supersedes),
            )
    result = dict(receipt=key, status="recorded", changed=changed, direction=_performance(body)[0])
    ref = dict(kind="comparison", ref=key, hash=digest(_summary(body)), actor=binding["actor"])
    return result, ref


def review_input(book, ref):
    from .autonomous_learning import _bound

    with book.transaction() as db:
        binding, _ = _bound(book, db)
        row = db.execute(
            """SELECT c.*, e.body, ? AS protocol FROM method_comparisons c
               JOIN events e ON e.scope=c.scope AND e.id=c.id AND e.kind='method_comparison'
               WHERE c.scope=? AND c.actor=? AND c.id=? AND c.retired=0""",
            (binding["protocol"], book.scope, binding["actor"], ref["ref"]),
        ).fetchone()
        if not row:
            raise ValueError("stale comparison")
        summary = _summary(_check(row))
        if digest(summary) != ref["hash"]:
            raise ValueError("changed comparison")
        return summary


def aggregate(db, binding, node):
    from .autonomous_learning import _independent, _project_witness, _validated_binding

    if not exists(db):
        return []
    rows = db.execute(
        """SELECT c.*, b.spec, b.cohort, b.protocol, grant.body AS grant_body, e.body
           FROM method_bindings b JOIN method_comparisons c USING(scope,actor)
           LEFT JOIN events grant ON grant.scope=b.scope AND grant.id=b.actor
             AND grant.kind='method_binding'
           LEFT JOIN events e ON e.scope=c.scope AND e.id=c.id AND e.kind='method_comparison'
           WHERE b.actor=? AND b.cohort=? AND b.protocol=? AND b.enabled=1 AND c.retired=0
           AND NOT EXISTS (SELECT 1 FROM events p WHERE p.scope=c.scope
                AND p.kind='judgment_plan' AND p.id=c.decision)""",
        (binding["actor"], binding["cohort"], binding["protocol"]),
    )
    groups = defaultdict(list)
    for row in rows:
        source = _validated_binding(row, row["grant_body"])
        if node not in source["nodes"]:
            continue
        body = _check(row)
        if (
            len(body["choice"]) == 1
            and next(iter(body["choice"].values())) == body["baseline"]
            and body["loss"] == body["baseline_loss"]
        ):
            # A baseline evaluated against itself closes the decision, but
            # contributes no comparative evidence, including in older ledgers.
            continue
        key = (encode(body["choice"]), body["metric"], body["unit"], body["baseline"])
        witness = (_project_witness(db, row, source), source["lineage"], body["output"])
        groups[key].append((witness, _performance(body)))
    result = []
    for (choice, metric, unit, baseline), entries in sorted(groups.items()):
        # Repeated project runs may cover different windows. Count distinct
        # observations separately from the stricter replication count. Withhold
        # incompatible reports about the same output rather than picking a side.
        reports = defaultdict(set)
        for (_, _, output), datum in entries:
            reports[output].add(datum)
        clean = {out: next(iter(vals)) for out, vals in reports.items() if len(vals) == 1}
        observed = [x for x in clean.values() if x[1] is not None]
        witnesses = [w for w, (_, delta) in entries if delta is not None and w[2] in clean]
        result.append(
            dict(
                choice=json.loads(choice),
                metric=metric,
                unit=unit,
                baseline=baseline,
                n=len(entries),
                observed=len(observed),
                independent=_independent(witnesses),
                unknown=len(clean) - len(observed),
                disputed=len(reports) - len(clean),
                mean_delta=(math.fsum(x[1] for x in observed) / len(observed))
                if observed
                else None,
                **{
                    name: sum(tag == name for tag, _ in observed)
                    for name in ("better", "worse", "indeterminate")
                },
            )
        )
    return result
