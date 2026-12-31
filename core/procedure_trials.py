"""Plan a *test* from checked parameter combinations, never a grade.

A failure excludes an entire tuple from recommendations. It says nothing about
which factor was wrong. Keep the other factors fixed to make the next observation
informative. Never evaluate an adapter or look at its reference here.
"""

from __future__ import annotations

from collections import defaultdict


def _contrasts(menu, failed, last, attempted):
    """Group trials differing in one factor. Cost scales with evidence, not menu product."""
    keys = tuple(sorted(menu))
    groups = defaultdict(set)
    for choice in failed:
        values = tuple(choice[k] for k in keys)
        for i, value in enumerate(values):
            groups[i, values[:i] + values[i + 1 :]].add(value)

    # Complete a contrast around the caller's last rejection first. Before
    # the first measurement don't privilege an arbitrary singleton failure.
    trials = []
    for (i, fixed), excluded in groups.items():
        axis = keys[i]
        held = dict(zip(keys[:i] + keys[i + 1 :], fixed, strict=True))
        if last is not None:
            if any(last[k] != v for k, v in held.items()) or last[axis] not in excluded:
                continue
        elif len(excluded) < 2:
            continue
        # A local unknown removes only that complete tuple from today's
        # options. It does not increase the strength of a contrast.
        available = [
            v for v in menu[axis] if v not in excluded and {**held, axis: v} not in attempted
        ]
        if available:
            trials.append((len(excluded), axis, held, available))
    if not trials:
        return {}
    strongest = max(n for n, *_ in trials)
    if last is not None:
        return dict(
            base=last,
            vary_one={k: allowed for n, k, _, allowed in trials if n == strongest},
        )
    best = [(k, held, allowed) for n, k, held, allowed in trials if n == strongest]
    if len(best) == 1:
        k, held, allowed = best[0]
        return dict(hold=held, vary_one={k: allowed})
    return {}


def plan(menu, view, *, last=None, attempted=()):
    """The caller supplies the complete live, authorized view, before pagination."""
    if view["conflict"]:
        return dict(action="resolve_conflict", instruction="Re-derive the design independently.")
    if view["active"] and view["active"] not in attempted:
        from .autonomous_learning import skill_name

        return dict(action="load_skill", name=skill_name(view["family"]))
    failed = []
    for record in view["records"]:
        if record["eligible"] and record["choice"] not in attempted:
            return dict(
                action="replicate",
                trial=record["choice"],
                instruction="Single reviewed precedent. Check applicability and independently "
                "measure here. This is not a validated method.",
            )
        if record["direction"] == "refutes":
            failed.append(record["choice"])
    if not failed:
        return {}
    contrast = _contrasts(menu, failed, last, attempted)
    if contrast:
        return dict(
            action="test_contrast",
            **contrast,
            instruction="Untested alternatives, not evidence of success. Keep other factors "
            "fixed where justified. Submit one complete choice to measure.",
        )
    return dict(
        action="reconsider",
        instruction="Check the objective and order of operations. Derive a different complete "
        "choice. A failed combination does not identify a faulty factor.",
    )
