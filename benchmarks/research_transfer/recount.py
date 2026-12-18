"""Audit the transfer experiment from output artifacts only. Never visits test project notebooks."""

import argparse
import json
from pathlib import Path

from .ocean import HASHES, TASKS, correct, load, oracle


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def check(output, data):
    result = {}
    for path in sorted(output.glob("*/result.json")):
        run = read_json(path)
        name = run["name"]
        task, prefix = name.split("-")
        spec = TASKS[task]
        if (
            name != path.parent.name
            or name in result
            or run["study"] != list(spec)
            or run["source_sha256"] != HASHES[spec[0]]
        ):
            raise ValueError(f"{name} trial identity or protocol mismatch")
        events = [
            json.loads(s)
            for s in (path.parent / "runs" / run["run"] / "transcript.jsonl")
            .read_text()
            .splitlines()
        ]
        responses = [e for e in events if e["event"] == "llm_response"]
        tokens = sum(e["usage"]["total_tokens"] for e in responses)
        ref = oracle(load(data, spec)[0], spec)
        if run.get("tokens") is not None and tokens != run["tokens"]:
            raise ValueError(f"{name} response accounting mismatch")
        if "expected" in run and run["expected"] != ref:
            raise ValueError(f"{name} expected result changed")
        if run.get("passed"):
            calls = [e for e in events if e["event"] == "tool_call"]
            expected_inputs = dict(
                qc_codes=[1] if spec[6] == "strict" else [1, 2],
                minimum_hours=spec[5],
                anomaly="month_of_year" if spec[7] == "calendar" else "year_month",
                pairing="elapsed",
                lag_days=spec[4],
            )
            valid = any(
                e["name"] == "estimate_persistence"
                and dict(e["args"], qc_codes=sorted(e["args"]["qc_codes"])) == expected_inputs
                for e in calls
            )
            verified = run["advice"] or any(e["name"] == "station_metadata" for e in calls)
            if (
                not valid
                or not verified
                or run["status"] != "completed"
                or not correct(run["answer"], ref)
            ):
                raise ValueError(f"{name} mismatch")
        expected_advice = 0 if task == "F" else int(prefix)
        approved = [
            read_json(output / f"{a}-0" / "approved.json")["digest"]
            for a in ["A", "B"][:expected_advice]
        ]
        if sorted(run["advice"]) != sorted(approved):
            raise ValueError(f"{name} cross-project exposure mismatch")
        result[name] = {
            "model": run["model"],
            "revision": run["revision"],
            "source": run["source_sha256"],
            "protocol": run["protocol_hash"],
            "project": run["project"],
            "prefix": int(prefix),
            "advice": len(run["advice"]),
            "expected": ref,
            "passed": run.get("passed"),
            "interrupted_grading": "expected" not in run,
            "tokens_in_logged_responses": tokens,
            "logged_responses": len(responses),
            "tool_calls": sum(e["event"] == "tool_call" for e in events),
            "analysis_errors": sum(e["event"] == "tool_exception" for e in events),
            "finish": responses[-1]["finish_reason"] if responses else None,
            "seconds": run.get("wall"),
        }
    if len(set(r["project"] for r in result.values())) != len(result):
        raise ValueError("a project was reused")

    primary = [r for key, r in result.items() if not key.startswith("empty_regression-")]
    if len({(r["model"], r["protocol"]) for r in primary}) != 1:
        raise ValueError("model or script changed in primary study")

    def compare(tasks):
        arms = {}
        for i in range(3):
            selected = [result[f"{task}-{i}"] for task in tasks]
            arms[str(i)] = {
                "passed": sum(x["passed"] is True for x in selected),
                "unknown": sum(x["passed"] is None for x in selected),
                "tokens": sum(x["tokens_in_logged_responses"] for x in selected),
                "calls": sum(x["tool_calls"] for x in selected),
                "seconds": round(sum(x["seconds"] for x in selected), 3)
                if all(x["seconds"] is not None for x in selected)
                else None,
            }
        return arms

    return {
        "estimable": compare("CDF"),
        "matching_conditions": compare("CD"),
        "protocol_change": compare("F"),
        "original_complete_denominator": compare("CDEF"),
        "empty_sample": compare("E"),
        "development_recheck": compare(["empty_regression"])
        if any(name.startswith("empty_regression-") for name in result)
        else None,
        "learning": {
            "research_tokens": sum(result[f"{p}-0"]["tokens_in_logged_responses"] for p in "AB"),
            "curator_tokens": sum(
                read_json(output / f"{p}-0" / "review.json")["receipt"]["tokens"] for p in "AB"
            ),
        },
        "trials": result,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(check(args.output, args.data), ensure_ascii=False, indent=2))
