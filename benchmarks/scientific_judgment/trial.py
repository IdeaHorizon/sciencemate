"""Batched, paired ZJU experiment. Score only after all decisions of a wave are locked."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import math
import os
import tempfile
from hashlib import sha256
from pathlib import Path
from statistics import fmean

from benchmarks.autonomous_research.trial import save, setup
from benchmarks.daily_research.trial import workspace

TRACKS = {
    "hydro": ("hydrology", "scaled MAE", "ratio"),
    "fit": ("regression", "mean RMSE", "dB"),
    "extra": ("extra", "MAE", "km/s"),
}
SYSTEM = (
    "You are the experiment agent. Minimize expected held-out loss. Treat pilot results as "
    "limited empirical evidence. Account for differences between the pilot and target. "
    "Use one research_learning call, operation measure, choice {method: name}, probability "
    "between 0 and 1 that your method will attain the lowest loss. No other output. "
    "A historical candidate, when offered, is advisory. Positive gains mean lower loss, "
    "scaled by the mean of the two losses. No other projects' data are available."
)


def hashed(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def configure(home, track, mod, folder, case, metric, unit, *, show_contrasts=False):
    from core.checked_experiment import LossPanel, Study
    from core.scientific_judgment import Judgment
    from core.study_runtime import bind

    state = workspace(home, track + "-" + case["id"])
    study = Study(
        "cross-project-v1",
        track + " selection",
        dict(design=track + "-v1"),
        dict(method=mod.METHODS),
        case["lineage"],
        track + "-dual-v1",
        ["experiment"],
    )
    target = Judgment(
        track + "-pilot-v1", mod.BASELINE, metric, unit, case["context"], case["pilots"]
    )
    verified = {}

    async def measure(choice):
        return mod.holdout(folder, case["id"])

    async def reference():
        return mod.reference(folder, case["id"])

    def compare(choice, observed, expected):
        if (
            set(observed) != set(mod.METHODS)
            or observed.keys() != expected.keys()
            or any(
                not math.isclose(v, expected[m], rel_tol=1e-10, abs_tol=1e-10)
                for m, v in observed.items()
            )
        ):
            raise ValueError("independent calculation disagreed")
        verified.update(expected)
        return LossPanel(expected, metric, unit)

    bind(
        state,
        study,
        key="decision",
        measure=measure,
        reference=reference,
        compare=compare,
        comparative=True,
        judgment=target,
        show_contrasts=show_contrasts,
    )
    return state, verified


def pooled(history, case):
    """Diagnostic comparator. Exclude shared lineages, pool other contexts directly."""
    rows = [x["losses"] for x in history if x["lineage"] != case["lineage"]]
    return (
        dict(
            projects=len(rows),
            mean_relative_loss={
                k: fmean(row[k] / (fmean(row.values()) or 1.0) for row in rows) for k in rows[0]
            },
        )
        if rows
        else None
    )


async def ask(model, limiter, task, methods, calls, label, audit=None):
    from core.llm import LLMMessage

    messages = [LLMMessage("system", SYSTEM), LLMMessage("user", task)]
    schema = {
        "type": "function",
        "function": dict(
            name="research_learning",
            description="Freeze one measured choice.",
            parameters=dict(
                type="object",
                properties=dict(
                    operation=dict(type="string", enum=["measure"]),
                    choice=dict(
                        type="object",
                        properties=dict(method=dict(type="string", enum=methods)),
                        additionalProperties=False,
                        required=["method"],
                    ),
                    probability=dict(type="number", minimum=0, maximum=1),
                ),
                required=["operation", "choice", "probability"],
                additionalProperties=False,
            ),
        ),
    }
    budget = 4096
    for _ in range(2):
        async with limiter:
            answer = await model.chat(
                messages,
                tools=[schema],
                temperature=0,
                max_tokens=budget,
                timeout=110,
                max_retries=1,
                _no_cache=True,
            )
        log = dict(
            arm=label,
            model=answer.response_model,
            tokens=answer.usage.get("total_tokens"),
            finish=answer.finish_reason,
            prompt=hashed([SYSTEM, messages[-1].content, schema]),
            valid=False,
        )
        calls.append(log)
        print("response", label, answer.finish_reason, log["tokens"], flush=True)
        try:
            (call,) = answer.tool_calls
            assert call["function"]["name"] == "research_learning"
            args = json.loads(call["function"]["arguments"])
            assert (
                set(args) == {"operation", "choice", "probability"}
                and args["operation"] == "measure"
            )
            assert set(args["choice"]) == {"method"} and args["choice"]["method"] in methods
            assert type(args["probability"]) in (int, float) and 0 <= args["probability"] <= 1
        except (ValueError, TypeError, KeyError, AssertionError):
            if audit:
                save(audit, calls)
            if answer.finish_reason == "length":
                budget = 8192
            messages = [
                messages[0],
                LLMMessage("user", task + "\nRetry once using exactly the required tool schema."),
            ]
            continue
        log["valid"] = True
        if audit:
            save(audit, calls)
        return args
    return None


async def decide(job, case, mod, history, model, limiter, out, i):
    from core.tool_registry import execute

    state, _ = job
    reply = await execute("research_learning", state, operation="protocol")
    if reply["status"] != "success":
        raise ValueError("host protocol unavailable")
    protocol = reply["protocol"]
    local = dict(protocol["judgment"])
    transfer = local.pop("transfer")
    task = (
        mod.DESCRIPTION
        + "\n"
        + case["description"]
        + (
            "\nMake a quick judgment. The local mean-loss winner is already provided. "
            "Use the observed patterns directly, avoid redoing calculations."
            if getattr(mod, "__name__", "").endswith(".hydrology")
            else ""
        )
        + "\nLocal study: "
        + json.dumps(local, sort_keys=True)
    )
    row = dict(
        id=case["id"],
        lineage=case["lineage"],
        partition="test" if history else "source",
        protocol=protocol,
        task=task,
        calls=[],
        choices={},
        pooled=pooled(history, case),
    )
    choices = row["choices"]

    async def propose(name, text):
        return await ask(
            model,
            limiter,
            text,
            mod.METHODS,
            row["calls"],
            name,
            out / (case["id"] + ".calls.json"),
        )

    first = await propose("initial", task)
    if not first:
        raise RuntimeError("unresolved initial tool format")
    choices["initial"] = first
    if history:
        second = (
            task
            + "\nYour independent first estimate: "
            + json.dumps(first, sort_keys=True)
            + ("\nReconsider once. Keep or revise the estimate. Additional evidence: ")
        )
        packets = {"control": None, "pooled": row["pooled"]}
        if transfer["action"] != "abstain":
            packets["gated"] = transfer
        for arm in list(packets)[:: 1 if i % 2 == 0 else -1]:
            choice = await propose(arm, second + json.dumps(packets[arm], sort_keys=True))
            choices[arm] = choice or first  # fixed fallback on invalid revision
        if "gated" not in packets:
            # Identical evidence and decision budget: couple the random draws.
            choices["gated"] = choices["control"]
            row["coupled"] = True
    save(out / (case["id"] + ".locked.json"), row)
    print("locked", case["id"], len(row["calls"]), flush=True)
    return row


async def wave(home, mod, track, folder, cases, metric, unit, history, out, limiter):
    from core.llm import LLMClient
    from core.research_learning import Notebook
    from core.tool_registry import execute

    jobs = [configure(home, track, mod, folder, c, metric, unit) for c in cases]
    rows = await asyncio.gather(
        *(
            decide(job, case, mod, history, LLMClient(max_retries=1, timeout=110), limiter, out, i)
            for i, (job, case) in enumerate(zip(jobs, cases, strict=True))
        ),
        return_exceptions=True,
    )
    for row in rows:
        if isinstance(row, BaseException):
            raise row
    # This barrier includes every arm, not only the submitted action.
    label = "test" if history else "source"
    save(out / (label + "-lock.json"), [hashed(r) for r in rows])
    for row, (state, verified) in zip(rows, jobs, strict=True):
        picked = row["choices"]["gated" if history else "initial"]
        answer = await execute("research_learning", state, **picked)
        if answer["status"] != "success" or not verified:
            raise RuntimeError(
                "host failed: " + str(answer.get("reason", answer.get("error", "")))[:130]
            )
        book = Notebook(state)
        row.update(
            losses=verified,
            receipt=book.recent("judgment_result", 1)[0]["body"],
            stats=book.stats(),
        )
        assert row["stats"]["settled_forecasts"] == 1
        save(out / (row["id"] + ".json"), row)
    print("verified", label, len(rows), flush=True)
    return rows


async def run(root, out, track):
    out.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        setup(home)
        os.environ.update(HARNESS_DISABLE_SEMANTIC_DEDUP="1", LLM_STREAM="0")
        from core.bootstrap import bootstrap

        bootstrap()
        if os.environ["LLM_MODEL"] != "deepseek":
            raise RuntimeError("wrong model")
        module, metric, unit = TRACKS[track]
        mod = importlib.import_module("benchmarks.scientific_judgment." + module)
        folder = root / track
        cases = mod.cases(folder)
        assert len(cases) % 2 == 0 and len({c["id"] for c in cases}) == len(cases)
        n = len(cases) // 2
        paths = [
            Path(__file__),
            Path(mod.__file__),
            Path(__file__).with_name("PROTOCOL.md"),
            Path("shared/tools/library/research_learning.py"),
            *[
                Path("core", m + ".py")
                for m in (
                    "autonomous_learning",
                    "checked_experiment",
                    "method_comparisons",
                    "scientific_judgment",
                    "study_runtime",
                    "research_learning",
                )
            ],
        ]
        save(
            out / "protocol.json",
            dict(
                model="deepseek",
                track=track,
                cases=hashed(cases),
                order=[c["id"] for c in cases],
                n_source=n,
                system=SYSTEM,
                hashes={p.name: sha256(p.read_bytes()).hexdigest() for p in paths},
            ),
        )
        limiter = asyncio.Semaphore(2)
        history = await wave(home, mod, track, folder, cases[:n], metric, unit, [], out, limiter)
        await wave(home, mod, track, folder, cases[n:], metric, unit, history, out, limiter)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("track", choices=TRACKS)
    opts = parser.parse_args()
    asyncio.run(run(opts.root, opts.out, opts.track))
