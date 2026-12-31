"""Project ledger -> private index of recheckable observations.

Only host-derived observations get a live reference. The private locator is
never part of a model response or a recipient's share payload. It is used to
read the donor's current verdict, including changes made outside the agent.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .research_learning import Notebook, digest, encode
from .review_receipts import scope_key

log = logging.getLogger(__name__)


def _locator(state):
    from .paths import project_dir

    project = project_dir(state.project_id)
    workspace = Path(state.project_worktree or project).absolute()
    records = Path(state.workspace_records_dir or workspace).absolute()
    if project != state.project_root or not workspace.is_dir() or workspace.resolve() != workspace:
        raise PermissionError("unresolved workspace")
    return dict(
        project=state.project_id,
        session=state.session_id,
        workspace=str(workspace) if state.project_worktree else None,
        records=str(records.relative_to(workspace)),
        root=str(project),
    )


def _resolve(book, db, scope):
    from .paths import project_dir
    from .state import State

    # No model-controlled path or grant chain. Re-evaluate under the original
    # workspace identity even when the recipient has another session open.
    row = db.execute("SELECT locator FROM observation_origins WHERE scope=?", (scope,)).fetchone()
    info = json.loads(row[0])
    project = project_dir(info["project"])
    if not project or str(project) != info["root"] or project.resolve() != project.absolute():
        raise PermissionError("moved origin")
    work = Path(info["workspace"]) if info["workspace"] else None
    root = work or project
    records = root / info["records"]
    if (
        not root.is_dir()
        or root.resolve() != root
        or records.resolve() != records
        or not records.is_relative_to(root)
        or (root / ".research/knowledge").is_symlink()
    ):
        raise PermissionError("redirected origin")
    state = State(
        run_id="qualify",
        node_type="analysis",
        root=project,
        tenant_id=book.tenant,
        project_id=info["project"],
        session_id=info["session"],
        project_root=project,
        project_worktree=work,
        workspace_records_dir=records,
    )
    if scope_key(state) != scope:
        raise PermissionError("origin identity changed")
    return state


def _verified(verdict):
    return (verdict.get("allowed") or verdict.get("use") == "counterevidence") and (
        verdict.get("verification", {}).get("status") == "recomputed"
    )


def live(book, db, scope, item, origins):
    """Fail closed even if the donor worker is down, unavailable or has stale indexes."""
    from .scientific_questions import claim_use

    try:
        proof = item["proof"]
        if scope not in origins:
            origins[scope] = _resolve(book, db, scope)
        donor = origins[scope]
        verdict = claim_use(donor, proof["claim"], conditions=item["conditions"])
        return (
            scope_key(donor) == scope
            and _verified(verdict)
            and proof["receipt"] == _receipt(verdict)
            and item["direction"] == ("supports" if verdict["allowed"] else "refutes")
        )
    except Exception:
        log.debug("Unavailable observation", exc_info=True)
        return False


def _receipt(verdict):
    return digest([verdict["fingerprint"], verdict["verification"], verdict["use"]])


def proposition_key(statement, observations):
    return digest(
        [statement, sorted({(o["metric"], o["unit"], o["contrast"]) for o in observations})]
    )


def _capture(state, book, claim):
    from .scientific_questions import claim_use

    j = claim["research_judgment"]
    conditions = j["scope_dimensions"]
    verdict = claim_use(state, claim, conditions=conditions)
    if not _verified(verdict):
        return None
    verification = verdict["verification"]
    checks = verification["checks"]
    if not checks or not all(c.get("source_hash") for c in checks):
        return None
    # A study can report multiple slices. Such slices and byte-identical
    # exports cannot multiply the number of independent sources.
    inputs = sorted({c["source_hash"] for c in checks})
    statement = j["proposition"].strip()
    # Identity follows the verified formula and physical units. The checker
    # accepts two spellings for the same count and permits repeated observations.
    target = proposition_key(statement, j["observations"])
    topic = statement if len(statement) <= 240 else statement[:220] + "…" + target[:12]
    lane = "observation:" + digest([verdict["question_id"], conditions, target])
    proof = dict(
        claim=claim["id"],
        receipt=_receipt(verdict),
        inputs=inputs,
        target=target,
        verifier=verification["verifier"],
    )
    finding = encode(
        dict(
            proposition=statement,
            checks=[
                dict(
                    metric=obs["metric"],
                    unit=obs["unit"],
                    contrast=obs["contrast"],
                    estimate=obs["estimate"],
                    n_used=obs["n_used"],
                    uncertainty=obs["uncertainty"],
                )
                for obs in j["observations"]
            ],
            limitations=j["limitations"],
            next_test=j.get("next_test"),
        )
    )
    with book.transaction(write=True) as db:
        db.execute(
            "INSERT OR REPLACE INTO observation_origins VALUES (?,?)",
            (book.scope, encode(_locator(state))),
        )
        # Read back the head within the write lock. A delayed projection cannot
        # resurrect an old revision after another writer publishes a correction.
        body = dict(
            finding=finding,
            conditions=conditions,
            direction=("supports" if verdict["allowed"] else "refutes"),
            kind="finding",
            source="measurement:" + digest(inputs),
            proof=proof,
        )
        if not live(book, db, book.scope, body, {}):
            return None
        saved = book._store(db, topic, lane, body, expected=None)
    return dict(saved, topic=topic, lineage=lane)


def capture_projection(state, outcomes):
    """Mark incomplete stages on each outcome. An existing claim can safely retry them."""
    from .knowledge_retrieval import read_scope
    from .side_effect_contract import promised_read_only

    refs = {
        c["claim_id"]: c
        for c in outcomes
        if c.get("claim_id") and c.get("action") not in ("skipped", "failed", "flip_failed")
    }
    if not refs or not state.project_id or promised_read_only(state) is not None:
        return []
    saved = []
    pending = set(refs)
    try:
        for claim in read_scope(state).views("claims", "project"):
            judgment = claim.get("research_judgment") or {}
            if claim.get("id") not in refs or not judgment:
                continue
            outcome = refs[claim["id"]]
            outcome.pop("projection_deferred", None)
            result = None
            try:
                if judgment.get("observations"):
                    result = _capture(state, Notebook(state), claim)
                if result:
                    saved.append(result)
                state.append_transcript(
                    "observation_projection",
                    claim=claim["id"],
                    result=result or {"status": "review_only"},
                )
            except Exception as exc:
                outcome.setdefault("projection_deferred", []).append("observation")
                state.append_transcript(
                    "observation_deferred", claim=claim["id"], reason=type(exc).__name__
                )
                log.debug("Observation projection deferred", exc_info=True)
            try:
                from .science_projection import project

                project(state, claim, result)
            except Exception as exc:
                outcome.setdefault("projection_deferred", []).append("science")
                state.append_transcript(
                    "science_projection_deferred", claim=claim["id"], reason=type(exc).__name__
                )
                log.debug("Science projection deferred", exc_info=True)
            pending.discard(claim["id"])
    except Exception:
        log.warning("Observation index unavailable", exc_info=True)
    for key in pending:
        refs[key].setdefault("projection_deferred", []).append("source")
    return saved


def orientation(state):
    """Navigation only. No sampled values or automatically trusted project prose."""
    if getattr(state, "node_type", None) not in ("analysis", "experiment", "_orchestrator"):
        return ""
    try:
        if getattr(state, "_inquiry_run", None):
            return (
                "Use research_learning instrument for your host-bound open project, design, "
                "remaining tests and permitted actions. For methods in any field, use lessons "
                "without domain before discovery. Supplying domain excludes all other fields. "
                "For discover, science.spec contains only the test fields in design.schema when "
                "provided. Confirm one blind check with science.plan. Probability refers to the "
                "specified test receiving support, even when you expect a refutation. "
                "After confirmation use pending for any reassessment. Leave time for a report."
            )
        if getattr(state, "_checked_run", None):
            from .study_runtime import describe

            protocol = describe(state)
            return (
                "Host-bound study. Use research_learning protocol for choices and measure "
                "to freeze and check a choice. "
                + encode({k: protocol[k] for k in ("topic", "conditions", "mode", "remaining")})
            )
        book = Notebook(state, read_only=True)
        if not book.path.exists():
            return ""
        from .science_graph import Graph

        graph = Graph(state, read_only=True)
        recent = graph.search(kind="evidence", limit=1)
        if recent and recent[0]["origin"] == "finding":
            return (
                "Form a local baseline before a direction choice. Use research_learning landscape "
                "for checked comparisons and contrary findings. Use lessons to discover prior "
                "tests and unverified critiques. Use pending to check beliefs against new "
                "evidence and reflect to revise their scope. Re-test analogies locally."
            )
        if recent and recent[0]["origin"] == "host":
            contract = recent[0]["measurement"]
            hint = encode({k: contract[k] for k in ("protocol", "metric", "unit")})
            if len(hint.encode()) > 320:
                hint = "see explore"
            return (
                "No bound study. Host measurements are in research_learning, kind=evidence. "
                "Verify whether this recent measurement contract applies. "
                + hint
                + ". For a numerical comparison use check with exact conditions and predicate. "
                "It returns estimates, sign, scope and counterexamples together. "
                "An empty claim search does not mean no measurements. "
                "Once the question is answered, stop searching."
                + (
                    " For a handoff, synthesize can pin the comparison as one science_id. "
                    "Save decision, reason and next test with memory_write section project."
                    if state.node_type == "_orchestrator"
                    else ""
                )
            )
        with book.transaction() as db:
            if not db.execute(
                """SELECT 1 FROM heads WHERE scope=?
                                  UNION ALL SELECT 1 FROM shares WHERE target=? LIMIT 1""",
                (book.scope, book.scope),
            ).fetchone():
                if not graph.search(limit=1):
                    return ""
        method_hint = ""
        if recent and recent[0]["origin"] == "observation" and recent[0]["local"]:
            method_hint = (
                "Explore kind=method for locally recomputed arithmetic. Inspect the scope and "
                "original claim direction. Recheck the design before reuse. "
            )
        return (
            "For direction changes, form a local baseline, then use research_learning landscape "
            "to challenge it with scoped evidence and competing tests. Use explore for relevant "
            "models, frontier for unresolved tests, "
            "inspect for live dependencies and counterexamples. "
            + method_hint
            + "Inspect research_learning topics and recall within the requested conditions. "
            "Check eligibility again before citing a measurement. Unverified notes are leads."
        )
    except Exception:
        log.debug("Study orientation unavailable", exc_info=True)
        return ""
