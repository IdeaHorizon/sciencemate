"""Automatic read-through from current project claims, with live provenance checks."""

from __future__ import annotations

import json

from . import scientific_verification
from .research_learning import digest, encode
from .science_graph import Graph, norm, words

_PAIRED_VERIFIER = "csv-contrast-v1"
_METHOD_TITLE = "Paired mean difference"
_METHOD_ALIASES = ["paired_mean_difference", "配对均值差", "配对差值均值", "配对比较"]


def method_weight(query):
    """Only index the public calculation vocabulary, never source headers or values."""
    if not query.strip():
        return 0
    names = [_METHOD_TITLE, *_METHOD_ALIASES]
    if norm(query) in {norm(name) for name in names}:
        return 100
    return len(words(query) & words(" ".join(names))) or None


def calculation(source):
    """A local view of a live observation. Only the arithmetic was checked."""
    if not source or not source["local"] or source["origin"] != "observation":
        return None
    # This verifier recomputes exactly one statistic, even for legacy single
    # pairs. New verifiers must explicitly define what they certify.
    if scientific_verification.VERSION != _PAIRED_VERIFIER:
        return None
    direction = source["direction"]
    method = _doc(
        "method",
        _METHOD_TITLE,
        f"Recomputed arithmetic {direction} the original inequality on those data. "
        "Study design, independence and uncertainty still need review.",
        source["conditions"],
        origin="calculation",
        local=True,
        status="recomputed_arithmetic",
        id=source["digest"],
        revision=source["revision"],
        observation=source["id"],
        claim_direction=direction,
        recipe=dict(
            verifier=_PAIRED_VERIFIER,
            operation="paired_mean_difference",
            input="whole UTF-8 CSV",
            roles=["pair identifier", "arm", "numeric outcome"],
            pairing="One left and one right row per pair. Reject missing or duplicate arms.",
            within_pair="left - right",
            aggregate="arithmetic_mean",
            test="Define arm order, strict inequality and threshold before recomputing.",
        ),
    )
    method["aliases"] = _METHOD_ALIASES.copy()
    return dict(method, digest=digest(method))


def _claim(state, claim_id, context):
    from .scientific_questions import claim_use

    return claim_use(state, claim_id, conditions=context)


def _doc(kind, title, statement, context, **extra):
    return dict(
        kind=kind,
        title=title[:160],
        statement=statement[:1200],
        conditions=context,
        aliases=[],
        assumptions=[],
        links=[],
        **extra,
    )


def project(state, claim, receipt=None):
    """Pin the source and next test even when the putative result is unverified."""
    g = Graph(state)
    j = claim.get("research_judgment") or {}
    statement = (j.get("proposition") or claim.get("claim_text") or "").strip()
    if not statement or not j:
        return
    key = claim["id"]
    scope = j.get("scope_dimensions") or {}
    check = _claim(state, claim, scope)
    if {"not_current", "revision_changed"} & set(check["blockers"]) or j.get(
        "status"
    ) == "withdrawn":
        return
    proof = dict(claim=key, fingerprint=check["fingerprint"])
    follow = j.get("next_test")
    if not isinstance(follow, str):
        follow = encode(follow) if follow else ""
    model = _doc(
        "claim",
        statement,
        statement,
        scope,
        source_status=j.get("status"),
        use=check["use"],
        test=follow[:500],
        limitations=encode(j.get("limitations", []))[:500],
    )
    with g._db(True) as db:
        if _claim(state, key, scope)["fingerprint"] != proof["fingerprint"]:
            return
        parent, changed = g._save(db, "projection", key, model, private=proof)
        pin = db.execute("SELECT hash FROM science_heads WHERE id=?", (parent,)).fetchone()[0]
        if follow and j.get("status") != "withdrawn":
            problem = _doc("problem", follow, statement, scope, test=follow[:500])
            problem["links"] = [dict(relation="requires", target=parent, pinned=pin)]
            g._save(db, "projection", "next:" + key, problem, private=proof)
        if receipt:
            head = g.book._head(db, receipt["topic"], receipt["lineage"])
            if head and head["digest"] == receipt["digest"]:
                item = json.loads(head["body"])
                if item.get("proof", {}).get("claim") == key:
                    doc = _from_note(item, receipt["topic"])
                    doc["links"] = [dict(relation="tests", target=parent, pinned=pin)]
                    g._save(
                        db,
                        "observation",
                        key,
                        doc,
                        private={
                            **proof,
                            **{k: receipt[k] for k in ("topic", "lineage", "digest", "revision")},
                        },
                    )
    if changed:
        state.append_transcript("science_projected", science_id=parent, claim=key)
    return parent


def _from_note(item, topic):
    data = json.loads(item["finding"])
    doc = _doc(
        "evidence",
        data["proposition"],
        data["proposition"],
        item["conditions"],
        topic=topic,
        direction=item["direction"],
        checks=data["checks"],
        limitations=data["limitations"],
    )
    if data.get("next_test"):
        doc["test"] = str(data["next_test"])[:500]
    return doc


def current(graph, db, node, proof):
    """Recheck even if a source file changes without a new SQLite write."""
    from .daily_learning import live

    try:
        if node["origin"] == "projection":
            check = _claim(graph.state, proof["claim"], node["conditions"])
            return (
                proof["fingerprint"] == check["fingerprint"]
                and "not_current" not in check["blockers"]
            )
        old = graph.book._head(db, proof["topic"], proof["lineage"])
        if not old or (old["digest"], old["rev"]) != (proof["digest"], proof["revision"]):
            return False
        item = json.loads(old["body"])
        return digest(item) == old["digest"] and live(graph.book, db, graph.book.scope, item, {})
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        return False


def imports(graph, db, *, key=None, query=""):
    """Expose only recomputed observations with a live, direct grant."""
    if not db.execute(
        "SELECT 1 FROM shares WHERE target=? LIMIT 1", (graph.book.scope,)
    ).fetchone():
        return
    for row, item in graph.book._visible(db):
        if not row["grant_id"] or "proof" not in item:
            continue
        identity = digest(["external_observation", graph.owner, row["grant_id"], row["digest"]])
        if key is not None and identity != key:
            continue
        node = _from_note(item, row["topic"])
        if query and not (
            norm(query) in norm(node["statement"]) or words(query) & words(node["statement"])
        ):
            continue
        yield dict(
            node,
            origin="observation",
            local=False,
            id=identity,
            revision=row["rev"],
            grant=row["grant_id"],
            digest=row["digest"],
            status="measured",
        )
