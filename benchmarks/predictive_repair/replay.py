"""Verify recorded feedback, recompute losses, replay as-of views on the installed code.

Run as a standalone process. The replay uses a temporary copy of the account database.
The original records, approvals and model outputs are never updated.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from benchmarks.autonomous_research.recount import require
from benchmarks.autonomous_research.science import CASES, HASH, daily, scalar_data
from benchmarks.autonomous_research.trial import setup

from .run import ORDER, after_feedback, agree, outcomes, question, verify


def verify_history(output, inputs, tmp):
    setup(tmp)
    from core.autonomous_learning import current
    from core.research_learning import Notebook, digest
    from core.state import State

    docs = {k: json.loads((output / (k + ".json")).read_bytes()) for k in ORDER}
    states = {
        k: State.new(
            "experiment", tmp / "runs", project_id="masked-" + k, tenant_id="reconstruction"
        )
        for k in ORDER
    }
    for s in states.values():
        s.actor_id = "benchmark"
    (dbfile,) = (output / "home/user/learning").glob("*/v1.sqlite")
    target = Notebook(states["C"]).path
    with (
        closing(sqlite3.connect(dbfile.resolve().as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(target)) as dest,
    ):
        src.backup(dest)
    results = []
    for name, row in docs.items():
        task = name[0]
        b = Notebook(states[name])
        require(
            row["task"] == question(task) and row["source"] == HASH[CASES[task][0]], "task changed"
        )
        truth = verify(scalar_data(inputs, task))
        require(
            agree(outcomes(daily(inputs, task)), truth) and agree(row["reference"], truth),
            "numeric disagreement",
        )
        events = list(
            map(
                json.loads,
                (output / "runs" / row["run"] / "transcript.jsonl").read_text().splitlines(),
            )
        )
        traces = [e for e in events if e["event"] == "tool_call" and e["name"] == "check_gap"]
        answer = row["answer"]
        steps = row["attempts"]
        require(bool(steps), "missing measurement")
        history = ORDER[: ORDER.index(name)]
        for stage, visible in [("before", history), ("after", history + (name,))]:
            with b.transaction(write=True) as db:
                for k, state in states.items():
                    db.execute(
                        "UPDATE method_checks SET retired=? WHERE scope=?",
                        (int(k not in visible), Notebook(state, read_only=True).scope),
                    )
            require(current(states[name]) == row[stage], "as-of mismatch " + stage + " " + name)
        with b.transaction() as db:
            ledger = {
                (r["kind"], r["id"]): json.loads(r["body"])
                for r in db.execute("SELECT * FROM events WHERE scope=?", (b.scope,))
            }
            for curation in row["curations"]:
                result = db.execute(
                    "SELECT * FROM jobs WHERE id=? AND scope=?", (curation["job_id"], b.scope)
                ).fetchone()
                require(
                    result["status"] == curation["status"] == "checked"
                    and digest(json.loads(result["result"])) == curation["result_digest"],
                    "review mismatch",
                )
                require(
                    ledger["procedure_check", curation["receipt"]]["decision"]
                    in {x["key"] for x in steps},
                    "unlinked verification",
                )
        for item in steps:
            method = item["method"]
            choice = {"method": method}
            ok = truth["rmse"][method] <= min(truth["rmse"].values()) + 1e-10
            decision = ledger["decision", item["key"]]
            require(
                any(t["args"] == choice for t in traces)
                and digest(decision) == item["frozen"]
                and decision["run"] == row["run"]
                and json.loads(decision["choice"]) == item["choice"] == choice,
                "choice changed",
            )
            outcome = ledger["outcome", item["key"]]
            require(
                outcome["passed"] == item["passed"] == ok
                and math.isclose(item["rmse"], truth["rmse"][method], rel_tol=1e-8)
                and outcome["output"]
                == digest([row["source"], task, choice, truth["n"], item["rmse"]]),
                "bad evaluation",
            )
        passed = bool(
            row["status"] == "completed"
            and steps[-1]["passed"]
            and isinstance(answer, dict)
            and answer.get("method") == steps[-1]["method"]
            and abs(answer["rmse"] - steps[-1]["rmse"]) <= 1e-6
        )
        corrected = bool(passed and not steps[0]["passed"] and after_feedback(events))
        require(
            row["correct_report"] == passed
            and row["corrected"] == corrected
            and steps[0]["passed"] == row["first"],
            "score mismatch",
        )
        visible = False
        seen = False
        for event in events:
            if event["event"] == "learning_retrieved" and event.get("records"):
                seen = True
            if event["event"] == "llm_request" and seen:
                visible = True
            if event == traces[0]:
                break
        results.append(
            dict(
                name=name,
                n=truth["n"],
                errors=truth["rmse"],
                first=row["first"],
                corrected=corrected,
                passed=passed,
                choices=[s["method"] for s in steps],
                kb_before=visible,
                prior_skill=bool(steps[0]["loaded"]),
                active_after=row["after"]["active"],
                tokens=row["tokens"],
                reviews=len(row["curations"]),
                curator_tokens=sum(r["tokens"] for r in row["curations"]),
            )
        )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--inputs", required=True, type=Path)
    opts = parser.parse_args()
    with tempfile.TemporaryDirectory() as d:
        print(json.dumps(verify_history(opts.output, opts.inputs, Path(d).resolve()), indent=2))
