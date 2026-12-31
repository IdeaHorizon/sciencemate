"""Rebuild a recipient's research view from live sources. No transfer of private syntheses."""

import json
from collections import defaultdict

from . import inquiry
from .research_learning import digest, encode
from .science_graph import _text, words
from .science_graph import conditions as scope_fields
from .science_inference import brief

# These describe the next evidence needed, not automatic votes for a direction.
_TEST = {
    "conflict": (
        "Seek a moderator that separates the opposing samples. Test it on a fresh source."
    ),
    "disputed": "Resolve incompatible readings of the same source before interpreting the sign.",
    "counterexample": "Check the witness and narrow the universal claim. Do not infer prevalence.",
    "counterevidence": "Identify a scope change that could reverse the result before repeating it.",
    "bounded_support": (
        "Design a test that would distinguish the strongest rival in the target setting."
    ),
    "unresolved": "Check the intervention, precision and support before expanding the experiment.",
}
_USE = (
    "Compare only identical contracts. Counts describe authorized history, "
    "not target probabilities. Use counterexamples to design a local check. "
    "Do not import thresholds or assume causal transport."
)


def _cases(graph, domain, query, conditions):
    """Filter whole questions, never individual counterexamples within a question."""
    matches = defaultdict(list)
    terms = words(query)
    with graph._db() as db:
        for row in inquiry._rows(graph, db, domain=domain):
            node = row[0]
            c = node["contract"]
            if conditions is not None and encode(c["scope"]) != encode(conditions):
                continue
            matches[node["comparison"]].append(row)
    for rows in matches.values():
        c = rows[0][0]["contract"]
        if terms and not (
            terms & words(encode(c)) or any(terms & words(n["statement"]) for n, _, _ in rows)
        ):
            continue
        view = inquiry.assess_cases(c, rows, forecast=True)
        view["contract"] = c
        view["next_test"] = _TEST[view["status"]]
        # Always include a locator for each available side, even in a long series.
        view["witnesses"] = {
            side: next(n["id"] for n, _, _ in rows if n["verdict"] == side)
            for side in ("support", "refute")
            if view[side] or any(n["verdict"] == side for n, _, _ in rows)
        }
        del view["examples"], view["omitted"]
        yield view


def _observations(graph, query, conditions):
    """Actual project claims require live, recomputed proofs. Never pool by title or estimate."""
    from .daily_learning import proposition_key

    terms = words(query)
    rows = defaultdict(list)
    with graph._db() as db:
        if db is None:
            return
        for row, item in graph.book._visible(db):
            proof = item.get("proof")
            if not proof or not proof.get("inputs"):
                continue
            scope = encode(item["conditions"])
            if conditions is not None and scope != encode(conditions):
                continue
            finding = json.loads(item["finding"])
            key = proposition_key(finding["proposition"], finding["checks"])
            if proof.get("target") != key:
                continue
            if terms and not terms & words(row["topic"] + " " + scope):
                continue
            rows[(key, scope)].append((row, item))

    for (key, scope), cohort in rows.items():
        groups = graph.book.source_groups(cohort)
        signs = [{cohort[i][1]["direction"] for i in group} for group in groups]
        support = signs.count({"supports"})
        refute = signs.count({"refutes"})
        mixed = len(groups) - support - refute
        status = (
            "conflict"
            if mixed or (support and refute)
            else ("bounded_support" if support else "counterevidence")
        )
        # Opposing witnesses always travel together. Retrieve full details by topic.
        pins = {}
        receipts = []
        for row, item in cohort:
            receipts.append([row["digest"], row["rev"], row["grant_id"]])
            pins.setdefault(item["direction"], row["digest"])
        yield dict(
            topic=cohort[0][0]["topic"],
            conditions=json.loads(scope),
            status=status,
            source_groups=len(groups),
            support=support,
            refute=refute,
            mixed=mixed,
            witnesses=pins,
            next_test=_TEST[status],
            digest=digest([key, scope, sorted(receipts, key=encode)]),
        )


def _rivals(graph, query, conditions, budget, limit):
    """Only explicit competing links warrant a head-to-head test. A title match cannot."""
    from .science_inference import distinguish

    if budget is not None and (type(budget) not in (float, int) or not 0 < budget < 1e100):
        raise ValueError("positive finite budget required")
    seen = set()
    for node in graph.search(query, kind="model", limit=min(limit * 3, 30)):
        if conditions is not None and encode(node["conditions"]) != encode(conditions):
            continue
        for link in node["links"]:
            if link["relation"] != "competes":
                continue
            peer = graph.get(link["target"])
            if not peer or peer["kind"] != "model" or peer["digest"] != link["pinned"]:
                continue
            ids = [node["id"], peer["id"]]
            key = tuple(sorted(ids))
            if key in seen:
                continue
            seen.add(key)
            pair = dict(
                models=[
                    dict(
                        brief(m),
                        prediction=m.get("prediction"),
                        falsifier=m.get("falsifier"),
                        test=m.get("test"),
                    )
                    for m in (node, peer)
                ]
            )
            if encode(node["conditions"]) != encode(peer["conditions"]):
                pair["action"] = "reconcile_scope"
            elif budget is None or not node.get("probes") or not peer.get("probes"):
                pair["action"] = "specify_common_event_and_cost"
            else:
                try:
                    check = distinguish(graph, ids, budget)
                except ValueError:
                    pair["action"] = "recheck_inputs_and_costs"
                else:
                    if [m["digest"] for m in check["models"]] != [node["digest"], peer["digest"]]:
                        continue
                    pair.update(
                        action=check["action"],
                        tests=check["options"][:2],
                        assumptions=check["assumptions"],
                        event_identity_verified=False,
                    )
            yield pair
            if len(seen) >= limit:
                return


def landscape(graph, *, domain=None, query="", conditions=None, limit=5, budget=None):
    """Only called at a research decision. The returned view never grants access."""
    if domain is not None:
        domain = _text(domain, 96)
    if conditions is not None:
        conditions = scope_fields(conditions)
    if (
        not isinstance(query, str)
        or len(query) > 512
        or type(limit) is not int
        or not 1 <= limit <= 12
    ):
        raise ValueError("invalid landscape query")
    questions = list(_cases(graph, domain, query, conditions))
    questions.sort(
        key=lambda q: (list(_TEST).index(q["status"]), -q["independent"], encode(q["contract"]))
    )
    observations = [] if domain else list(_observations(graph, query, conditions))
    observations.sort(
        key=lambda q: (list(_TEST).index(q["status"]), q["topic"], encode(q["conditions"]))
    )
    # A nonmatching lead is allowed for discovery, never added to the empirical counts.
    search = query.strip() or domain or ""
    leads = graph.frontier(search, limit=limit)
    methods = graph.search(search, kind="method", limit=limit)
    rivals = list(_rivals(graph, search, conditions, budget, limit))
    leads_by_method = [
        dict(
            brief(n),
            conditions=n["conditions"],
            boundary=n.get("limitations"),
            local_test=n.get("test"),
            same_scope=conditions is not None and encode(n["conditions"]) == encode(conditions),
        )
        for n in methods
    ]
    return dict(
        questions=questions[:limit],
        omitted_questions=max(0, len(questions) - limit),
        observations=observations[:limit],
        omitted_observations=max(0, len(observations) - limit),
        fingerprint=digest(
            [[q["digest"] for q in questions + observations], leads, leads_by_method, rivals]
        ),
        competing_models=rivals,
        opportunities=leads,
        methods=leads_by_method,
        use=_USE,
        guidance="Opportunities and methods are search leads only. Inspect before use. "
        "Use recall(topic, conditions) to check observations. Shared inputs are grouped. "
        "Independence is unproven. Forecast errors cover scoreable checked cases only. "
        "Positive bias means overprediction.",
    )
