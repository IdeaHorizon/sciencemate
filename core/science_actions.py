"""Model-visible operations on the private research graph. No grants or attestations."""

from __future__ import annotations

import sqlite3

from .science_graph import Graph
from .science_inference import brief, distinguish, evaluate, synthesize
from .side_effect_contract import promised_read_only

_FIELDS = {
    "instrument": (),
    "discover": ("spec",),
    "confirm": ("plan", "bridge"),
    "landscape": ("domain", "query", "conditions", "limit", "budget"),
    "register_pilot": ("tests", "pilots", "conditions"),
    "lessons": ("query", "domain", "limit"),
    "inquire": ("key", "domain", "mode", "protocol", "scope", "plan", "bridge"),
    "survey": ("domain", "mode", "protocol", "scope", "spec"),
    "summarize_cases": ("domain", "mode", "protocol", "scope", "spec"),
    "pending": ("limit",),
    "reflect": (
        "registration",
        "expected_digest",
        "finding_digest",
        "assessment_digest",
        "stance",
        "reason",
        "boundary",
        "next_test",
        "revision_number",
    ),
    "explore": ("query", "kind", "limit"),
    "index_claim": ("id",),
    "inspect": ("id",),
    "history": ("id", "limit"),
    "record": ("item", "id", "expected"),
    "withdraw": ("id", "expected_digest"),
    "frontier": ("query", "limit"),
    "check": ("predicate", "conditions"),
    "calibrate": ("tests", "pilots", "conditions"),
    "synthesize": ("title", "tests", "conditions"),
    "distinguish": ("ids", "budget"),
    "methods_for_skill": ("family", "revision"),
    "bind_skill": ("id", "expected_digest", "family", "revision"),
    "unbind_skill": ("id", "expected_digest", "family", "revision"),
}
OPERATIONS = tuple(_FIELDS)
_WRITES = {
    "register_pilot",
    "discover",
    "confirm",
    "inquire",
    "summarize_cases",
    "reflect",
    "index_claim",
    "record",
    "withdraw",
    "synthesize",
    "bind_skill",
    "unbind_skill",
}
_STR = {"type": "string"}
_PREDICATE = {
    "type": "object",
    "properties": {
        "protocol": _STR,
        "metric": _STR,
        "unit": _STR,
        "relation": {"type": "string", "enum": ["gt", "ge", "lt", "le"]},
        "threshold": {"type": "number"},
    },
    "additionalProperties": False,
    "required": ["protocol", "metric", "unit", "relation", "threshold"],
}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **{k: _STR for k in ("query", "id", "title", "expected_digest", "family", "revision")},
        "kind": {
            "type": "string",
            "enum": ["evidence", "problem", "model", "concept", "method", "claim"],
            "description": "Use evidence for observations. Omit to search all kinds.",
        },
        "expected": {"type": "integer", "minimum": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 12},
        "budget": {"type": "number"},
        "ids": {"type": "array", "items": _STR},
        **{
            k: _STR
            for k in (
                "key",
                "domain",
                "protocol",
                "registration",
                "finding_digest",
                "assessment_digest",
                "reason",
                "boundary",
                "next_test",
            )
        },
        "revision_number": {"type": "integer", "minimum": 0},
        "mode": {
            "type": "string",
            "enum": ["observation", "experiment", "finite", "document", "proof"],
        },
        "scope": {"type": "object", "description": "Exact nonempty admissibility conditions."},
        "spec": {"type": "object", "description": "Exact subject of the domain test."},
        "plan": {
            "type": "object",
            "description": "question, claim, rival, falsifier, spec object, and "
            "probability of support or null",
        },
        "bridge": {
            "type": "object",
            "description": "Optional source finding id (source), digest, roles, mismatch, "
            "target_test",
        },
        "stance": {"type": "string", "enum": ["retain", "narrow", "withdraw", "defer"]},
        "predicate": _PREDICATE,
        "conditions": {"type": "object"},
        "tests": {"type": "array", "items": _PREDICATE},
        "pilots": {"type": "array", "items": _PREDICATE},
        "item": {
            "type": "object",
            "description": (
                "kind=problem/concept/claim/model/method, title, statement. "
                "claim/model require falsifier. Optional aliases and assumptions (string lists), "
                "conditions, prediction, test, limitations, predicate, links [{relation,target}] "
                "where relation=uses/requires/explains/tests/competes/related/addresses. "
                "Models may forecast probes [{event,probability,cost}]."
            ),
        },
    },
}


def _run(g, op, args):
    from . import inquiry, science_curator

    if op in ("instrument", "discover", "confirm"):
        from . import inquiry_runtime

        return inquiry_runtime.execute(g, op, **args)
    if op == "landscape":
        from .research_landscape import landscape

        return dict(landscape=landscape(g, **args))
    if op == "register_pilot":
        from .science_validation import freeze

        # The caller specifies the question, never the strategy, split, score or outcome.
        receipt = freeze(g, tests=args["tests"], pilots=args["pilots"], context=args["conditions"])
        return dict(commitment=receipt, use="pending_independent_validation")
    if op == "lessons":
        view = inquiry.lessons(g, **args)
        if args.get("domain") and not view["cases"]:
            view["scope_hint"] = (
                "No cases under this exact domain filter. Omit domain to look for methods "
                "across authorized fields. Test any analogy locally."
            )
        return view
    if op == "inquire":
        return dict(node=inquiry.register(g, **args))
    if op == "pending":
        return dict(questions=inquiry.pending(g, **args))
    if op == "reflect":
        params = dict(args)
        rev = params.pop("revision_number", 0)
        return dict(node=inquiry.reflect(g, revision=rev, **params))
    if op in ("survey", "summarize_cases"):
        return dict(result=inquiry.survey(g, save=op == "summarize_cases", **args))
    if op == "index_claim":
        from .daily_learning import capture_projection
        from .research_learning import required

        key = required(args["id"])
        capture_projection(g.state, [dict(claim_id=key)])
        node = g.projected(key)
        if not node:
            raise ValueError("no current research judgment")
        return dict(node=node)
    if op == "explore":
        nodes = g.search(**args)

        def preview(n):
            out = dict(brief(n), excerpt=n["statement"][:160])
            if n["origin"] == "host":
                out.update(measurement=n["measurement"], conditions=n["conditions"])
            elif n["origin"] == "calculation":
                out.update(claim_direction=n["claim_direction"], conditions=n["conditions"])
            return out

        view = dict(nodes=[preview(n) for n in nodes])
        if not nodes and args.get("kind") not in (None, "evidence"):
            # A negative result for one type is not a lack of data.
            matches = g.search(args.get("query", ""), kind="evidence", limit=2)
            if args.get("kind") == "method":
                # Raw observation titles can contain private column and arm names.
                matches = [n for n in matches if n["origin"] != "observation"]
            if matches:
                view.update(
                    related_evidence=[preview(n) for n in matches],
                    use="Search hints only. Check conditions and counterexamples.",
                )
            elif g.search(kind="evidence", limit=1):
                view["hint"] = "Measurements exist. Try explore with kind=evidence and no query."
        return view
    if op == "inspect":
        view = g.inspect(args["id"])
        if not view:
            raise ValueError("unknown or stale object")
        return dict(view=view)
    if op == "history":
        return dict(revisions=g.history(args["id"], limit=args.get("limit", 8)))
    if op == "record":
        return dict(
            node=g.record(args["item"], node_id=args.get("id"), expected=args.get("expected", 0))
        )
    if op == "withdraw":
        g.withdraw(args["id"], expected_digest=args["expected_digest"], agent_only=True)
        return dict(withdrawn=True)
    if op == "frontier":
        return dict(questions=g.frontier(**args))
    if op == "calibrate":
        from .science_calibration import calibrate
        from .science_validation import followup

        result = calibrate(
            g, tests=args["tests"], pilots=args["pilots"], context=args["conditions"]
        )
        validation = followup(
            g, tests=args["tests"], pilots=args["pilots"], context=args["conditions"]
        )
        # A smaller in-sample smoothing error can be independent of the pilot outcome.
        # Do not spend a measurement on indistinguishable branches.
        options = result["options"]
        useful = [
            i
            for i, o in enumerate(options)
            if o["eligible"]
            and any(abs(p - q) > 1e-12 for p, q in zip(o["positive"], o["negative"], strict=True))
        ]
        suggested = max(useful, key=lambda i: options[i]["gain"], default=None)
        if validation is None or (
            validation["status"] != "supported" or validation["selected"] != suggested
        ):
            suggested = None
        return dict(
            result=result,
            validation=validation,
            use="prospective_support" if validation and suggested is not None else "review_only",
            suggested_pilot=suggested,
            caution="selected ranks historical scores. Only consider suggested_pilot "
            "(zero-based) after checking time order, cost and applicability.",
        )
    if op == "check":
        return dict(result=evaluate(g, args["predicate"], args["conditions"]))
    if op == "synthesize":
        return dict(
            node=synthesize(g, title=args["title"], tests=args["tests"], context=args["conditions"])
        )
    if op == "distinguish":
        return dict(result=distinguish(g, args["ids"], args["budget"]))
    if op == "methods_for_skill":
        return dict(
            methods=science_curator.methods_for_skill(g.state, args["family"], args["revision"])[
                :12
            ]
        )
    action = science_curator.bind_skill if op == "bind_skill" else science_curator.unbind_skill
    return dict(
        binding=action(
            g.state,
            args["id"],
            expected_digest=args["expected_digest"],
            family=args["family"],
            revision=args["revision"],
        )
    )


def execute(state, operation, science):
    from shared.lib.external_content import frame_payload

    args = {} if science is None else science
    if (
        operation not in _FIELDS
        or not isinstance(args, dict)
        or args.keys() - set(_FIELDS[operation])
        or ("limit" in args and (type(args["limit"]) is not int or not 1 <= args["limit"] <= 12))
    ):
        return dict(status="error", reason="invalid_science_arguments")
    write = operation in _WRITES
    if write and (
        state.node_type not in ("analysis", "experiment", "_orchestrator")
        or promised_read_only(state) is not None
    ):
        return dict(status="error", reason="read_only")
    try:
        graph = Graph(state, read_only=not write)
        out = _run(graph, operation, args)
        result = frame_payload(dict(status="success", **out), via="kb")
        if operation == "inspect" and state.node_type == "analysis":
            from .research_decisions import offer_read

            offer_read(graph, out["view"]["node"], result["view"])
        return result
    except KeyError as exc:
        # Only name public arguments. Never echo an internal missing key.
        error = dict(status="error", reason="missing_science_field")
        for name in _FIELDS[operation]:
            if name not in args and exc.args == (name,):
                error["missing"] = "science." + name
                if name == "conditions":
                    error["hint"] = (
                        "把实测适用条件放在 science.conditions，和 science.predicate "
                        "或 science.tests 同级。顶层 conditions 仅用于 recall。"
                    )
                break
        return error
    except (ValueError, TypeError) as exc:
        return dict(status="error", reason=str(exc)[:160])
    except (OSError, RuntimeError, sqlite3.Error):
        return dict(status="error", reason="science_unavailable")
