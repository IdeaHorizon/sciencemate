"""One host-bound study per active run. No code, file names, keys or grades from prompts."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field

from . import autonomous_learning as learn
from . import scientific_judgment as science
from .checked_experiment import Study
from .research_learning import Notebook, digest, required
from .side_effect_contract import promised_read_only


@dataclass
class _Run:
    study: Study
    scope: str
    identity: str
    protocol: str
    key: str
    measure: Callable
    reference: Callable
    compare: Callable
    attempts: int
    comparative: bool
    queue_review: bool
    judgment: science.Judgment | None = None
    show_contrasts: bool = False
    sources: frozenset = frozenset()
    view_digest: str | None = None
    results: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def bind(
    state,
    study: Study,
    *,
    key: str,
    measure,
    reference,
    compare,
    attempts=1,
    comparative=False,
    queue_review=False,
    judgment: science.Judgment | None = None,
    show_contrasts: bool = False,
):
    """Host-only. Bind after authenticating cohort/data access, before building context.

    Adapters return bounded JSON data. Grade functions are server code and
    must use the independent reference. A relative loss gets a single attempt.
    """
    if (
        type(show_contrasts) is not bool
        or (show_contrasts and judgment is None)
        or type(attempts) is not int
        or not 1 <= attempts <= 8
        or (comparative and attempts != 1)
        or state.node_type not in study.nodes
        or measure is reference
        or not all(callable(fn) for fn in (measure, reference, compare))
    ):
        raise ValueError("invalid study adapter")
    if getattr(state, "_checked_run", None) is not None or getattr(state, "_inquiry_run", None):
        raise ValueError("study already bound for this run")
    required(key, 128)
    study = deepcopy(study)
    if judgment is not None:
        if not comparative or not isinstance(judgment, science.Judgment):
            raise ValueError("judgment requires a comparative study")
        judgment = deepcopy(judgment)
        judgment.validate(study.choices)
    protocol = study.enroll(state)
    book = Notebook(state)
    run = _Run(
        study,
        book.scope,
        learn._actor(book),
        protocol,
        key,
        measure,
        reference,
        compare,
        attempts,
        comparative,
        queue_review,
        judgment,
        show_contrasts,
    )
    with book.transaction() as db:
        db.execute("BEGIN")
        if judgment:
            view, run.sources = science.snapshot(book, db, judgment, show_contrasts=show_contrasts)
            run.view_digest = digest(view)
        for i in range(1, attempts + 1):
            row = db.execute(
                "SELECT body FROM events WHERE scope=? AND kind='study_attempt' AND id=?",
                (book.scope, f"{key}.{i}"),
            ).fetchone()
            if not row:
                break
            event = json.loads(row["body"])
            if (
                event["actor"] != run.identity
                or event["protocol"] != protocol
                or event["run"] != book.run
                or event["mode"] != run.comparative
                or event.get("judgment") != run.view_digest
            ):
                # Do not publish a partially bound run.
                raise ValueError("attempt key belongs to a different run")
            run.results[event["choice"]] = event["answer"]
    state._checked_run = run
    state.append_transcript("study_bound", protocol=protocol, key=key, judgment=run.view_digest)
    return protocol


def _binding(state):
    run = getattr(state, "_checked_run", None)
    if not run or promised_read_only(state) is not None:
        raise PermissionError("no writable host study")
    book = Notebook(state, read_only=True)
    if (
        book.scope != run.scope
        or run.identity != learn._actor(book)
        or state.node_type not in run.study.nodes
    ):
        raise PermissionError("study scope changed")
    with book.transaction() as db:
        binding, _ = learn._bound(book, db)
        if binding["protocol"] != run.protocol:
            raise PermissionError("study protocol changed")
    return run


def describe(state):
    run = _binding(state)
    extra = {}
    if run.judgment:
        book = Notebook(state, read_only=True)
        with book.transaction() as db:
            extra["judgment"] = deepcopy(science.verify(book, db, run))
    return dict(
        **extra,
        topic=run.study.topic,
        conditions=deepcopy(run.study.conditions),
        choices=deepcopy(run.study.choices),
        mode="comparison" if run.comparative else "procedure",
        remaining=0
        if any(r["passed"] for r in run.results.values())
        else run.attempts - len(run.results),
    )


async def execute(state, choice, *, evidence=None, probability=None):
    """Freeze one choice, check, enqueue. Never run an unbound or user-supplied adapter."""
    run = _binding(state)
    async with run.lock:
        _binding(state)
        if not isinstance(choice, dict):
            raise ValueError("choice object required")
        choice, evidence = deepcopy(choice), deepcopy(evidence)
        book = Notebook(state)

        def verify_evidence():
            if not evidence:
                return
            current = book.require_current(
                evidence["topic"],
                evidence["conditions"],
                evidence["digest"],
                grant=evidence.get("grant"),
            )
            if current.get("grant") != evidence.get("grant"):
                raise PermissionError("current grant receipt required")

        verify_evidence()
        plan = science.plan(book, run, probability) if run.judgment else None
        key = digest([choice, evidence, plan]) if plan else digest([choice, evidence])
        if key in run.results:
            return dict(run.results[key], repeated=True)
        if len(run.results) >= run.attempts or any(x["passed"] for x in run.results.values()):
            raise ValueError("study closed")
        before = learn.current(state)
        loaded = state.hook_state.get("_loaded_method_revisions", {})
        method = next(
            (
                r
                for r in before["records"]
                if r.get("eligible")
                and r.get("choice") == choice
                and before["active"] == choice
                and loaded.get(before["family"]) == r.get("revision")
            ),
            None,
        )
        attempt = f"{run.key}.{len(run.results) + 1}"
        # A replay after a crash may repeat the same deterministic calculation.
        # An alternative cannot take over an already frozen decision ID.
        from .checked_experiment import Comparison, LossPanel

        if plan:
            if choice.keys() != run.study.choices.keys() or any(
                v not in run.study.choices[k] for k, v in choice.items()
            ):
                raise ValueError("choice outside judgment menu")
            if next(iter(choice.values())) in plan["view"].get("procedure_recheck_required", []):
                raise ValueError("procedure recheck required before judgment")
            book.event("judgment_plan", attempt, plan)

        def grade(selected, observed, expected):
            _binding(state)
            verify_evidence()
            result = run.compare(selected, observed, expected)
            if plan and not isinstance(result, LossPanel):
                raise ValueError("judgment requires a complete held-out panel")
            if run.comparative != isinstance(result, (Comparison, LossPanel)):
                raise ValueError("checker type changed")
            return result

        async def measure(selected):
            if method:
                book.use(
                    attempt, family=before["family"], revision=method["revision"], stage="loaded"
                )
            if plan:
                with book.transaction() as db:
                    science.verify(book, db, run)
            value = await run.measure(selected)
            _binding(state)
            verify_evidence()
            if method:
                book.use(
                    attempt,
                    family=before["family"],
                    revision=method["revision"],
                    stage="applied",
                    action="checked_parameters",
                    output=digest(value),
                )
            return value

        result = await run.study.measure(
            state,
            decision_id=attempt,
            choice=choice,
            measure=measure,
            reference=run.reference,
            compare=grade,
            queue_comparison=run.queue_review,
            refs=[
                *([digest(plan)] if plan else []),
                digest(
                    [
                        run.identity,
                        run.protocol,
                        run.comparative,
                        run.study.lineage,
                        run.attempts,
                        evidence,
                        method["revision"] if method else None,
                    ]
                ),
            ],
        )
        answer = dict(
            decision_id=attempt,
            digest=result["decision"],
            measurement=result["measurement"],
            passed=result["passed"],
            mode="comparison" if run.comparative else "procedure",
        )
        from .continuity_memory import measurement_origin

        book.event(
            "study_attempt",
            attempt,
            dict(
                run=book.run,
                actor=run.identity,
                protocol=run.protocol,
                mode=run.comparative,
                choice=key,
                judgment=run.view_digest,
                **measurement_origin(state),
                answer=answer,
                cited=evidence["digest"] if evidence else None,
            ),
        )
        run.results[key] = answer
        state.append_transcript(
            "study_measured",
            decision_id=attempt,
            choice=choice,
            protocol=run.protocol,
            passed=result["passed"],
            cited=evidence["digest"] if evidence else None,
            loaded=method["revision"] if method else None,
            receipt=(result.get("review") or result.get("comparison") or {}).get("receipt"),
        )
        return answer
