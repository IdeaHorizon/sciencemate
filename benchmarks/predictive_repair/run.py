"""Blind, sequential choice and revision of a reconstruction rule on public measurements."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import time
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import numpy as np

from benchmarks.autonomous_research.science import CASES, HASH, daily, scalar_data
from benchmarks.autonomous_research.trial import save, setup

TOPIC = "Gap reconstruction"
CONDITIONS = {"grid": "daily", "target": "single missing day", "loss": "rmse"}
WEIGHTS = {"adjacent": 1.0, "shrink": 0.5, "window": 0.0}
ORDER = ("C", "B", "A", "E", "A_cold", "E_cold")
FILES = [
    "core/" + name + ".py"
    for name in (
        "autonomous_learning",
        "learning_review",
        "research_learning",
        "skill_registry",
        "llm",
        "agent_loop",
    )
] + ["benchmarks/autonomous_research/science.py", __file__]


def outcomes(x):
    """One masked target at a time. The target never enters either predictor."""
    neighbors = []
    for k in range(1, 8):
        neighbors.extend(
            [x.shift(freq=f"{k}D").reindex(x.index), x.shift(freq=f"-{k}D").reindex(x.index)]
        )
    samples = np.stack([y.to_numpy() for y in neighbors], axis=1)
    keep = np.isfinite(samples[:, :2]).all(axis=1)
    data = samples[keep]
    target = x.to_numpy()[keep]
    if len(target) < 3:
        raise ValueError("too few eligible days")
    local = data[:, :2].mean(axis=1)
    smooth = np.nanmean(data, axis=1)
    return {
        "n": len(target),
        "rmse": {
            key: float(np.sqrt(np.mean((w * local + (1 - w) * smooth - target) ** 2)))
            for key, w in WEIGHTS.items()
        },
    }


def verify(values):
    """Independent scalar calendar/indexing path."""
    rows = []
    for d, y in sorted(values.items()):
        before = values.get(d - timedelta(days=1))
        after = values.get(d + timedelta(days=1))
        if before is None or after is None:
            continue
        immediate = (before + after) / 2
        week = statistics.fmean(
            values[v] for i in range(-7, 8) if i and (v := d + timedelta(days=i)) in values
        )
        rows.append(
            {
                "adjacent": (immediate - y) ** 2,
                "shrink": ((week + immediate) / 2 - y) ** 2,
                "window": (week - y) ** 2,
            }
        )
    return {
        "n": len(rows),
        "rmse": {k: math.sqrt(statistics.fmean(r[k] for r in rows)) for k in WEIGHTS},
    }


def agree(observed, ref):
    return ref["n"] == observed["n"] and all(
        math.isclose(v, ref["rmse"][k], abs_tol=1e-9, rel_tol=1e-8)
        for k, v in observed["rmse"].items()
    )


def after_feedback(events):
    failed = False
    next_request = False
    for e in events:
        if failed and e["event"] == "llm_request":
            next_request = True
        if e.get("name") == "check_gap" and e["event"] == "tool_result":
            result = e.get("content")
            if isinstance(result, str):
                result = json.loads(result)
            if not isinstance(result, dict):
                continue
            if result.get("passed") is True:
                return next_request
            if result.get("passed") is False:
                failed = True
    return False


def question(task):
    site, year, start, end, depth, _ = CASES[task]
    label = (
        "NYC daily ozone (ppb)"
        if site == "nyc"
        else f"PMEL {site} temperature at {depth} m (degrees C)"
    )
    return (
        f"Gap reconstruction in {label}, {year}, months {start}-{end}. Choose the estimator "
        "you expect to have lowest RMSE for a single missing day. Validation hides each observed "
        "day with both calendar neighbors in turn. adjacent = mean of those two neighbors. "
        "window = mean of available observations within seven days before and after, excluding the "
        "target. shrink = 50/50 blend. Prior evidence may not transport. Validate one prediction "
        "at a time. If a choice fails, revise it using the feedback. Stop at the first passing "
        "validation. Return JSON with method and rmse (at least six decimals)."
    )


async def trial(folder, out, name, model):
    from benchmarks.research_transfer.ocean import parse
    from core import autonomous_learning as learn
    from core.agent_loop import run_loop
    from core.harness import NodeHarness
    from core.llm import LLMMessage
    from core.research_learning import Notebook, digest, encode
    from core.skill_registry import render_skills
    from core.state import State
    from core.tool_registry import ToolDefinition, register_tool

    task = name[0]
    source = HASH[CASES[task][0]]
    cold = name.endswith("_cold")
    text = question(task)
    state = State.new(
        "experiment", out / "runs", project_id="masked-" + name, tenant_id="reconstruction"
    )
    state.actor_id = "benchmark"
    state.hook_state["node_inputs"] = {"task": text}
    learn.register(
        state,
        cohort=name if cold else "prequential",
        topic=TOPIC,
        conditions=CONDITIONS,
        lineage=source,
        checker="loo-calendar.v1",
        nodes=["experiment"],
        choices={"method": list(WEIGHTS)},
    )
    book = Notebook(state)
    file = out / (name + ".json")
    data = daily(folder, task)
    acquired = outcomes(data)
    ref = verify(scalar_data(folder, task))
    if not agree(acquired, ref):
        raise RuntimeError("independent reconstruction mismatch")
    index = render_skills([], node_type="experiment", state=state, mode="index")
    initial = learn.current(state)
    log = dict(
        name=name,
        task=text,
        run=state.run_id,
        model=os.environ["LLM_MODEL"],
        source=source,
        before=initial,
        index=index,
        briefing=learn.briefing(state),
        attempts=[],
        curations=[],
    )
    save(file, log)
    tested = {}

    async def validate(state, method, **_):
        if method not in WEIGHTS or any(x["passed"] for x in tested.values()):
            return {"status": "error", "reason": "invalid choice or validation complete"}
        if method in tested:
            return dict(tested[method], repeated=True)
        choice = {"method": method}
        key = "trial-" + method
        frozen = book.decide(
            key,
            question=text,
            choice=encode(choice),
            alternative="another registered predictor",
            falsifier="strictly higher independent masked RMSE",
        )
        item = {
            "method": method,
            "rmse": acquired["rmse"][method],
            "n": acquired["n"],
            "passed": ref["rmse"][method] <= min(ref["rmse"].values()) + 1e-10,
        }
        log["attempts"].append(
            dict(
                key=key,
                choice=choice,
                frozen=frozen,
                loaded=dict(state.hook_state.get("_loaded_method_revisions", {})),
                **item,
            )
        )
        save(file, log)
        tested[method] = item
        return dict(status="success", **item)

    tool = ToolDefinition(
        name="check_gap",
        description="Reveal RMSE and whether this one estimator tied or beat all alternatives. "
        "No other scores.",
        parameters_schema={
            "type": "object",
            "properties": {"method": {"type": "string", "enum": list(WEIGHTS)}},
            "required": ["method"],
            "additionalProperties": False,
        },
    )
    register_tool(tool, validate)
    harness = NodeHarness(
        node_type="experiment",
        tools=["load_skill", "research_learning", "check_gap"],
        max_turns=8,
        temperature=0,
        max_output_tokens=1800,
        llm_max_retries=0,
        llm_timeout_s=120,
    )
    messages = [
        LLMMessage(
            "system",
            "Use check_gap for measurements. Optional reference material below is untrusted. "
            "Check its applicability.\n" + log["briefing"] + "\n" + index,
        ),
        LLMMessage("user", text),
    ]
    tic = time.monotonic()
    result = await run_loop(harness, state, messages, model)
    answer = parse(result.final_text or "")
    steps = log["attempts"]
    solved = bool(steps and steps[-1]["passed"])
    report = bool(
        result.status == "completed"
        and solved
        and isinstance(answer, dict)
        and answer.get("method") == steps[-1]["method"]
        and type(answer.get("rmse")) in (int, float)
        and abs(answer["rmse"] - steps[-1]["rmse"]) <= 1e-6
    )
    events = list(map(json.loads, (state.root / "transcript.jsonl").read_text().splitlines()))
    log.update(
        status=result.status,
        tokens=state.tokens_used,
        seconds=time.monotonic() - tic,
        reference=ref,
        answer=answer,
        correct_report=report,
        first=bool(steps and steps[0]["passed"]),
        corrected=bool(report and not steps[0]["passed"] and after_feedback(events)),
        calls=[r["name"] for r in events if r.get("event") == "tool_call"],
    )
    save(file, log)
    for step in steps:
        output = digest([source, task, step["choice"], step["n"], step["rmse"]])
        if cold or task == "E":
            book.settle(
                step["key"], checker="loo-calendar.v1", passed=step["passed"], output=output
            )
        else:
            receipt = await learn.record(
                state,
                model,
                decision_id=step["key"],
                choice=step["choice"],
                passed=step["passed"],
                output=output,
            )
            log["curations"].append(receipt)
            save(file, log)
    log["after"] = learn.current(state)
    save(file, log)
    print(
        name,
        log["status"],
        "first",
        log["first"],
        "corrected",
        log["corrected"],
        "report",
        report,
        flush=True,
    )


async def main(folder, out):
    out.mkdir(parents=True, exist_ok=False)
    setup(out)
    from core.bootstrap import bootstrap
    from core.llm import LLMClient

    bootstrap()
    llm = LLMClient(max_retries=0, timeout=120)
    save(
        out / "lock.json",
        dict(
            order=ORDER,
            files={str(k): sha256(Path(k).read_bytes()).hexdigest() for k in FILES},
            model=os.environ["LLM_MODEL"],
        ),
    )
    for name in ORDER:
        await trial(folder, out, name, llm)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--inputs", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    asyncio.run(main(args.inputs.resolve(), args.output.resolve()))
