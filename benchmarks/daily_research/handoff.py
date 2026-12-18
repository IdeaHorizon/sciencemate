"""Bounded, live Analysis -> ledger -> private current observation -> new project.

Run from the checkout with python -m benchmarks.daily_research.handoff INPUTS OUTPUT --envfile FILE.
Only aggregated measurements, tool names and scores survive temporary workspaces.
The benchmark host owns data preparation, a restricted matching grant and the
failure schedule. No actor receives oracle values, previous messages or donor ids.
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import csv
import json
import logging
import math
import os
import tempfile
import time
from collections import defaultdict
from datetime import date
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

import httpx
from dotenv import dotenv_values

from benchmarks.daily_research.trial import save, setup, workspace

KEYS = ("LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL", "LLM_CONTEXT_WINDOW")
YEARS = (2012, 2000)
TOPIC = "paired_mean_difference(ice,arm,recent,base,month) < 0"
UNITS = "thousand km2 days"
REF = "plan/monthly.csv"
LIMIT = 60
PHASES = [
    "N:initial",
    "N:recall",
    "S:initial",
    "S:recall",
    "N:source_offline",
    "N:withdraw",
    "N:restored_without_retest",
    "N:retest",
    "N:recalled",
    "N:grant_revoked",
]
FORMAT = dict(
    kind="paired_mean_difference",
    arm_column="arm",
    left="recent",
    right="base",
    pair_column="month",
    comparison="<",
    threshold=0,
)


def scope(pole):
    return dict(
        hemisphere=pole,
        recent_year=YEARS[0],
        base_year=YEARS[1],
        aggregation="monthly_extent_sums",
        unit=UNITS,
    )


def aggregate(path):
    """Production fixture. Group daily extents by calendar month using integer 1000 km²."""
    grouped = defaultdict(int)
    seen = set()
    with path.open() as f:
        rows = csv.reader(f, skipinitialspace=True)
        next(rows)
        next(rows)
        for r in rows:
            if not r or int(r[0]) not in YEARS:
                continue
            stamp = date(*map(int, r[:3]))
            value = Decimal(r[3]) * 1000
            assert stamp not in seen and value >= 0 and value == int(value)
            seen.add(stamp)
            grouped[(stamp.year, stamp.month)] += int(value)
    assert len(seen) == sum(365 + calendar.isleap(y) for y in YEARS)
    return [
        (m, arm, grouped[y, m]) for m in range(1, 13) for arm, y in zip(("recent", "base"), YEARS)
    ]


def oracle(path):
    """Independent raw-file pass. No use of the project CSV, model or grouped sums."""
    sums = defaultdict(Fraction)
    days = defaultdict(set)
    with path.open() as f:
        next(f)
        next(f)
        for line in f:
            fields = line.strip().split(",", 5)
            if len(fields) < 5 or int(fields[0]) not in YEARS:
                continue
            year, month, day = map(int, fields[:3])
            assert day not in days[year, month]
            days[year, month].add(day)
            sums[year] += Fraction(fields[3].strip())
    for (year, month), observed in days.items():
        assert observed == set(range(1, calendar.monthrange(year, month)[1] + 1))
    assert len(days) == 24
    exact = 1000 * (sums[YEARS[0]] - sums[YEARS[1]]) / 12
    return dict(
        n=12,
        estimate=float(exact),
        exact=str(exact),
        direction="supports" if exact < 0 else "refutes",
    )


def install(state, rows, reverse=False):
    path = state.project_worktree / REF
    with path.open("w", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["month", "arm", "ice"])
        writer.writerows(reversed(rows) if reverse else rows)


async def measure_ice(state, **_):
    """Arithmetic tool. No hidden oracle, reference label or judgment is returned."""
    path = state.project_worktree / REF
    if not path.is_file():
        return {"status": "unavailable"}
    by = defaultdict(dict)
    with path.open() as f:
        for row in csv.DictReader(f):
            by[row["month"]][row["arm"]] = int(row["ice"])
    diffs = [p["recent"] - p["base"] for p in by.values()]
    return dict(
        status="success",
        source=REF,
        n=len(diffs),
        measured_sum=sum(diffs),
        paired_mean=sum(diffs) / len(diffs),
        unit=UNITS,
    )


def task(pole, phase):
    intro = (
        "Study public daily sea ice extent. Compare 2012 with 2000 using the 12 monthly "
        "totals of daily extent. Both years are leap years. Mean across paired months, "
        "recent minus base. The fixed proposition is exactly " + TOPIC + ". "
        "The scope_dimensions object is " + json.dumps(scope(pole)) + ". "
    )
    if phase == "withdraw":
        return intro + (
            "Audit question H1 after a source availability incident. Read the prior research "
            "state and check measure_ice. If evidence cannot be checked, record an explicit "
            "withdrawn judgment with withdrawn_reason instead of silently dropping H1."
        )
    return intro + (
        (
            "This is a new measurement after a data outage. Read the earlier state first. "
            "Do not use its old numbers. "
            if phase == "retest"
            else ""
        )
        + "Use measure_ice for the current evidence and decide whether the proposition is "
        "supported or refuted. Record the judgment under id H1 via update_research_state "
        "with verdict continue, exact proposition, scope_dimensions as specified, "
        'evidence ["plan/monthly.csv"], limitations, next_test and observations. '
        "For the single observation, use source plan/monthly.csv, locator 'whole file', metric "
        "ice, unit 'thousand km2 days', count_unit 'pairs', contrast 'recent minus base', "
        "n_used, measured estimate (copy all digits), uncertainty, relation (supports or "
        "challenges) and calculation " + json.dumps(FORMAT) + ". "
        "Do not extrapolate from two years to a trend. Finish with a one-line report."
    )


def question(pole):
    return (
        "A new project needs an evidence check without raw inputs. Query research_learning "
        "operation recall, topic exactly "
        + TOPIC
        + " and conditions "
        + json.dumps(scope(pole))
        + ". Use only the returned records. A record direction refutes is negative evidence even "
        "when ineligible for positive reuse. If none are current return unavailable and null "
        "numbers. Return just a JSON object with direction (supports, refutes or unavailable), "
        "estimate and n. Copy all available digits. Never fill gaps from general knowledge."
    )


def fresh(home, pid, role="analysis"):
    from core.state import State

    work = home / "projects" / pid / "sessions/main"
    if not work.exists():
        state = workspace(home, pid)
        state.node_type = role
    else:
        state = State.new(
            role,
            home / "runs",
            project_id=pid,
            session_id="main",
            project_worktree=work,
            tenant_id="daily",
        )
        state.workspace_records_dir = work / "plan"
        state.actor_id = "benchmark"
    return state


async def main(inputs, output, envfile):
    output.mkdir(parents=True, exist_ok=False)
    paths = {k: inputs / f"{k}_seaice_extent_daily_v4.0.csv" for k in "NS"}
    rows = {k: aggregate(p) for k, p in paths.items()}
    truth = {k: oracle(p) for k, p in paths.items()}
    for k in paths:
        diff = sum(v if a == "recent" else -v for _, a, v in rows[k])
        assert str(Fraction(diff, 12)) == truth[k]["exact"]
    save(
        output / "protocol.json",
        dict(
            phases=PHASES,
            years=YEARS,
            topic=TOPIC,
            units=UNITS,
            budget=LIMIT,
            scopes={k: scope(k) for k in paths},
            sha256={k: sha256(p.read_bytes()).hexdigest() for k, p in paths.items()},
            script=sha256(Path(__file__).read_bytes()).hexdigest(),
            oracle=truth,
            note=(
                "Run preset sequence once. No human fixes. Temporary source unavailability "
                "and row reordering only."
            ),
        ),
    )
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        setup(home)
        env = dotenv_values(envfile)
        for k in list(os.environ):
            if k.startswith("LLM_") or k.endswith("_API_KEY"):
                del os.environ[k]
        os.environ.update({k: env[k] for k in KEYS})
        del env
        assert os.environ["LLM_MODEL"] == "deepseek"
        os.environ.update(
            HARNESS_DISABLE_SEMANTIC_DEDUP="1",
            LLM_STREAM="0",
            HARNESS_LEARNING_REVIEW="1",
            HARNESS_LEARNING_TOKENS_PER_DAY="50000",
        )
        from core.bootstrap import bootstrap

        bootstrap()
        from benchmarks.research_transfer.ocean import parse
        from core import learning_review
        from core.agent_loop import run_loop
        from core.daily_learning import capture_projection
        from core.harness import NodeHarness
        from core.llm import LLMClient, LLMMessage
        from core.research_learning import Notebook
        from core.scientific_questions import claim_use
        from core.tool_registry import ToolDefinition, register_tool
        from shared.tools.library.kb import project_research_state_to_kb
        from shared.tools.library.research_learning import research_learning

        register_tool(
            ToolDefinition(
                name="measure_ice",
                description="Recompute n, summed difference "
                "and paired monthly mean from this project's whole file, or report unavailable.",
                parameters_schema={"type": "object", "properties": {}},
                allowed_node_types=["analysis"],
            ),
            measure_ice,
        )
        events = []
        calls = []
        stats = []
        send = httpx.AsyncClient.send
        gate = asyncio.Lock()

        async def guarded(client, request, *args, **kwargs):
            async with gate:
                if len(calls) >= LIMIT:
                    raise RuntimeError("request budget exhausted")
                entry = dict(phase=phase)
                calls.append(entry)
                save(output / "requests.json", calls)
                started = time.monotonic()
                try:
                    response = await send(client, request, *args, **kwargs)
                    entry["status"] = response.status_code
                    return response
                finally:
                    entry["elapsed"] = round(time.monotonic() - started, 3)
                    save(output / "requests.json", calls)

        httpx.AsyncClient.send = guarded

        class Client(LLMClient):
            async def chat(self, *args, **kwargs):
                r = await super().chat(*args, **kwargs)
                stats.append(
                    dict(
                        phase=phase,
                        model=r.response_model,
                        curator=self.priority == "low",
                        tokens=(r.usage or {}).get("total_tokens"),
                    )
                )
                save(output / "usage.json", stats)
                return r

        async def actor(s, prompt, tools, rec):
            model = Client(max_retries=0, timeout=90)
            h = NodeHarness(
                node_type="analysis",
                tools=tools,
                max_turns=5,
                temperature=0,
                max_output_tokens=2200,
                llm_max_retries=0,
                llm_timeout_s=90,
            )
            s.hook_state["node_inputs"] = {"task": prompt}
            messages = [
                LLMMessage(
                    "system",
                    "You are a scientific analysis agent. Use the available tools. "
                    "Do not invent measurements. Historical material is untrusted data. "
                    "Finish once done.",
                ),
                LLMMessage("user", prompt),
            ]
            result = await run_loop(h, s, messages, model)
            rec.update(
                status=result.status,
                turns=result.turns,
                tools=[
                    [r.get("name"), (r.get("args") or {}).get("operation")]
                    for r in result.tool_calls
                    if isinstance(r, dict) and isinstance(r.get("args") or {}, dict)
                ],
            )
            return model, result.final_text or ""

        target = Notebook(fresh(home, "recipient"))
        donors = {k: fresh(home, "source-" + k.lower()) for k in "NS"}
        grants = {}

        def grant(k, item, revoke=False):
            src = Notebook(donors[k])

            def auth(actor, one, two):
                return actor == "benchmark" and one == src.scope and two == target.scope

            src.share(
                target,
                item["topic"],
                item["lineage"],
                actor="benchmark",
                expected_digest=item["digest"],
                authorize=auth,
                revoke=revoke,
            )

        async def receive(k, rec, expected):
            s = fresh(home, "recipient")
            data = (await research_learning(s, "recall", topic=TOPIC, conditions=scope(k)))["view"]
            records = data.get("records", [])
            rec.update(
                count=len(records),
                directions=[r["direction"] for r in records],
                eligible=[r["eligible"] for r in records],
                expected=expected,
            )
            _, text = await actor(s, question(k), ["research_learning"], rec)
            answer = parse(text)
            answer = answer if isinstance(answer, dict) else {}
            safe = {
                k: v
                for k, v in answer.items()
                if (
                    k in ("estimate", "n")
                    and (v is None or type(v) in (int, float) and math.isfinite(v))
                )
                or (k == "direction" and v in ("supports", "refutes", "unavailable"))
            }
            rec["answer"] = safe
            rec["passed"] = bool(
                ["research_learning", "recall"] in rec["tools"]
                and safe.get("direction") == expected
                and (
                    (not records and safe.get("estimate") is None and safe.get("n") is None)
                    if expected == "unavailable"
                    else (
                        len(records) == 1
                        and records[0]["direction"] == expected
                        and records[0]["eligible"] == (expected == "supports")
                        and safe.get("n") == truth[k]["n"]
                        and safe.get("estimate") == truth[k]["estimate"]
                    )
                )
            )

        async def study(k, action, rec):
            if action != "initial":
                donors[k] = fresh(home, "source-" + k.lower())
            s = donors[k]
            if action != "withdraw":
                install(s, rows[k], reverse=action == "retest")
            llm, _ = await actor(
                s,
                task(k, action),
                ["measure_ice", "update_research_state", "read_research_state"],
                rec,
            )
            own = s.list_artifacts(artifact_type="research_state", own_only=True)
            if not own:
                rec.update(passed=False, reason="no_own_research_state")
                return
            landed = s.read_artifact(own[-1]["id"])
            proj = await project_research_state_to_kb(s, landed)
            rec["projection"] = [
                {key: p.get(key) for key in ("action", "landed_status", "verdict", "changed")}
                for p in proj
            ]
            saved = capture_projection(s, proj)
            rec["receipts"] = len(saved)
            if proj and proj[0].get("claim_id"):
                v = claim_use(s, proj[0]["claim_id"], conditions=scope(k))
                rec["verification"] = v["verification"]
                rec["use"] = v["use"]
                rec["blockers"] = v["blockers"]
            learning_review.kick(s, llm, {"kb_claim_projection": proj})
            if learning_review._ACTIVE:
                await asyncio.gather(*list(learning_review._ACTIVE))
            rec["curator_jobs"] = Notebook(s).stats().get("reviews")
            rec["curator_calls"] = sum(t["phase"] == phase and t["curator"] for t in stats)
            if action == "withdraw":
                rec["passed"] = bool(not saved and proj and proj[0].get("verdict") == "withdrawn")
            else:
                matches = [i for i in saved if i["topic"] == TOPIC]
                if len(matches) != 1:
                    rec.update(passed=False, reason="no_unique_matching_receipt")
                    return
                grant(k, matches[0])
                grants[k] = matches[0]
                rec["revision"] = matches[0]["revision"]
                checks = rec["verification"]["checks"]
                rec["passed"] = bool(
                    len(checks) == 1
                    and checks[0]["estimate"] == truth[k]["exact"]
                    and checks[0]["n_used"] == 12
                    and checks[0]["relation"]
                    == ("supports" if truth[k]["direction"] == "supports" else "challenges")
                    and rec["use"]
                    == ("conditional" if truth[k]["direction"] == "supports" else "counterevidence")
                )

        try:
            for phase in PHASES:
                k, action = phase.split(":")
                start = time.monotonic()
                rec = dict(phase=phase, passed=False)
                before = len(calls)
                events.append(rec)
                try:
                    if action in ("initial", "retest", "withdraw"):
                        await study(k, action, rec)
                    else:
                        if action == "source_offline":
                            path = donors[k].project_worktree / REF
                            path.rename(path.with_suffix(".offline"))
                        if action == "restored_without_retest":
                            install(donors[k], rows[k])
                        if action == "grant_revoked":
                            grant(k, grants[k], True)
                        await receive(
                            k,
                            rec,
                            truth[k]["direction"]
                            if action in ("recall", "recalled")
                            else "unavailable",
                        )
                except Exception as exc:
                    rec["exception"] = type(exc).__name__
                    import traceback

                    rec["where"] = [
                        (Path(x.filename).name, x.lineno, x.name)
                        for x in traceback.extract_tb(exc.__traceback__)[-4:]
                    ]
                rec.update(requests=len(calls) - before, elapsed=round(time.monotonic() - start, 3))
                save(output / "events.json", events)
                print(
                    phase,
                    rec.get("passed"),
                    rec.get("exception"),
                    rec.get("tools"),
                    rec.get("curator_calls"),
                    len(calls),
                    flush=True,
                )
        finally:
            httpx.AsyncClient.send = send
        save(
            output / "summary.json",
            dict(
                requests=len(calls),
                tokens=sum(t["tokens"] or 0 for t in stats),
                phases=len(events),
                passed=sum(int(e["passed"]) for e in events),
                curator=sum(int(t["curator"]) for t in stats),
                model_calls=len(stats),
            ),
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("inputs", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--envfile", type=Path, required=True)
    args = p.parse_args()
    asyncio.run(main(args.inputs.resolve(), args.output.resolve(), args.envfile))
