"""Offline replay. Run the full archive audit and scoring first."""

import argparse
import json
from pathlib import Path
from statistics import fmean

from core.learning_policy import Family, Pair, Target, screen

from . import score, trial


def probability(row):
    return row["plan"]["anchor_p"] if row["plan"] else None


def loss(row):
    p = probability(row)
    return ((0.5 if p is None else p) - int(row["anchor"]["verdict"] == "support")) ** 2


def replay(rows, projects, interface):
    score.analyze(rows)
    data = {(r["id"], r["arm"]): r for r in rows}

    def family(case):
        cfg = trial.protocol(case)
        return Family(cfg["protocol"], cfg["mode"], "deepseek-1214", interface, "full", "cold")

    def target(case, wave):
        actual = data[(case["id"], "full")]
        if actual["anchor"] != data[(case["id"], "cold")]["anchor"]:
            raise ValueError("common result mismatch")
        return Target(case["id"], case["domain"], case["lineage"], actual["anchor"]["source"], wave)

    report = []
    for case in projects[3]:
        group = family(case)
        roster = [target(c, 2) for c in projects[2] if family(c) == group]
        pairs = [
            Pair(
                t,
                data[(t.key, "cold")]["anchor"]["verdict"],
                probability(data[(t.key, "cold")]),
                probability(data[(t.key, "full")]),
            )
            for t in roster
        ]
        t = target(case, 3)
        verdict = screen(group, t, roster=roster, pairs=pairs)
        cold, full = (loss(data[(t.key, arm)]) for arm in ("cold", "full"))
        report.append(
            dict(
                project=t.key,
                **verdict,
                cold=cold,
                full=full,
                chosen=full if verdict["offer"] else cold,
            )
        )
    return dict(
        per_project=report,
        offered=sum(r["offer"] for r in report),
        means={k: fmean(r[k] for r in report) for k in ("cold", "full", "chosen")},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    actual = trial.d.read(args.root / "real/results.json")
    iface = "guided" if (args.root / "guided.json").exists() else "static"
    print(json.dumps(replay(actual, trial.inputs(args.root / "data"), iface), indent=2))
