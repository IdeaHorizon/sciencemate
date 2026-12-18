"""Host-bound instruments for open questions in ordinary workspaces.

A project can try bounded discovery tests and select one for a blind repeat.
The host owns eligibility, both read-only computations and access to the
unseen sample. Only the public design and bounded receipts reach the agent.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from . import inquiry, inquiry_flow
from .research_learning import digest, encode
from .science_graph import Graph, _id, _text

_TABLE = """CREATE TABLE IF NOT EXISTS inquiry_instruments(
 id TEXT PRIMARY KEY, contract TEXT NOT NULL, probes TEXT NOT NULL)"""


@dataclass(frozen=True)
class _Instrument:
    owner: str
    run: str
    key: str
    profile: str
    validate: Callable
    discover: Callable
    measure: Callable
    reference: Callable

    @property
    def registration(self):
        return digest(["instrument-v1", self.key, self.profile])


def bind(
    state,
    *,
    key,
    domain,
    mode,
    protocol,
    scope,
    design,
    source,
    lineage,
    validate,
    discover,
    measure,
    reference,
    budget=3,
):
    """Bind only trusted, pure functions to one authorized run.

    validate returns True only for allowed canonical test objects. discover
    returns a small public dict. Include split, evaluator and input versions
    in the pinned design/source. Callback implementations never come from tools.
    """
    if (
        getattr(state, "_checked_run", None)
        or getattr(state, "_inquiry_run", None)
        or state.node_type not in ("analysis", "experiment", "_orchestrator")
        or type(budget) is not int
        or not 1 <= budget <= 12
        or measure is reference
        or not all(callable(fn) for fn in (validate, discover, measure, reference))
    ):
        raise ValueError("invalid or duplicate instrument")
    g = Graph(state)
    contract = inquiry._contract(domain, mode, protocol, scope, {"placeholder": True})
    contract.pop("spec")
    profile = encode(
        dict(
            contract=contract,
            design=inquiry._obj(design, 4000),
            source=_id(source),
            lineage=_text(lineage, 200),
            budget=budget,
        )
    )
    inst = _Instrument(
        g.owner,
        state.run_id,
        digest([g.owner, _text(key, 128)]),
        profile,
        validate,
        discover,
        measure,
        reference,
    )
    with g._db(True) as db:
        db.execute(_TABLE)
        db.execute(
            "INSERT OR IGNORE INTO inquiry_instruments VALUES(?,?,?)",
            (inst.key, digest(inst.profile), "[]"),
        )
        _load(g, db, inst)
    state._inquiry_run = inst


def _load(g, db, inst):
    if inst is None or (g.owner, g.state.run_id) != (inst.owner, inst.run):
        raise ValueError("no instrument for this run")
    row = db.execute(
        "SELECT contract, probes FROM inquiry_instruments WHERE id=?", (inst.key,)
    ).fetchone()
    if not row or row["contract"] != digest(inst.profile):
        raise ValueError("instrument identity changed")
    return json.loads(row["probes"])


def _locked(g, db, inst):
    ident = g._identity("inquiry", digest(["inquiry-v1", inst.registration]))
    if db.execute("SELECT 1 FROM science_heads WHERE id=?", (ident,)).fetchone():
        if not (trial := g._read(db, ident)):
            raise ValueError("registration is no longer accessible")
        return trial
    return None


def _public_call(fn, test):
    try:
        return fn(json.loads(encode(test)))
    except Exception:
        raise ValueError("instrument could not evaluate test") from None


def _eligible(inst, spec):
    test = inquiry._obj(spec, 1800)
    if _public_call(inst.validate, test) is not True:
        schema = json.loads(inst.profile)["design"].get("schema")
        fields = schema.get("properties") if isinstance(schema, dict) else None
        if isinstance(fields, dict) and fields and schema.get("additionalProperties") is False:
            raise ValueError(
                "inadmissible test. Use only these science.spec keys and check allowed values: "
                + ", ".join(sorted(fields))[:80]
            )
        raise ValueError("inadmissible test")
    return test


def execute(g, operation, **args):
    inst = getattr(g.state, "_inquiry_run", None)
    if not inst:
        raise ValueError("no instrument for this run")
    params = json.loads(inst.profile)
    with g._db(operation == "discover") as db:
        probes = _load(g, db, inst)
        trial = _locked(g, db, inst)
        if operation == "instrument":
            measured = trial and g._read(db, g._identity("finding", trial["id"]))
            reviewed = measured and g._read(db, g._identity("reflection", trial["id"]))
            left = params["budget"] - len(probes)
            available = inquiry_flow.actions(
                remaining=left if not trial else 0,
                ready=bool(probes),
                checked=bool(measured),
                reviewed=bool(reviewed),
                consulted=False,
            )
            names = {
                "consult": "lessons",
                "explore": "discover",
                "freeze": "confirm",
                "reflect": "reflect",
            }
            return dict(
                design=params["design"],
                contract=params["contract"],
                probes=probes,
                remaining=left if not trial else 0,
                actions=[names[a] for a in available if not trial or a != "consult"],
                registration=trial,
                finding=measured,
                reviewed=bool(reviewed),
            )
        if operation == "discover":
            if trial:
                raise ValueError("discovery closed")
            spec = _eligible(inst, args["spec"])
            for p in probes:
                if encode(spec) == encode(p["spec"]):
                    return dict(probe=p, remaining=params["budget"] - len(probes))
            if len(probes) >= params["budget"]:
                raise ValueError("discovery budget exhausted")
            result = inquiry._obj(_public_call(inst.discover, spec), 2400)
            probes.append(dict(spec=spec, result=result))
            db.execute(
                "UPDATE inquiry_instruments SET probes=? WHERE id=?", (encode(probes), inst.key)
            )
            return dict(probe=probes[-1], remaining=params["budget"] - len(probes))
        if operation != "confirm" or not isinstance(args.get("plan"), dict):
            raise ValueError("confirmation requires plan")
        test = _eligible(inst, args["plan"].get("spec"))
        if not any(encode(p["spec"]) == encode(test) for p in probes):
            raise ValueError("select an explored test")
    # Atomic, idempotent, one registration per instrument. A failed checker
    # never opens discovery again or permits a different forecast on retry.
    trial = inquiry.register(g, key=inst.registration, **params["contract"], **args)
    finding_id = g._identity("finding", trial["id"])
    if not (finding := g.get(finding_id)):

        def checked(fn):
            return lambda s: _public_call(fn, s)

        finding = inquiry.certify(
            g,
            registration=trial["id"],
            expected_digest=trial["digest"],
            source=params["source"],
            lineage=params["lineage"],
            measure=checked(inst.measure),
            reference=checked(inst.reference),
        )
    return dict(
        registration=trial, finding=finding, assessment=inquiry.survey(g, **trial["contract"])
    )
