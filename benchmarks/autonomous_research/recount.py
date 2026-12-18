"""Offline verification of fixed study receipts. No network or model calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from itertools import product
from pathlib import Path

from .science import (
    CASES,
    CHOICES,
    HASH,
    daily,
    estimate,
    grade,
    numbers_ok,
    plan_ok,
    question,
    reference,
    scalar_data,
)
from .trial import CONTROL, SEQUENCE, SOURCES, protocol


def require(value, note):
    if not value:
        raise ValueError(note)


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()


def audit_ledger(output, row, events):
    # Fixed benchmark identity. Compare the ledger with the original calculation
    # and the independent review receipt. Read-only, with no access to live state.
    (db_path,) = (output / "home/user/learning").glob("*/v1.sqlite")
    scope = hashlib.sha256(json.dumps(["study", row["project"], None]).encode()).hexdigest()
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        raw = db.execute("SELECT kind,id,body FROM events WHERE scope=?", (scope,))
        ledger = {(kind, key): json.loads(value) for kind, key, value in raw}
    task = row["task"]
    for step in row["calculations"]:
        key = step["id"]
        body = ledger["decision", key]
        require(
            digest(body) == step["frozen"]
            and body["run"] == row["run"]
            and json.loads(body["choice"]) == step["choice"]
            and body["question"] == question(task),
            "decision mismatch",
        )
        outcome = ledger["outcome", key]
        require(
            outcome["checker"] == "calendar-loss.v1"
            and outcome["passed"] == plan_ok(step, row["expected"], task == "D"),
            "checker mismatch",
        )
        require(
            outcome["output"]
            == digest(
                dict(
                    source=row["source_sha256"],
                    spec=CASES[task],
                    choice=step["choice"],
                    result=step["result"],
                )
            ),
            "output receipt mismatch",
        )
        evidence = [
            e.get("result_preview")
            for e in events
            if e["event"] == "tool_result" and e["name"] == "interval_risk"
        ]
        require(dict(status="success", id=key, **step["result"]) in evidence, "calculator receipt")
    for checked in row["reviews"]:
        receipt = checked["receipt"]
        proof = ledger["procedure_check", receipt["receipt"]]
        require(proof["decision"] == checked["calculation"], "wrong review binding")
        require(
            proof["output"] == ledger["outcome", proof["decision"]]["output"], "reviewed output"
        )
        if receipt.get("run_id"):
            path = output / row["name"] / "runs" / receipt["run_id"] / "transcript.jsonl"
            reviews = [
                r for r in map(json.loads, path.open()) if r["event"] == "learning_review_receipt"
            ]
            require(
                len(reviews) == 1
                and reviews[0]["run_id"] != row["run"]
                and reviews[0]["node_type"] == "_curator"
                and all(
                    receipt[k] == reviews[0][k]
                    for k in ("job_id", "result_digest", "tokens", "status")
                ),
                "missing independent curator receipt",
            )


def visible_before(events, call_index):
    # Calls requested in the same response are executed sequentially by the host.
    # The model cannot have read their results when choosing the other arguments.
    last_request = max(
        (i for i, e in enumerate(events[:call_index]) if e["event"] == "llm_request"), default=0
    )
    return events[:last_request]


def verify(output, inputs, name):
    base = output / name
    row = json.loads((base / "result.json").read_text())
    task = name[0]
    spec = CASES[task]
    require(
        row["name"] == name and row["task"] == task and row["spec"] == list(spec),
        name + " identity",
    )
    require(row["closed"] and row["protocol"] == protocol(), f"{name} protocol")
    require(row["question"] == question(task) and row["source_sha256"] == HASH[spec[0]], "input")
    ref = reference(scalar_data(inputs, task), spec[-1], task == "D")
    require(row["expected"] == ref, f"{name} reference")
    checked = grade(row, ref)
    require(all(row[k] == v for k, v in checked.items()), f"{name} grade")
    series = daily(inputs, task)
    path = base / "runs" / row["run"] / "transcript.jsonl"
    events = [json.loads(s) for s in path.open()]
    audit_ledger(output, row, events)
    responses = [e for e in events if e["event"] == "llm_response"]
    require(sum(e["usage"]["total_tokens"] for e in responses) == row["tokens"], "usage mismatch")
    actions = [
        dict(tool=e["name"], args=e.get("args")) for e in events if e["event"] == "tool_call"
    ]
    require(row["actions"] == actions, f"{name} actions")
    recalls = [e["records"] for e in events if e["event"] == "learning_retrieved"]
    require(recalls == row["recalls"], f"{name} recall")
    expected_digests = {entry["digest"] for entry in row["before"]["records"]}
    require(all(set(r) <= expected_digests for r in recalls), f"{name} unseen recall")
    first_calculation = next(
        (
            i
            for i, e in enumerate(events)
            if e["event"] == "tool_call" and e["name"] == "interval_risk"
        ),
        len(events),
    )
    methods_loaded = {
        e["family_id"]: e["revision"]
        for e in events
        if e["event"] == "skill_loaded" and e.get("revision")
    }
    require(methods_loaded == row["loaded"], f"{name} loaded method mismatch")
    require(
        all(x["tool"] in {"research_learning", "load_skill", "interval_risk"} for x in actions),
        name + " unapproved calls",
    )
    b = row["before"]
    prior = [r for r in b["records"] if r["eligible"]]
    eligible = {r["digest"] for r in prior}
    applied = loaded = read_before = False
    primary = row["answer"].get("primary") if isinstance(row["answer"], dict) else None
    steps = row["calculations"]
    calls = [
        (i, e["args"])
        for i, e in enumerate(events)
        if e["event"] == "tool_call" and e["name"] == "interval_risk"
    ]
    require(len(calls) == len(steps), f"{name} call receipts")
    for (i, c), step in zip(calls, steps, strict=True):
        require(c == step["choice"] and estimate(series, spec[-1], c) == step["result"], name)
        if step["id"] != primary:
            continue
        loaded = bool(
            step["loaded"].get(b.get("family"))
            and any(
                e["event"] == "skill_loaded"
                and e["family_id"] == b["family"]
                and e["revision"] == step["loaded"][b["family"]]
                for e in visible_before(events, i)
            )
        )
        read_before = bool(
            any(
                e["event"] == "learning_retrieved" and eligible.intersection(e["records"])
                for e in visible_before(events, i)
            )
        )
        applied = bool(loaded and b["active"] == c and checked["primary_plan"])
    if name in CONTROL or name in {"A0", "D2"}:
        require(
            not (b["records"] or b["active"] or row["briefing"] or row["index"]),
            name + " isolation",
        )
    reviews = row["reviews"]
    if name not in SOURCES:
        require(not reviews and row["after"] == b, name + " publication")
    else:
        require(
            len(reviews) == len({tuple(sorted(p["choice"].items())) for p in steps}), "review count"
        )
    for x in reviews:
        step = next(p for p in steps if p["id"] == x["calculation"])
        require(x["passed"] == plan_ok(step, ref, task == "D"), "method check")
    return dict(
        name=name,
        **checked,
        status=row["status"],
        kb_before_first=any(
            e["event"] == "learning_retrieved" and eligible.intersection(e["records"])
            for e in visible_before(events, first_calculation)
        ),
        any_method_loaded=bool(methods_loaded),
        positive_retrieved=any(eligible.intersection(r) for r in recalls),
        same_primary_as_active=bool(
            b["active"] and any(p["choice"] == b["active"] and p["id"] == primary for p in steps)
        ),
        named_primary=primary,
        n=ref["n"],
        months=ref["months"],
        expected=ref["estimate"],
        controls=len(steps),
        actions=len(actions),
        positive_sources=b["independent"],
        rejected=len(b["counterexamples"]),
        positive_kb_before_primary=read_before,
        available=bool(b["active"]),
        loaded_before_primary=loaded,
        matched_loaded_method=applied,
        seconds=row["seconds"],
        tokens=row["tokens"],
        completions=sum(e["usage"]["completion_tokens"] for e in responses),
        wait_s=sum(e.get("transport_timing", {}).get("admission_wait_ms", 0) for e in responses)
        / 1000,
        request_s=sum(e.get("transport_timing", {}).get("request_ms", 0) for e in responses) / 1000,
        truncated=sum(e.get("finish_reason") == "length" for e in responses),
        malformed_calls=sum(
            bool((e.get("result_preview") or {}).get("malformed_args"))
            for e in events
            if e["event"] == "tool_result" and isinstance(e.get("result_preview"), dict)
        ),
        curator_attempts=len(reviews),
        curator_checked=sum(r["receipt"].get("status") == "checked" for r in reviews),
        curator_tokens=sum(r["receipt"].get("tokens") or 0 for r in reviews),
        curator_seconds=sum(r["seconds"] for r in reviews),
        rejected_sensitivity=sum(
            not r["passed"] and r["calculation"] != primary and task == "A" for r in reviews
        ),
        after_independent=row["after"]["independent"],
        corrected_observed=bool(
            steps and task != "A" and not checked["first_plan"] and checked["primary_plan"]
        ),
    )


def equivalence(inputs, task):
    """Count recipes the output alone cannot distinguish from the intended procedure."""
    spec = CASES[task]
    series = daily(inputs, task)
    dates = scalar_data(inputs, task)
    require(
        len(series) == len(dates)
        and all(abs(value - dates[day.date()]) < 1e-9 for day, value in series.items()),
        "independent input paths disagree",
    )
    expected = reference(dates, spec[-1], task == "D")
    matching = []
    for combo in product(*CHOICES.values()):
        params = dict(zip(CHOICES, combo, strict=True))
        if numbers_ok(estimate(series, spec[-1], params), expected):
            matching.append(params)
    return dict(spec=spec, days=len(dates), expected=expected, matching=matching)


def recount(output, inputs):
    lock = json.loads((output / "lock.json").read_text())
    require(
        lock == dict(files=protocol(), sequence=list(SEQUENCE), control=list(CONTROL)),
        "locked inputs",
    )
    records = [json.loads((output / n / "result.json").read_text()) for n in SEQUENCE + CONTROL]
    require(len({r["project"] for r in records}) == len(records), "project isolation")
    require(len({r["model"] for r in records}) == 1, "model drift")
    by_name = {r["name"]: r for r in records}
    for src, targets in (("A0", ["C1", "E1", "F1", "B1"]), ("B1", ["C2", "E2", "F2", "G3"])):
        for key in targets:
            require(
                by_name[src]["after"] == by_name[key]["before"], key + " inherited wrong evidence"
            )
    rows = {n: verify(output, inputs, n) for n in SEQUENCE + CONTROL}

    def total(keys):
        fields = (
            "passed",
            "positive_kb_before_primary",
            "kb_before_first",
            "any_method_loaded",
            "positive_retrieved",
            "same_primary_as_active",
            "loaded_before_primary",
            "matched_loaded_method",
            "actions",
            "tokens",
            "completions",
            "wait_s",
            "request_s",
            "truncated",
            "malformed_calls",
            "seconds",
            "curator_attempts",
            "curator_checked",
            "curator_tokens",
            "curator_seconds",
            "rejected_sensitivity",
            "corrected_observed",
        )
        return {"n": len(keys), **{f: sum(rows[n][f] for n in keys) for f in fields}}

    return dict(
        model=records[0]["model"],
        revisions=sorted({r["revision"] for r in records}),
        changed_runtime=[
            k for k in records[0]["runtime"] if len({r["runtime"][k] for r in records}) > 1
        ],
        paired={str(i): total([name + str(i) for name in "CEF"]) for i in range(3)},
        totals=total(list(rows)),
        numeric_equivalence={task: equivalence(inputs, task) for task in CASES},
        rows=rows,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--inputs", type=Path, required=True)
    a = p.parse_args()
    print(json.dumps(recount(a.output, a.inputs), indent=2, ensure_ascii=False))
