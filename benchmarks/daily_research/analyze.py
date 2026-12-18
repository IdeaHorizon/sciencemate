"""Verify published decisions offline against the runtime and scalar reference."""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace

from benchmarks.daily_research import series, trial


def load(path):
    return json.loads(path.read_text())


class ReceiptReplay:
    """Only replay hard-check decisions whose live Curator receipt digest matches."""

    def spawn_silent(self):
        return self

    async def chat(self, messages, **kw):
        from core.autonomous_learning import parse_review
        from core.research_learning import digest

        src = messages[-1].content
        item = json.loads(json.loads(src)[0])
        good = item["verdict"] == "pass"
        reply = json.dumps(
            dict(
                action="retain" if good else "counterexample",
                check="replicate" if good else "investigate",
                conditions=item["conditions"],
                choice=item["choice"],
            )
        )
        key = digest(parse_review(reply, src))
        if key not in self.authorized:
            raise ValueError("missing actual independent review receipt")
        self.authorized.remove(key)
        return SimpleNamespace(content=reply, usage={"total_tokens": 1})


async def check(home, folder, r):
    from core import autonomous_learning as learn
    from core import learning_review
    from core.research_learning import Notebook
    from core.study_runtime import execute
    from shared.tools.library.skill_tools import _load_skill

    track, arm, i = r["track"], r["arm"], r["i"]
    state = trial.workspace(home, f"{track}-{i:02d}-{arm}")
    x, y = series.data(folder, i)
    _, history, ref = trial.configure(state, track, arm, i, x, y)
    assert ref() == r["reference"]
    active = learn.current(state)
    if not r["seeded"]:
        assert active["active"] == r["before"]["active"]
    if track != "procedure":
        assert active["comparisons"] == r["before"]["comparisons"]
    for j, step in enumerate(r["attempts"]):
        if j == int(r["seeded"]) and r["loaded"]:
            (skill,) = learn.methods(state, "experiment")
            assert {skill.family_id: skill.revision} == r["loaded"]
            assert (await _load_skill(state, skill.name))["status"] == "success"
        await execute(state, step["choice"])
        assert history[-1] == step
    if track == "procedure" and arm != "cold":
        client = ReceiptReplay()
        client.authorized = [
            job["result_digest"] for job in r["reviews"] if job["status"] == "checked"
        ]
        await learning_review.drain(state, client, daily_tokens=30000)
        assert not client.authorized
        assert learn.current(state)["active"] == r["after"]["active"]
    if track != "procedure":
        assert learn.current(state)["comparisons"] == r["after"]["comparisons"]
    return Notebook(state).stats()


def arm_metrics(rows):
    requests = [req for r in rows for req in r["requests"]]
    return dict(
        n=len(rows),
        first=sum(r["first"] for r in rows),
        valid=sum(r.get("valid", False) for r in rows),
        reported=sum(r["reported"] and r["status"] == "completed" for r in rows),
        actions=sum(len(r["attempts"]) - int(r["seeded"]) for r in rows),
        offered=sum(r["skill_offered"] for r in rows),
        loaded=sum(bool(r["loaded"]) for r in rows),
        recall=sum(any(act[1] == "recall" for act in r["actions"]) for r in rows),
        models=Counter(x["model"] for x in requests),
        curator_calls=sum(req["curator"] for req in requests),
        reviews=Counter(x["status"] for r in rows for x in r["reviews"]),
        agent_tokens=sum(req["tokens"] or 0 for req in requests if not req["curator"]),
        curator_tokens=sum(req["tokens"] or 0 for req in requests if req["curator"]),
        turns=sum(r.get("turns", 0) for r in rows),
        elapsed_s=round(sum(r["elapsed"] for r in rows), 2),
    )


async def run(output, inputs, partial=False):
    records = defaultdict(list)
    checks = {}
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        trial.setup(home)
        from core.bootstrap import bootstrap

        bootstrap()
        for track, order in trial.TRACKS.items():
            folder = output / (track + "s")
            assert load(folder / "protocol.json")["sequence"] == order
            for i in order:
                for arm in trial.ARM[track]:
                    f = folder / f"{track}-{i:02d}-{arm}.json"
                    if not f.exists() and partial:
                        continue
                    r = load(f)
                    records[track, arm].append(r)
                    checks[f.stem] = await check(home, inputs, r)
    results = dict(
        replayed=len(checks),
        applied=sum(d["method_events"].get("applied", 0) for d in checks.values()),
        arms={f"{k}-{a}": arm_metrics(rows) for (k, a), rows in records.items()},
    )
    if partial:
        return results
    full, cold = (records["prediction", k] for k in ("full", "cold"))
    detail = []
    for i, (a, b) in enumerate(zip(full, cold, strict=True)):
        assert a["reference"] == b["reference"] and a["i"] == b["i"] == i
        scores = a["reference"]["mae"]
        detail.append(
            dict(
                i=i,
                source=a["source"],
                year=series.TASKS[i][1],
                n=a["reference"]["n"],
                best=a["best"],
                full=a["chosen"],
                cold=b["chosen"],
                prior=a["prior_winner"],
                mae=scores,
                full_vs_last=a["relative"],
                cold_vs_last=b["relative"],
                full_vs_cold=a["relative"] - b["relative"]
                if a["relative"] and b["relative"]
                else None,
            )
        )
    results["prediction"] = detail
    results["benchmarks"] = {}
    for strategy in ["full", "cold", "prior", *series.METHODS, "best"]:

        def chosen(p):
            return p.get(strategy, strategy)

        vals = [
            (series.lineage(p["source"]), p["mae"][chosen(p)] / p["mae"]["last"])
            for p in detail
            if chosen(p)
        ]
        values = [v for _, v in vals]
        by_source = defaultdict(list)
        for source, v in vals:
            by_source[source].append(v)
        results["benchmarks"][strategy] = dict(
            n=len(vals),
            optimal=sum(p["best"] == chosen(p) for p in detail),
            mean=statistics.fmean(values),
            median=statistics.median(values),
            mean_per_source=statistics.fmean(statistics.fmean(v) for v in by_source.values()),
        )
    results["procedures"] = [
        dict(
            i=r["i"],
            arm=r["arm"],
            source=r["source"],
            seeded=r["seeded"],
            first=r["first"],
            passed=r["valid"],
            reported=r["reported"],
            loaded=bool(r["loaded"]),
            delivered=r["skill_offered"],
            n=r["reference"]["n"],
            estimate=r["reference"]["estimate"],
            attempts=len(r["attempts"]) - int(r["seeded"]),
        )
        for arm in trial.ARM["procedure"]
        for r in records["procedure", arm]
    ]
    return results


async def check_panels(folder, inputs):
    trial.panel_design()
    plan = load(folder / "protocol.json")
    assert plan["tasks"] == [list(x) for x in series.TASKS]
    by_arm = defaultdict(list)
    checks = []
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        trial.setup(home)
        from core.bootstrap import bootstrap

        bootstrap()
        for i, t in enumerate(series.TASKS):
            for arm in ("full", "cold"):
                row = load(folder / f"panel-{i:02d}-{arm}.json")
                stats = await check(home, inputs, row)
                if row["attempts"]:
                    assert stats["outcomes"] == stats["decisions"] == 1
                    assert sum(v["n"] for v in row["after"]["comparisons"]) == 2 + sum(
                        v["n"] for v in row["before"]["comparisons"]
                    )
                for pair in row["after"]["comparisons"]:
                    assert pair["choice"]["method"] != pair["baseline"]
                by_arm[arm].append(row)
                checks.append(
                    dict(
                        arm=arm,
                        i=i,
                        site=t[0],
                        year=t[1],
                        best=row["best"],
                        choice=row["chosen"],
                        relative=row["relative"],
                        n=row["reference"]["n"],
                        seen=len(row["before"]["comparisons"]),
                    )
                )
    return dict(
        arms={
            k: dict(
                arm_metrics(v),
                mean=statistics.fmean(x["relative"] for x in v if x["relative"] is not None),
            )
            for k, v in by_arm.items()
        },
        tasks=checks,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("output", type=Path)
    p.add_argument("--inputs", type=Path)
    p.add_argument("--partial", action="store_true")
    args = p.parse_args()
    out = args.output.resolve()
    scores = asyncio.run(run(out, args.inputs or out / "inputs", args.partial))
    if not args.partial and (out / "panels" / "protocol.json").exists():
        scores["followup"] = asyncio.run(
            check_panels(out / "panels", args.inputs or out / "inputs")
        )
    if not args.partial:
        trial.save(out / "scores.json", scores)
    print(
        json.dumps(
            {k: v for k, v in scores.items() if k not in ("procedures", "prediction")}, indent=2
        )
    )
