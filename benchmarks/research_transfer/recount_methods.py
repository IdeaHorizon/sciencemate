"""Audit voluntary retrieval episodes without exporting model transcripts."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from . import on_demand as study
from .recount import read_json
from .skill_study import HASHES, measure, oracle, recipe, require


def check(output, data):
    paths = {k: data / f"{k}-hourly.nc" for k in HASHES}
    for k, path in paths.items():
        with path.open("rb") as handle:
            require(hashlib.file_digest(handle, "sha256").hexdigest() == HASHES[k], "input hash")
    script = hashlib.sha256(Path(study.__file__).read_bytes()).hexdigest()
    results, totals = {}, {}
    for arm in ("cold", "index"):
        rows = []
        for window, spec in study.WINDOWS.items():
            name = f"{window}-{arm}"
            folder = output / name
            run = read_json(folder / "result.json")
            require(run["name"] == name and run["script_sha256"] == script, name)
            require(run["window"] == spec and run["task"] == study.prompt(spec), name)
            require(run["inputs"] == HASHES, name)
            require((recipe()["name"] in run["index"]) == (arm == "index"), name)
            logs = folder / "runs" / run["run"] / "transcript.jsonl"
            events = list(map(json.loads, logs.read_text().splitlines()))
            counter = sum(
                e["usage"]["total_tokens"] for e in events if e["event"] == "llm_response"
            )
            require(counter == run["tokens"], name)
            loads = [e for e in events if e["event"] == "skill_loaded"]
            methods = [e["revision"] for e in loads if e["origin"] == "method"]
            if arm == "cold":
                require(not methods and not run["qualification"], name)
            else:
                q = run["qualification"]
                require(q["passed"] and len(q["cases"]) == 5, name)
                require(all(r == q["revision"] for r in methods), name)
            calls = [e for e in events if e["event"] == "tool_call"]
            values = run["measurements"]
            actual = [e["args"] for e in calls if e["name"] == "contrast"]
            require(
                actual == [dict(alignment=m["alignment"], quorum=m["quorum"]) for m in values], name
            )
            for v in values:
                require(
                    v["value"]
                    == measure(
                        paths, [*spec[:-1], v["quorum"]], recipe(v["alignment"])["body_markdown"]
                    ),
                    name,
                )
            ref = oracle(paths, spec)
            require(ref == run["reference"] and study.grade(run, ref, spec) == run["passed"], name)
            # Post-hoc sensitivity diagnostic. Never changes the primary score.
            consistent = any(study.grade(dict(run, measurements=[v]), ref, spec) for v in values)
            row = dict(
                window=spec,
                reference=ref,
                model=run["model"],
                run=run["run"],
                revision=run["revision"],
                strict=run["passed"],
                answer_with_valid_call=consistent,
                target_loaded=bool(methods),
                loaded_names=[e["name"] for e in loads],
                calls=len(calls),
                measurements=actual,
                method_requests=sum(e["name"] == "load_skill" for e in calls),
                tokens=counter,
                seconds=round(run["seconds"], 3),
            )
            results[name] = row
            rows.append(row)
        totals[arm] = {
            k: sum(r[k] for r in rows)
            for k in (
                "strict",
                "answer_with_valid_call",
                "target_loaded",
                "calls",
                "method_requests",
                "tokens",
                "seconds",
            )
        }
    require(len({r["run"] for r in results.values()}) == len(results), "reused run")
    require(len({r["model"] for r in results.values()}) == 1, "model changed")
    return dict(totals=totals, trials=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    options = parser.parse_args()
    print(json.dumps(check(options.output, options.data), indent=2))
