"""Open questions and domain-specific checks. A claim, a check and a lesson
have different owners and lifetimes. Only the host calls certify()."""

from __future__ import annotations

import json
from collections import Counter, defaultdict

from .research_learning import digest, encode
from .science_graph import _id, _opened, _text, conditions
from .scientific_judgment import _clusters

MODES = ("observation", "finite", "document", "proof", "experiment")
LIMITS = {
    "finite": "Exhaustion covers only this finite set. A "
    "verified witness rules out a universal that includes it.",
    "observation": "Association on this sample only. "
    "A contrary sample limits transport, not the original observation.",
    "document": "Textual evidence establishes what the "
    "inspected passage says, not whether it is true.",
    "proof": "Only the exact proposition under the recorded axioms. "
    "Failure to prove is unresolved.",
    "experiment": "Only the tested intervention, population, controls and endpoints.",
}
_ORIGINS = {
    "inquiry": "frozen",
    "finding": "checked_case",
    "survey": "evidence_summary",
    "reflection": "interpretation",
}
_BRIDGE = {"source", "digest", "roles", "mismatch", "target_test"}
_INDEX = """CREATE INDEX IF NOT EXISTS inquiry_lookup ON science_heads(
 origin,retired,json_extract(body,'$.comparison'),stamp)"""
_ADVICE = """CREATE TABLE IF NOT EXISTS review_grants(
 id TEXT, recipient TEXT, token TEXT, parent TEXT, access TEXT, PRIMARY KEY(id,recipient))"""


def _obj(x, limit):
    if not isinstance(x, dict) or not x or not all(isinstance(k, str) for k in x):
        raise ValueError("nonempty object required")
    raw = encode(x)
    if len(raw.encode()) > limit or json.loads(raw) != x:
        raise ValueError("noncanonical or oversized descriptor")
    return json.loads(raw)


def _contract(domain, mode, protocol, scope, spec):
    from .scientific_questions import unknown

    if unknown(scope):
        raise ValueError("explicit conditions required")
    if mode not in MODES:
        raise ValueError("unsupported evidence class")
    return dict(
        domain=_text(domain, 96),
        mode=mode,
        protocol=_text(protocol, 160),
        scope=conditions(scope),
        spec=_obj(spec, 1800),
    )


def _node(kind, title, statement, c, **fields):
    return dict(
        kind=kind,
        title=title,
        statement=statement,
        conditions=c["scope"],
        contract=c,
        comparison=digest(c),
        aliases=[c["domain"], c["protocol"]],
        assumptions=[],
        links=[],
        **fields,
    )


def _own(g, db, ident, origin, pin):
    node = g._read(db, _id(ident))
    if not node or not node["local"] or node["origin"] != origin or node["digest"] != _id(pin):
        raise ValueError("stale or foreign research object")
    return node


def register(g, *, key, domain, mode, protocol, scope, plan, bridge=None):
    """Freeze the pre-outcome belief. Subsequent reinterpretation has its own head."""
    key = _text(key, 128)
    if not isinstance(plan, dict) or set(plan) != {
        "question",
        "claim",
        "rival",
        "falsifier",
        "spec",
        "probability",
    }:
        raise ValueError("incomplete research plan")
    c = _contract(domain, mode, protocol, scope, plan["spec"])
    p = plan["probability"]
    if p is not None and (type(p) not in (float, int) or not 0 <= p <= 1):
        raise ValueError("invalid probability")
    doc = _node(
        "model",
        _text(plan["question"], 240),
        _text(plan["claim"], 600),
        c,
        rival=_text(plan["rival"], 500),
        falsifier=_text(plan["falsifier"], 500),
        probability=p,
    )
    if doc["statement"].casefold() == doc["rival"].casefold():
        raise ValueError("a distinct rival is required")
    with g._db(True) as db:
        if bridge is not None:
            if not isinstance(bridge, dict) or set(bridge) != _BRIDGE:
                raise ValueError("source, digest, roles, mismatch and target_test required")
            node = g._read(db, _id(bridge["source"]))
            if not node or node["origin"] != "finding" or node["digest"] != _id(bridge["digest"]):
                raise ValueError("missing or changed analogy source")
            doc["bridge"] = {k: _text(bridge[k], 420) for k in ("roles", "mismatch", "target_test")}
            doc["bridge"]["from_domain"] = node["contract"]["domain"]
            doc["links"].append(dict(relation="uses", target=node["id"]))
            g._pin(db, doc)
        anchor = digest(["inquiry-v1", key])
        ident = g._identity("inquiry", anchor)
        if db.execute("SELECT 1 FROM science_heads WHERE id=?", (ident,)).fetchone():
            old = g._read(db, ident)
            if (
                not old
                or any(encode(old[k]) != encode(v) for k, v in doc.items())
                or ("bridge" in old) != bool(bridge)
            ):
                raise ValueError("registration locked")
            return dict(old, changed=False)
        ident, _ = g._save(db, "inquiry", anchor, doc, expected=0)
        return dict(g._read(db, ident), changed=True)


def _verdict(row, mode):
    if not isinstance(row, dict) or set(row) - {"verdict", "method", "summary", "witness"}:
        raise ValueError("unexpected checker result")
    effect = row.get("verdict")
    if effect not in ("support", "refute", "unresolved"):
        raise ValueError("unexpected verdict")
    witness = row.get("witness") or {}
    if witness:
        witness = _obj(witness, 3000)
    if not witness and (
        mode == "finite"
        and effect == "refute"
        or mode in ("document", "proof")
        and effect != "unresolved"
    ):
        raise ValueError("reviewable witness required")
    return dict(
        verdict=effect,
        summary=_text(row.get("summary"), 1100),
        method=_text(row.get("method"), 500),
        witness=witness,
    )


def certify(
    g,
    *,
    registration,
    expected_digest,
    lineage,
    source,
    measure,
    reference,
    prior=None,
    notify=True,
):
    """Host trust boundary. Each checker receives its own canonical specification.
    Do not send private hypothesis text or analogies with an exported measurement.
    """
    g._writable()
    with g._db() as db:
        trial = _own(g, db, registration, "inquiry", expected_digest)
    c = trial["contract"]
    lineage = _text(lineage, 200)
    source = _id(source)
    if measure is reference:
        raise ValueError("two checker implementations required")

    def run(check):
        return _verdict(check(json.loads(encode(c["spec"]))), c["mode"])

    observed = run(measure)
    if encode(observed) != encode(run(reference)):
        raise ValueError("independent check disagreed")
    doc = _node(
        "evidence",
        f"{c['domain']} / {c['mode']}",
        observed["summary"],
        c,
        source=source,
        lineage=lineage,
        forecast=trial["probability"],
        verdict=observed["verdict"],
        method=observed["method"],
        witness=observed["witness"],
        limitations=LIMITS[c["mode"]],
    )
    with g._db(True) as db:
        _own(g, db, registration, "inquiry", expected_digest)
        db.execute(_INDEX)
        ident = g._identity("finding", registration)
        row = db.execute("SELECT hash,retired FROM science_heads WHERE id=?", (ident,)).fetchone()
        if row:
            if row["retired"] or prior is not None and prior != row["hash"]:
                raise ValueError("stale check")
            if not prior:
                previous = g._read(db, ident)
                if not previous or any(encode(previous[k]) != encode(v) for k, v in doc.items()):
                    raise ValueError("correction requires current digest")
                return dict(previous, changed=False)
        elif prior is not None:
            raise ValueError("unknown prior")
        ident, changed = g._save(
            db,
            "finding",
            registration,
            doc,
            private=dict(
                registration=registration,
                commitment=expected_digest,
                project=digest([g.book.tenant, g.book.project]),
            ),
        )
        out = g._read(db, ident)
    if changed and notify:
        g._notify(out)
    return dict(out, changed=changed)


def _rows(g, db, comparison=None, *, domain=None):
    if db is None or not _opened(db):
        return
    args = [g.owner, g.owner]
    clause = ""
    if comparison:
        args.append(comparison)
        clause = " AND json_extract(h.body,'$.comparison')=?"
    if domain:
        args.append(domain)
        clause += " AND json_extract(h.body,'$.contract.domain')=?"
    for row in db.execute(
        """SELECT h.id,json_extract(h.body,'$._private.project') AS project,h.anchor
        FROM science_heads h
        LEFT JOIN science_grants a ON h.id=a.id AND a.recipient=? AND a.hash=h.hash
        WHERE h.origin='finding' AND h.retired=0 AND (h.owner=? OR a.id IS NOT NULL)"""
        + clause
        + " ORDER BY h.stamp DESC,h.id",
        args,
    ):
        node = g._read(db, row["id"])
        if node:
            yield node, row["project"], row["anchor"]


def _survey(g, db, c):
    return assess_cases(c, _rows(g, db, digest(c)))


def assess_cases(c, rows, *, forecast=False):
    """Same evidence rules for a single comparison and the domain view."""
    grouped = {}
    predictions = defaultdict(set)
    evidence = defaultdict(set)
    refs = []
    for n, owner, _ in rows:
        if n["contract"] != c:
            raise ValueError("incompatible contract")
        source = n["source"]
        if forecast and n.get("forecast") is not None:
            predictions[source].add(n["forecast"])
        grouped[(owner, n["lineage"], source)] = source
        evidence[source].add(n["verdict"])
        refs.append([n["id"], n["digest"], n.get("grant"), n["verdict"]])
    counts = Counter()
    errors = []
    for group in _clusters(grouped):
        signs = set.union(*(evidence[s] for s in group))
        signs.discard("unresolved")
        if any({"support", "refute"} <= evidence[s] for s in group):
            status = "disputed"
        elif "support" in signs and "refute" in signs:
            status = "mixed"
        elif len(signs) == 1:
            status = signs.pop()
        else:
            status = "unresolved"
        counts[status] += 1
        if forecast and status in ("support", "refute"):
            ps = set().union(*(predictions[s] for s in group))
            if len(ps) == 1:
                # One prediction and one outcome per independent component.
                errors.append(ps.pop() - int(status == "support"))
    if counts["disputed"]:
        status = "disputed"
    elif c["mode"] == "finite" and (counts["refute"] or counts["mixed"]):
        status = "counterexample"
    elif counts["mixed"] or (counts["support"] and counts["refute"]):
        status = "conflict"
    elif counts["refute"]:
        status = "counterevidence"
    elif counts["support"]:
        status = "bounded_support"
    else:
        status = "unresolved"
    refs.sort(key=lambda v: (v[3] != "refute", v[0]))
    result = dict(
        status=status,
        independent=sum(counts.values()),
        **{k: counts[k] for k in ("support", "refute", "disputed", "mixed", "unresolved")},
        digest=digest([c, refs]),
        examples=[r[0] for r in refs[:5]],
        omitted=max(0, len(refs) - 5),
        limit=LIMITS[c["mode"]],
    )
    if forecast:
        from statistics import fmean

        result["forecast"] = dict(
            scored=len(errors),
            unscored=result["independent"] - len(errors),
            brier=fmean(e * e for e in errors) if errors else None,
            bias=fmean(errors) if errors else None,
        )
    return result


def survey(g, *, domain, mode, protocol, scope, spec, save=False):
    c = _contract(domain, mode, protocol, scope, spec)
    with g._db(save) as db:
        result = _survey(g, db, c)
        if save:
            if not result["independent"]:
                raise ValueError("no checked cases")
            doc = _node(
                "claim",
                f"{c['domain']} / {c['mode']}",
                encode(result),
                c,
                assessment=result,
                falsifier="Recheck against new admissible cases",
            )
            key, changed = g._save(db, "survey", digest(c), doc)
            result = dict(result, id=key, changed=changed)
    return result


def still_current(g, db, body):
    return _survey(g, db, body["contract"])["digest"] == body["assessment"]["digest"]


def reflect(
    g,
    *,
    registration,
    expected_digest,
    finding_digest,
    assessment_digest,
    stance,
    reason,
    boundary,
    next_test,
    revision=0,
):
    """Explicit reassessment on one live evidence set. No publication or proof authority."""
    if stance not in ("retain", "narrow", "withdraw", "defer"):
        raise ValueError("invalid stance")
    with g._db(True) as db:
        trial = _own(g, db, registration, "inquiry", expected_digest)
        finding = _own(g, db, g._identity("finding", registration), "finding", finding_digest)
        c = trial["contract"]
        aggregate = _survey(g, db, c)
        if aggregate["digest"] != _id(assessment_digest):
            raise ValueError("evidence changed since review")
        doc = _node(
            "problem",
            trial["title"],
            _text(reason, 650),
            c,
            stance=stance,
            test=_text(next_test, 480),
            limitations=_text(boundary, 480),
            assessment=aggregate,
        )
        doc["links"] = [dict(relation="requires", target=x["id"]) for x in (trial, finding)]
        g._pin(db, doc)
        key, changed = g._save(db, "reflection", registration, doc, expected=revision)
        return dict(g._read(db, key), changed=changed)


def authorize_review(g, target, db, obj, token):
    """Recipient must already have the exact measurement. Only single-source
    independent proposals are portable. Regranting a source cannot revive them.
    """
    if not obj or obj["origin"] != "curator" or len(obj["links"]) != 1:
        raise ValueError("single-source review required")
    link = obj["links"][0]
    parent = target._read(db, link["target"])
    if (
        not parent
        or parent["origin"] != "finding"
        or parent["local"]
        or parent["digest"] != link["pinned"]
        or parent["grant"] != _id(token)
    ):
        raise ValueError("grant current finding first")
    raw = db.execute(
        "SELECT body FROM science_heads WHERE id=? AND owner=?", (obj["id"], g.owner)
    ).fetchone()
    if json.loads(raw[0])["_private"].get("neighbors"):
        raise ValueError("additional private dependencies")
    return parent["id"]


def check_review(g, db, body, grant):
    row = db.execute(
        "SELECT access,parent FROM review_grants WHERE id=? AND recipient=? AND token=?",
        (body["id"], g.owner, grant),
    ).fetchone()
    if not row or len(body["links"]) != 1 or row["parent"] != body["links"][0]["target"]:
        return False
    body["links"][0]["grant"] = row["access"]
    return True


def _advice(g, db, node):
    for row in db.execute(
        """SELECT s.id FROM science_edges e JOIN science_heads s
          ON s.id=e.src WHERE e.dst=? AND s.origin='curator' AND s.retired=0
          ORDER BY CASE s.kind WHEN 'method' THEN 0 WHEN 'model' THEN 1 ELSE 2 END, s.id""",
        (node["id"],),
    ):
        idea = g._read(db, row[0])
        if idea:
            return {
                k: idea[k]
                for k in ("id", "digest", "title", "statement", "test", "falsifier")
                if k in idea
            }
    return None


def lessons(g, *, query="", domain=None, limit=5):
    """Discovery across domains. An analogy is not a vote for the target.
    At most one per data lineage in the suggested reading list.
    """
    from .science_graph import words

    if (
        not isinstance(query, str)
        or len(query) > 512
        or type(limit) is not int
        or not 1 <= limit <= 12
    ):
        raise ValueError("invalid discovery query")
    terms = words(query)
    with g._db() as db:
        picked = {}
        for node, _, _ in _rows(g, db):
            c = node["contract"]
            if domain is not None and c["domain"] != domain:
                continue
            idea = _advice(g, db, node)
            tokens = words(encode([c, node["statement"], idea]))
            overlap = len(tokens & terms)
            p = node["forecast"]
            v = node["verdict"]
            error = None if p is None or v == "unresolved" else (p - float(v == "support")) ** 2
            rank = (overlap, error is not None and error >= 0.25, v == "refute", idea is not None)
            key = (c["domain"], node["lineage"])
            if key in picked and picked[key][0] >= rank:
                continue
            card = dict(
                id=node["id"],
                digest=node["digest"],
                contract=c,
                local=node["local"],
                verdict=v,
                summary=node["statement"],
                forecast=p,
                error=error,
                limit=node["limitations"],
                proposal=idea,
            )
            picked[key] = (rank, card)
        ordered = sorted(picked.values(), key=lambda pair: pair[0], reverse=True)
        # Diversify first; a flood of similar anecdotes cannot displace every other field.
        distinct = set()
        primary, extra = [], []
        for _, card in ordered:
            field = card["contract"]["domain"]
            (extra if field in distinct else primary).append(card)
            distinct.add(field)
        return dict(
            cases=(primary + extra)[:limit],
            remaining=max(0, len(ordered) - limit),
            use="Proposals and mappings are hypotheses. "
            "Verify local fit, mismatches and a new target test. No cross-domain voting.",
        )


def pending(g, *, limit=5):
    """Reopen a belief on later contradictory receipts, not on model agreement."""
    if type(limit) is not int or not 1 <= limit <= 12:
        raise ValueError("invalid queue length")
    items = []
    with g._db() as db:
        if db is None or not _opened(db):
            return []
        for row in db.execute(
            """SELECT id FROM science_heads WHERE owner=? AND retired=0
            AND origin='inquiry' ORDER BY stamp DESC""",
            (g.owner,),
        ):
            reg = g._read(db, row["id"])
            if not reg:
                continue
            finding = g._read(db, g._identity("finding", reg["id"]))
            if not finding:
                continue
            head = g._identity("reflection", reg["id"])
            if g._read(db, head):
                continue
            prior = db.execute(
                "SELECT rev FROM science_heads WHERE id=? AND retired=0", (head,)
            ).fetchone()
            info = _survey(g, db, reg["contract"])
            urgent = info["status"] in ("disputed", "counterexample", "conflict", "counterevidence")
            items.append(
                (
                    bool(prior),
                    urgent,
                    dict(
                        registration=reg["id"],
                        expected_digest=reg["digest"],
                        question=reg["title"],
                        forecast=reg["probability"],
                        finding=finding["id"],
                        finding_digest=finding["digest"],
                        result=info,
                        assessment_digest=info["digest"],
                        revision=prior[0] if prior else 0,
                    ),
                )
            )
    return [item[2] for item in sorted(items, key=lambda t: t[:2], reverse=True)[:limit]]
