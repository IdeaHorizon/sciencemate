"""Consume precommitted, directly granted observations. No target outcomes."""

from __future__ import annotations

import argparse
import asyncio
import os
import tempfile
from hashlib import sha256
from pathlib import Path

from . import decisions as d
from . import real_data as data

QUESTION = (
    "Directional persistence of discharge. Pulse = high flow 1d, "
    "memory = high flow 7d, ordinary = ordinary flow 1d. Can a rise predict a further rise?"
)
NOTE = (
    "Matched historical station counts only. All exceptions retained. "
    "Conditions may differ within a stratum. "
    "A curator question is unverified. No causal inference."
)


def verify(folder, out, cases):
    paths = [
        Path(d.__file__),
        Path(data.__file__),
        Path(d.__file__).with_name("PROTOCOL.md"),
        folder / "protocol.json",
        folder / "manifest.json",
    ]
    expected = dict(
        inputs=d.fingerprint(cases),
        files={p.name: sha256(p.read_bytes()).hexdigest() for p in paths},
    )
    if expected != d.read(out / "registration.json"):
        raise ValueError("changed input")
    sources = [c for c in cases if c["partition"] == "source"]
    records = [d.read(out / "source" / (case["id"] + ".json")) for case in sources]
    if (
        len(records) != 12
        or [r["case"] for r in records] != sources
        or d.read(out / "source/lock.json") != list(map(d.fingerprint, records))
    ):
        raise ValueError("unlocked source projects")
    return sources


def catalog(home, folder, sources):
    from core.science_graph import Graph
    from core.science_inference import attest

    manifest = d.read(folder / "manifest.json")
    result = []
    for case in sources:
        cid = case["id"]
        if case["partition"] != "source" or manifest[cid]["phase"] != "source":
            raise ValueError("unregistered source")
        g = Graph(d.workspace(home, "S" + cid))

        def numbers(fn, cid=cid):
            return {
                k: dict(estimate=row["estimate"], n=row["n"]) for k, row in fn(folder, cid).items()
            }

        nodes = attest(
            g,
            protocol=data.VERSION,
            unit="difference",
            context=case["context"],
            lineage=case["lineage"],
            sample=manifest[cid]["final"]["canonical"],
            measure=lambda fn=numbers: fn(data.holdout),
            reference=lambda fn=numbers: fn(data.reference),
            notify=False,
        )
        result.append((case, g, nodes))
    return result


def prepare(state, sources, case):
    from core.science_graph import Graph
    from core.science_inference import synthesize

    g = Graph(state)
    count = 0
    for c, src, nodes in sources:
        if c["context"] != case["context"]:
            continue
        count += 1
        for n in nodes:
            if n["measurement"]["metric"] in data.ANCHORS:
                src.grant(
                    g,
                    n["id"],
                    expected_digest=n["digest"],
                    actor="benchmark",
                    authorize=lambda actor, _src, _dst: actor == "benchmark",
                )
    tests = [
        dict(protocol=data.VERSION, metric=k, unit="difference", relation="gt", threshold=0.10)
        for k in data.ANCHORS
    ]
    n = synthesize(g, title=QUESTION, tests=tests, context=case["context"])
    if any(r["independent"] != count for r in n["results"]):
        raise ValueError("incomplete historical evidence")
    return g, n


async def packet(state, graph, summary, path, limiter):
    from core.learning_review import work_once
    from core.llm import LLMClient

    fixed = dict(context=summary["conditions"], results=summary["results"], uncertainty=NOTE)
    if path.exists():
        old = d.read(path)
        if old["anchor"] != d.fingerprint(fixed):
            raise ValueError("archive changed")
        q = old["question"]
    else:
        client = LLMClient(max_retries=1, timeout=145)
        async with limiter:
            receipt = await work_once(state, client, daily_tokens=30000, science_only=True)
        questions = [
            n for n in graph.search(kind="problem") if n["origin"] == "curator" and n["local"]
        ]
        q = (
            {k: questions[0][k] for k in ("title", "statement", "test") if k in questions[0]}
            if questions
            else None
        )
        d.save(path, dict(anchor=d.fingerprint(fixed), question=q, review=receipt))
        print("review", path.stem, receipt["status"], flush=True)
    if not graph.get(summary["id"]):
        raise ValueError("stale synthesis")
    return dict(fixed, question=q)


async def run(root, out, label):
    folder = root / "real"
    directory = out / label
    directory.mkdir(exist_ok=True)
    cases = data.cases(folder)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        d.initialize(home)
        sources = catalog(
            home, folder, verify(folder, out, cases)[: {"half": 6, "full": 12}[label]]
        )
        states = []
        os.environ["HARNESS_LEARNING_REVIEW"] = "1"
        for case in cases:
            if case["partition"] == "test":
                state = d.workspace(home, label + case["id"])
                states.append((state, case, *prepare(state, sources, case)))
        os.environ["HARNESS_LEARNING_REVIEW"] = "0"
        limiter = asyncio.Semaphore(2)

        async def investigate(state, c, g, n):
            history = await packet(state, g, n, directory / (c["id"] + ".packet.json"), limiter)
            return await d.choose(state, c, history, folder, directory, limiter)

        results = await asyncio.gather(
            *(investigate(*row) for row in states), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        if len(results) != 12:
            raise ValueError("incomplete wave")
        d.save(directory / "lock.json", list(map(d.fingerprint, results)))
        print("complete", label, len(results), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("label", choices=["half", "full"])
    args = parser.parse_args()
    asyncio.run(run(args.root, args.out, args.label))
