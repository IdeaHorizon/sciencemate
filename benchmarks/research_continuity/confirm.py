"""Spatial confirmation. Keep the advisory probability and the investigator answer separate."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from hashlib import sha256
from pathlib import Path

from . import _audit, transfer
from . import decisions as d
from . import real_data as data

ARMS = ("blind", "summary", "calibrated")


def _protocols():
    def contract(protocol, key):
        return dict(protocol=protocol, metric=key, unit="difference", relation="gt", threshold=0.10)

    tests = [contract(data.VERSION, k) for k in data.ANCHORS]
    pilots = [contract(data.VERSION + "-pilot", k) for k in data.ACTIONS]
    return tests, pilots


def _archive(home, root):
    from core.science_graph import Graph
    from core.science_inference import attest

    folder = root / "real"
    waves, _, _ = _audit.verify_locks(folder, root / "online")
    sources = [r["case"] for k in ("source", "cold") for r in waves[k]]
    manifest = data._manifest(folder)
    catalog = []
    for c in sources:
        key = c["id"]
        entry = manifest[key]
        g = Graph(d.workspace(home, "station" + key))
        receipts = []
        for split in ("pilot", "final"):

            def numbers(fn, split=split, entry=entry, key=key):
                if split == "pilot":
                    out = {}
                    for action in data.ACTIONS:
                        try:
                            out.update(fn(folder, key, entry, split, [action]))
                        except data.NoMatches:
                            continue
                else:
                    out = fn(folder, key, entry, split, [*data.ANCHORS, "normal_week"])
                return {
                    k: dict(n=x["n"], estimate=x["estimate"])
                    for k, x in out.items()
                    if split == "pilot" or k in data.ANCHORS
                }

            receipts.extend(
                attest(
                    g,
                    protocol=data.VERSION + ("-pilot" if split == "pilot" else ""),
                    unit="difference",
                    context=c["context"],
                    lineage=c["lineage"],
                    sample=entry["raw_sha256"],
                    measure=lambda f=numbers: f(data._primary),
                    reference=lambda f=numbers: f(data._independent),
                    notify=False,
                )
            )
        catalog.append((c, g, receipts))
    if len(catalog) != 24:
        raise ValueError("incomplete archive")
    return catalog


def _summaries(home, root):
    from core.science_calibration import calibrate
    from core.science_graph import Graph
    from core.science_inference import synthesize

    history = _archive(home, root)
    summaries = {}
    tests, pilots = _protocols()
    for level in ("high", "low"):
        context = {"flashiness": level}
        office = Graph(d.workspace(home, "archive" + level))
        for case, src, receipts in history:
            if case["context"] == context:
                for r in receipts:
                    src.grant(
                        office,
                        r["id"],
                        expected_digest=r["digest"],
                        actor="benchmark",
                        authorize=lambda a, _s, _t: a == "benchmark",
                    )
        summary = synthesize(office, title=transfer.QUESTION, tests=tests, context=context)
        skill = calibrate(office, tests=tests, pilots=pilots, context=context)
        if skill["status"] != "ready" or skill["excluded"]:
            raise ValueError("incomplete or invalid calibration")
        skill.pop("digest")
        summaries[level] = dict(results=summary["results"], calibration=skill)
    return summaries


def _tasks(folder, cases, summaries):
    from . import fresh_data

    for i, c in enumerate(cases):
        archive = summaries[c["context"]["flashiness"]]
        skill = archive["calibration"]
        current = skill["selected"]
        branch = skill["options"][current] if current is not None else None
        action = branch["pilot"]["metric"] if branch else "pulse"
        obs = fresh_data.observe(folder, c["id"], action)
        base = dict(zip(data.ANCHORS, skill["base"], strict=True))
        estimate = base
        matched = 0
        if branch and obs["n"]:
            direction = "positive" if obs["positive"] else "negative"
            estimate = dict(zip(data.ANCHORS, branch[direction], strict=True))
            matched = branch["n_" + direction]
        summary = dict(results=archive["results"], context=c["context"], uncertainty=transfer.NOTE)
        rich = dict(
            summary,
            smoothed_base_rate=base,
            historical_forecast_given_this_pilot=estimate,
            matched_pilots=matched,
            historical_gain=branch["gain"] if branch else None,
            interpretation="Historical pilot gain against the rate is leave-one-station-out "
            "Brier improvement including selection. Rates use one pseudocount each way. "
            "Branch forecasts shrink toward base with weight two. No adjustment if no "
            "eligible probe or pilot missing. Use only if justified. You may disagree.",
        )
        packets = dict(blind=None, summary=summary, calibrated=rich)
        start = i % len(ARMS)
        for arm in ARMS[start:] + ARMS[:start]:
            yield dict(
                case=c, arm=arm, observed=obs, packet=packets[arm], base=base, estimate=estimate
            )


def text(row):
    return "\n".join(
        [
            data.DESCRIPTION,
            row["case"]["description"],
            "Your single pilot was selected upstream. No additional probes.",
            "Pilot: " + json.dumps(row["observed"], sort_keys=True),
            "Historical evidence: " + json.dumps(row["packet"], sort_keys=True),
            "Call revise. Give your three calibrated probabilities for the later period, "
            "one limitation and one feasible next test. Be concise.",
        ]
    )


def key(row):
    return row["case"]["id"] + "-" + row["arm"]


def _prepare(home, root):
    from core import science_calibration

    from . import fresh_data

    out = root / "fresh"
    folder = out / "real"
    cases = fresh_data.cases(folder)
    if len(cases) != 16 or len(set(c["lineage"] for c in cases + data.cases(root / "real"))) != 40:
        raise ValueError("unexpected sites")
    files = [
        Path(__file__),
        Path(__file__).with_name("CONFIRM.md"),
        Path(fresh_data.__file__),
        Path(science_calibration.__file__),
        folder / "protocol.json",
        folder / "manifest.json",
    ]
    registration = dict(
        files={p.name: sha256(p.read_bytes()).hexdigest() for p in files},
        cases=d.fingerprint(cases),
    )
    path = out / "frozen.json"
    if path.exists():
        _audit.equal(d.read(path), registration, "registration")
    else:
        d.save(path, registration)
    history = _summaries(home, root)
    return registration, history, list(_tasks(folder, cases, history))


async def run(root, part):
    from core.llm import LLMClient

    out = root / "fresh"
    dest = out / ("batch" + str(part))
    dest.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        d.initialize(home)
        reg, history, tasks = _prepare(home, root)
        d.save(dest / "historical.json", history)
        client = LLMClient(max_retries=1, timeout=155)
        limiter = asyncio.Semaphore(2)

        async def ask(row):
            name = key(row)
            path = dest / (name + ".json")
            if path.exists():
                existing = d.read(path)
                _audit.equal({k: existing[k] for k in row}, row, "changed trial")
                return existing
            state = d.workspace(home, name)
            calls = []
            response = await d.ask(
                client, state, "revise", text(row), calls, dest / (name + ".calls.json"), limiter
            )
            if not response:
                raise RuntimeError("unresolved confirmation " + name)
            result = dict(row, calls=calls, final=response)
            d.save(path, result)
            print("locked", part, name, len(calls), flush=True)
            return result

        answers = await asyncio.gather(
            *(ask(t) for t in tasks[part * 24 : (part + 1) * 24]), return_exceptions=True
        )
        for answer in answers:
            if isinstance(answer, BaseException):
                raise answer
        d.save(dest / "lock.json", d.fingerprint([reg, history, answers]))
        print("complete", part, len(answers), flush=True)


def verify(root):
    import os
    from unittest.mock import patch

    with patch.dict(os.environ), tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        d.setup(home)
        reg, history, tasks = _prepare(home, root)
    if len(tasks) != 48:
        raise ValueError("expected 48 responses")
    results = []
    for part in (0, 1):
        dest = root / "fresh" / ("batch" + str(part))
        rows = [_audit.read(dest / (key(t) + ".json")) for t in tasks[part * 24 : (part + 1) * 24]]
        _audit.equal(_audit.read(dest / "historical.json"), history, "historical estimates")
        _audit.equal(d.fingerprint([reg, history, rows]), _audit.read(dest / "lock.json"), "lock")
        results.extend(rows)
    for index, (t, r) in enumerate(zip(tasks, results, strict=True)):
        name = key(t)
        dest = root / "fresh" / ("batch" + str(index // 24))
        _audit.equal({k: r[k] for k in t}, t, name)
        _audit.equal(r["calls"], _audit.read(dest / (name + ".calls.json")), name)
        d.validate(r["final"], d.schema("revise")["function"]["parameters"])
        _audit.check(_audit._calls(r["calls"], "revise", text(t), name), name)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("online", type=Path)
    parser.add_argument("part", type=int, choices=(0, 1))
    args = parser.parse_args()
    asyncio.run(run(args.root, args.part))
