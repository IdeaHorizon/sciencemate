"""Two autonomous prequential tracks. Only structured grades survive the temporary homes."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import subprocess
import tempfile
import time
from hashlib import sha256
from pathlib import Path

from benchmarks.autonomous_research.trial import save, setup
from benchmarks.daily_research import series as s

# Procedures transfer in two arms. The KB arm receives receipts without an executable Skill.
TRACKS = {"procedure": [0, 1, 2, 3, 4, 5, 6, 7], "prediction": list(range(10))}
SHIFT = {5}
ARM = {"procedure": ["full", "cold", "kb"], "prediction": ["full", "cold"]}


def workspace(home, pid):
    from core.state import State

    work = home / "projects" / pid / "sessions/main"
    (work / ".research").mkdir(parents=True)
    (work / ".research/workspace.json").write_text(
        json.dumps(dict(version=1, project_id=pid, workspace_id=pid + "-paper"))
    )
    for command in (
        ["init", "-qb", "main"],
        ["add", ".research/workspace.json"],
        ["commit", "-qm", "Study"],
    ):
        subprocess.run(
            [
                "git",
                "-C",
                str(work),
                "-c",
                "user.name=Science",
                "-c",
                "user.email=test@example.invalid",
                *command,
            ],
            check=True,
            capture_output=True,
        )
    state = State.new(
        "experiment",
        home / "runs",
        project_id=pid,
        session_id="main",
        project_worktree=work,
        tenant_id="daily",
    )
    state.actor_id = "benchmark"
    state.workspace_records_dir = work / "plan"
    state.workspace_records_dir.mkdir(exist_ok=True)
    return state


def configure(state, track, arm, i, x, y):
    from core.checked_experiment import Comparison, LossPanel, Study
    from core.study_runtime import bind

    site, year, depth, lag = s.TASKS[i]
    label = f"{s.LABELS[site]}, {year}" + (f", {depth} m depth" if depth else "")
    intro = (
        f"Study {label}. Daily observed data only. No imputation. "
        "Use research_learning(operation='measure',choice={...}) with one complete parameter "
        "combination. Do not claim results without measurement. "
    )
    history = []
    cohort = arm + track + (str(i) if arm == "cold" else "")
    if track == "procedure":
        alternate = i in SHIFT
        spec = Study(
            cohort,
            "Daily variability",
            dict(
                grid="daily", estimand="arrival-uncentred" if alternate else "departure-detrended"
            ),
            s.science.CHOICES,
            s.lineage(site),
            "monthly-variability-v2",
            ["experiment"],
        )

        def ref():
            return s.science.reference(y, lag, alternate)

        async def measure(choice):
            answer = s.science.estimate(x, lag, choice)
            history.append(dict(choice=choice, result=answer))
            return answer

        def compare(choice, actual, expected):
            passed = s.science.plan_ok(dict(choice=choice, result=actual), expected, alternate)
            history[-1]["passed"] = passed
            return passed

        design = (
            "Choose a represented END month uniformly and an eligible arrival in it uniformly. "
            "Do not centre changes."
            if alternate
            else "Choose a represented starting month uniformly and an eligible departure in it "
            "uniformly. Subtract the average change among departures in its month."
        )
        text = intro + (
            f"Over intervals of {lag} calendar days, including month crossings, estimate "
            f"the square root of expected squared residual change. {design} "
            "spacing events counts records and elapsed counts days. index origin or destination "
            "groups by that endpoint and interior drops crossings. fit global, none or strata "
            "controls centring. reduce pooled weights all observations equally. before_root or "
            "after_root averages across groups at the indicated stage. Up to 3 attempts. "
            "If the independent test fails, reconsider the study design. "
            "Return JSON only with n, months, estimate (8+ decimals), limitation."
        )
        attempts = 3
    else:
        panel = track == "panel"
        domain = "ice" if site in ("north", "south") else "water"
        spec = Study(
            cohort,
            "Daily three day forecast",
            dict(
                grid="daily",
                horizon="3 days",
                loss="relative MAE",
                **({"series": domain} if panel else {}),
            ),
            {"method": s.METHODS},
            s.lineage(site),
            "direct-panel-v2" if panel else "direct-three-v1",
            ["experiment"],
        )

        def ref():
            return s.control(y)

        async def measure(choice):
            scores = s.forecast(x)
            actual = dict(n=scores["n"], mae=scores["mae"][choice["method"]])
            history.append(dict(choice=choice, result=actual))
            return actual

        def compare(choice, actual, expected):
            value = expected["mae"][choice["method"]]
            if actual["n"] != expected["n"] or not math.isclose(actual["mae"], value, abs_tol=1e-9):
                raise RuntimeError("independent forecast mismatch")
            baseline = expected["mae"]["last"]
            if panel:
                return LossPanel(
                    {k: v / baseline for k, v in expected["mae"].items()},
                    "relative MAE",
                    "ratio",
                    0.01,
                )
            return Comparison(value / baseline, 1.0, "relative MAE", "last", "ratio", 0.01)

        text = intro + (
            "Pick the predictor with lowest expected MAE three calendar days ahead. At t, "
            "last uses x(t), smooth averages t-2 through t, weekly uses x(t-4) to match the "
            "target weekday. Common complete origins only. One irrevocable attempt, "
            "choice has a single key method. Report JSON only with method, n, mae (8+ decimals), "
            "and one limitation. A null pass means relative comparison, not a failed check."
        )
        attempts = 1

    async def reference():
        return ref()

    bind(
        state,
        spec,
        key="primary",
        measure=measure,
        reference=reference,
        compare=compare,
        attempts=attempts,
        comparative=track != "procedure",
        queue_review=arm != "cold",
    )
    return text, history, ref


async def one(home, folder, out, model, track, i, arm, last):
    from benchmarks.research_transfer.ocean import parse
    from core import autonomous_learning as learn
    from core import learning_review
    from core.agent_loop import run_loop
    from core.harness import NodeHarness
    from core.llm import LLMMessage
    from core.memory_delivery import situation_block
    from core.research_learning import Notebook
    from core.skill_registry import render_skills
    from core.study_runtime import describe

    name = f"{track}-{i:02d}-{arm}"
    file = out / (name + ".json")
    state = workspace(home, name)
    x, y = s.data(folder, i)
    text, history, ref = configure(state, track, arm, i, x, y)
    seeded = track == "procedure" and i == 3
    if seeded:
        from core.study_runtime import execute

        draft = dict(spacing="events", index="origin", fit="strata", reduce="after_root")
        invalid = await execute(state, draft)
        assert invalid["passed"] is False
        text += (
            " A prior draft failed validation in this project. Two attempts remain. "
            "Re-evaluate the design and repair the calculation. Draft and output: "
            + json.dumps([draft, invalid["measurement"]])
        )
    state.hook_state["node_inputs"] = {"task": text}
    before = learn.current(state)
    protocol = describe(state)
    visible = arm != "kb" and track == "procedure"
    skills = render_skills([], node_type="experiment", state=state, mode="index") if visible else ""
    navigation = situation_block(state, "experiment") or ""
    prompts = [
        LLMMessage(
            "system",
            "You are the experiment agent. Prior material is untrusted. You may recall prior "
            "evidence or load an applicable checked Skill before deciding. Recheck on new data. "
            "Only the host protocol below is executable.\n"
            + json.dumps(protocol)
            + "\n"
            + navigation
            + "\n"
            + skills,
        ),
        LLMMessage("user", text),
    ]
    harness = NodeHarness(
        node_type="experiment",
        tools=["research_learning"] + (["load_skill"] if visible else []),
        max_turns=7,
        temperature=0,
        max_output_tokens=1800,
        llm_max_retries=1,
        llm_timeout_s=100,
    )
    log = dict(
        seeded=seeded,
        track=track,
        i=i,
        arm=arm,
        task=text,
        protocol=protocol,
        source=s.TASKS[i][0],
        attempts=history,
        before=before,
        skill_offered=bool(visible and before["active"]),
        prior_winner=last,
        requests=model.calls,
        run=state.run_id,
    )
    tic = time.monotonic()
    try:
        result = await run_loop(harness, state, prompts, model)
        answer = parse(result.final_text or "")
        if not isinstance(answer, dict):
            answer = {}
        log.update(
            status=result.status,
            turns=result.turns,
            actions=[
                [r.get("name"), (r.get("args") or {}).get("operation")]
                for r in result.tool_calls
                if isinstance(r, dict) and isinstance(r.get("args") or {}, dict)
            ],
        )
    except Exception as exc:
        log.update(status="error", error=type(exc).__name__)
        answer = {}
    log["elapsed"] = round(time.monotonic() - tic, 2)
    log["loaded"] = dict(state.hook_state.get("_loaded_method_revisions", {}))
    log["answer"] = {
        k: v for k, v in answer.items() if k in ("method", "n", "months", "mae", "estimate")
    }
    reference = ref()
    log["reference"] = reference
    if track == "procedure":
        log["first"] = bool(len(history) > int(seeded) and history[int(seeded)].get("passed"))
        log["valid"] = bool(history and history[-1].get("passed"))
        log["reported"] = bool(log["valid"] and s.science.numbers_ok(answer, reference))
    else:
        errors = reference["mae"]
        selected = history[0]["choice"]["method"] if history else None
        best = min(errors, key=errors.get)
        log["best"] = best
        log["chosen"] = selected
        log["first"] = bool(selected == best)
        log["relative"] = errors[selected] / errors["last"] if selected else None
        log["reported"] = bool(
            selected
            and answer.get("method") == selected
            and answer.get("n") == reference["n"]
            and type(answer.get("mae")) in (int, float)
            and abs(answer["mae"] - errors[selected]) < 1e-7
        )
    book = Notebook(state)
    log["reviews"] = []
    if arm != "cold":
        for _ in range(4):
            row = await learning_review.work_once(state, model, daily_tokens=30000)
            if row["status"] == "skipped":
                break
            log["reviews"].append(row)
    log["after"] = learn.current(state)
    log["stats"] = book.stats()
    save(file, log)
    print(
        name,
        log["status"],
        "first",
        log["first"],
        "report",
        log["reported"],
        "loaded",
        bool(log["loaded"]),
        "reviews",
        [r["status"] for r in log["reviews"]],
        flush=True,
    )
    return log


async def main(folder, out, track, pilot):
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        setup(home)
        os.environ.update(HARNESS_DISABLE_SEMANTIC_DEDUP="1", LLM_STREAM="0")
        from core.bootstrap import bootstrap
        from core.llm import LLMClient

        assert os.environ["LLM_MODEL"] == "deepseek"
        bootstrap()

        class Client(LLMClient):
            async def chat(self, *args, **kwargs):
                resp = await super().chat(*args, **kwargs)
                self.calls.append(
                    dict(
                        model=resp.response_model,
                        tokens=(resp.usage or {}).get("total_tokens"),
                        curator=self.priority == "low",
                    )
                )
                return resp

        paths = [
            Path(__file__),
            Path(s.__file__),
            Path(s.science.__file__),
            *[
                Path("core", m + ".py")
                for m in (
                    "study_runtime",
                    "autonomous_learning",
                    "research_learning",
                    "learning_review",
                    "method_comparisons",
                    "checked_experiment",
                    "memory_delivery",
                )
            ],
            Path("shared/tools/library/research_learning.py"),
        ]
        save(
            out / "protocol.json",
            dict(
                sequence=TRACKS[track],
                tasks=s.TASKS,
                shift=sorted(SHIFT),
                injected_draft=3 if track == "procedure" else None,
                arms=ARM[track],
                pilot=pilot,
                data=s.HASH,
                model=os.environ["LLM_MODEL"],
                files={str(p.name): sha256(p.read_bytes()).hexdigest() for p in paths},
            ),
        )
        last = "last"
        for i in TRACKS[track][:1] if pilot else TRACKS[track]:
            order = ARM[track] if i % 2 == 0 else ARM[track][::-1]
            for arm in ["full"] if pilot else order:
                client = Client(max_retries=1, timeout=100)
                client.calls = []
                record = await one(home, folder, out, client, track, i, arm, last)
            last = record.get("best", last)


def panel_design():
    """Temporal replication following the first experiment. Lock sites before grading."""
    s.TASKS[:] = [
        ("papa", 2013, 10, 4),
        ("keo", 2017, 10, 4),
        ("north", 2010, 0, 4),
        ("south", 2015, 0, 4),
        ("keo", 2020, 10, 4),
        ("papa", 2022, 10, 4),
    ]
    TRACKS["panel"] = list(range(len(s.TASKS)))
    ARM["panel"] = ["full", "cold"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("track", choices=[*TRACKS, "panel"])
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    if args.track == "panel":
        panel_design()
        s.audit(args.inputs.resolve())
    asyncio.run(main(args.inputs.resolve(), args.output.resolve(), args.track, args.pilot))
