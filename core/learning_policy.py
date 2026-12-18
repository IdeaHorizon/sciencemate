"""Conservative screening for offering an archive in a new domain.

No prompts, grants or hypothesis objects are accepted from the model. A host
must provide its entire predeclared panel, including failed attempts. The
interface deliberately has no parameter for outcomes on the target. This
tests the retrieval policy, not the truth of any case in the archive.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from statistics import fmean

from .research_learning import digest, required
from .science_graph import _id


@dataclass(frozen=True)
class Family:
    protocol: str
    evidence_mode: str
    model: str
    interface: str
    policy: str
    control: str

    def __post_init__(self):
        for key in vars(self).values():
            required(key)
        if self.policy == self.control:
            raise ValueError("two policies required")


@dataclass(frozen=True)
class Target:
    key: str
    domain: str
    lineage: str
    source: str
    wave: int

    def __post_init__(self):
        for k in (self.key, self.domain, self.lineage):
            required(k)
        _id(self.source)
        if type(self.wave) is not int or self.wave < 1:
            raise ValueError("invalid wave")


@dataclass(frozen=True)
class Pair:
    """One common outcome and two prospectively committed forecasts.

    The trusted evaluator, not this data type, checks signatures, cohort
    isolation, intervention identity and time of commitment.
    """

    target: Target
    verdict: str
    control: float | None
    policy: float | None

    def __post_init__(self):
        if self.verdict not in ("support", "refute", "unresolved"):
            raise ValueError("invalid outcome")
        for p in (self.control, self.policy):
            if p is not None and (type(p) not in (int, float) or not 0 <= p <= 1):
                raise ValueError("invalid probability")


def screen(family: Family, target: Target, *, roster, pairs):
    """Advisory only. Abstention leaves explicit, authorized lookups available."""
    roster = tuple(roster)
    pairs = tuple(pairs)
    ids = {r.key: r for r in roster}
    if (
        len(ids) != len(roster)
        or len(pairs) != len(roster)
        or {p.target for p in pairs} != set(roster)
    ):
        raise ValueError("missing, duplicate or changed evaluation cases")
    if any(r.key == target.key or r.wave >= target.wave for r in roster):
        raise ValueError("contemporaneous or future cases")
    evidence = digest(
        [
            vars(family),
            vars(target),
            [
                [vars(p.target), p.verdict, p.control, p.policy]
                for p in sorted(pairs, key=lambda p: p.target.key)
            ],
        ]
    )
    live = [
        p
        for p in pairs
        if p.target.domain != target.domain
        and p.target.lineage != target.lineage
        and p.target.source != target.source
    ]

    def result(reason, **metrics):
        return dict(
            offer=reason == "stable",
            reason=reason,
            eligible=len(live),
            excluded=len(pairs) - len(live),
            evidence=evidence,
            **metrics,
        )

    if any(p.control is None or p.policy is None or p.verdict == "unresolved" for p in live):
        return result("incomplete")
    for attr in ("lineage", "source"):
        if len({getattr(p.target, attr) for p in live}) != len(live):
            return result("dependent")
    fields = defaultdict(list)
    for pair in live:
        truth = float(pair.verdict == "support")
        fields[pair.target.domain].append((pair.policy - truth) ** 2 - (pair.control - truth) ** 2)
    if len(fields) < 2:
        return result("insufficient_domains")
    gains = {k: fmean(values) for k, values in fields.items()}
    mean = fmean(gains.values())
    worst = max((math.fsum(gains.values()) - value) / (len(gains) - 1) for value in gains.values())
    return result(
        "stable" if max(mean, worst) < -1e-12 else "unstable",
        domains=len(fields),
        mean_delta=mean,
        worst_leave_one_out=worst,
    )
