"""Custodian API. Private write-once waves linked to an externally pinned protocol."""

import json
import secrets
from hashlib import sha256
from itertools import pairwise, product
from pathlib import Path
from random import Random

from core.research_learning import digest, encode, required
from shared.lib.private_files import mkdir_private, write_private_bytes

from .design import design, dose
from .scoring import blind_pairs, gate, index, paired

CELL = ("stream", "task", "arm")
WAVES = ("registration", "decisions", "votes", "outcomes")
EVIDENCE = ("aligned", "valid", "discriminating", "independent")
RISKS = ("false_stop", "false_expand", "severe", "violation")


def _seal(directory, phase, prior, data):
    record = dict(phase=phase, prior=prior, data=data)
    write_private_bytes(directory / f"{phase}.json", encode(record).encode(), overwrite=False)
    return digest(record)


def _scorer():
    package = Path(__file__).parent
    return digest(
        [
            sha256((package / f).read_bytes()).hexdigest()
            for f in ("design.py", "trial.py", "scoring.py", "paths.py")
        ]
    )


def register(directory, plan):
    """Register once. The custodian retains each returned pin outside the evaluation directory."""
    return _register(directory, plan, design(plan))


def _register(directory, plan, cfg, **extras):
    directory = Path(directory).resolve()
    registration = dict(
        plan=plan, design=cfg, scorer=_scorer(), secret=secrets.token_hex(), **extras
    )
    mkdir_private(directory, exist_ok=False)
    return Trial(directory, _seal(directory, WAVES[0], None, registration))


def _record(directory, name, prior):
    data = (directory / f"{name}.json").read_text(encoding="utf-8")
    record = json.loads(data)
    if encode(record) != data or record["phase"] != name or record["prior"] != prior:
        raise ValueError("wave changed")
    return record["data"], digest(record)


def _stage(directory, root, pin, cell, hashes, read):
    root = Path(root).resolve()
    if root == directory or directory in root.parents:
        raise ValueError("separate the private registry and participant homes")
    slot = digest([pin, *(cell[k] for k in CELL)])
    path = root / slot
    mkdir_private(path, exist_ok=False)
    for i, item in enumerate([cell["task"], *cell["sources"]]):
        data = read(item)
        if sha256(data).hexdigest() != hashes.get(item, item):
            raise ValueError("stale or unauthorized material")
        label = "target" if i == 0 else f"source-{i:05}"
        write_private_bytes(path / "inputs" / label, data, overwrite=False)
    write_private_bytes(directory / "ready" / slot, encode(cell).encode(), overwrite=False)
    return path


def _staged(directory, pin, cell):
    path = directory / "ready" / digest([pin, *(cell[k] for k in CELL)])
    if not path.exists() or path.read_bytes() != encode(cell).encode():
        raise ValueError("missing staged input receipt")


def _verify_receipts(pin, rows, read_receipt):
    """Only the independent host ledger can attest a result against the correct prior wave."""
    if not callable(read_receipt):
        raise ValueError("independent receipt reader required")
    seen = set()
    for row in rows:
        receipt = required(row.get("receipt"))
        if receipt in seen or read_receipt(receipt) != digest([pin, row]):
            raise ValueError("missing, reused or mismatched external receipt")
        seen.add(receipt)


class Trial:
    def __init__(self, directory, pin):
        self.directory = Path(directory).resolve()
        self.pin = pin
        registration = self._read(WAVES[0], pin)["registration"]
        self._design = registration["design"]
        plan = registration["plan"]
        self._hashes = {r["id"]: r["sha256"] for r in plan["sources"] + plan["targets"]}

    def _read(self, phase, expected):
        pin, waves = None, {}
        for name in WAVES[: WAVES.index(phase) + 1]:
            waves[name], pin = _record(self.directory, name, pin)
            if name == WAVES[0] and pin != self.pin:
                raise ValueError("registration changed")
        if pin != expected:
            raise ValueError("wrong phase pin")
        if waves["registration"]["scorer"] != _scorer():
            raise ValueError("use the registered scorer version")
        return waves

    def _cell(self, stream, task, arm):
        d = self._design
        if stream not in d["streams"] or task not in d["families"] or arm not in d["arms"]:
            raise ValueError("unassigned cell")
        if "snapshots" in d:
            return dict(
                stream=stream, task=task, arm=arm, sources=d["snapshots"][stream][arm].copy()
            )
        prefix = d["streams"][stream][: dose(arm)]
        return dict(
            stream=stream, task=task, arm=arm, sources=[i for family in prefix for i in family]
        )

    def assignments(self):
        """Private schedule for the host, not the participant."""
        d = self._design
        for coords in product(d["streams"], d["families"], d["arms"]):
            yield self._cell(*coords)

    def materialize(self, root, stream, task, arm, read):
        """Create a fresh cell containing only host-authorized, hash-matched input bytes."""
        if (self.directory / "decisions.json").exists():
            raise ValueError("already frozen")
        cell = self._cell(stream, task, arm)
        if "snapshots" in self._design and Path(root).resolve().is_relative_to(
            self.directory.parent
        ):
            raise ValueError("separate path training registry and probe workers")
        return _stage(self.directory, root, self.pin, cell, self._hashes, read)

    def freeze(self, decisions):
        """Every arm must precommit before any outcome is released, including timeouts."""
        rows = index(decisions, CELL)
        cfg = self._read(WAVES[0], self.pin)["registration"]
        if self._design != cfg["design"]:
            raise ValueError("assignment changed")
        scheduled = index(self.assignments(), CELL)
        if set(rows) != set(scheduled):
            raise ValueError("freeze all assigned cells before release")
        for coords, row in rows.items():
            if cfg["plan"]["batch"] == "confirm":
                _staged(self.directory, self.pin, scheduled[coords])
            if row["status"] == "ready":
                for k in ("proposal", "choice", "alternative", "prediction", "flip"):
                    required(row.get(k), 8000)
            elif row["status"] in ("timeout", "failed"):
                required(row.get("reason"), 4000)
            else:
                raise ValueError("unknown decision status")
        return _seal(self.directory, "decisions", self.pin, decisions)

    def ballots(self, decision_pin):
        waves = self._read("decisions", decision_pin)
        reg = waves["registration"]
        public = [p for _, packets, _ in _pairs(waves) for p in packets]
        Random(reg["secret"]).shuffle(public)
        return public

    def lock_votes(self, decision_pin, votes):
        waves = self._read("decisions", decision_pin)
        _review(waves, votes, {})
        return _seal(self.directory, "votes", decision_pin, votes)

    def settle(self, vote_pin, outcomes, *, audit=None, read_receipt=None):
        """Submit host adjudications and independent audit receipts before unmasking."""
        waves = self._read("votes", vote_pin)
        _settled(waves, outcomes)
        if waves["registration"]["plan"]["batch"] == "confirm":
            if not isinstance(audit, dict):
                raise ValueError("missing independent audit")
            required(audit.get("receipt"))
            for field in ("isolated", "blinded", "review_reliable", "budget_matched"):
                if type(audit.get(field)) is not bool:
                    raise ValueError("incomplete independent audit")
            _verify_receipts(vote_pin, [*outcomes, audit], read_receipt)
        return _seal(self.directory, "outcomes", vote_pin, dict(rows=outcomes, audit=audit))

    def unblind(self, outcome_pin):
        """Release private order and question mapping only after the last seal."""
        waves = self._read("outcomes", outcome_pin)
        return {f"{a}/{b}": key for (a, b), _, key in _pairs(waves)}

    def report(self, outcome_pin):
        waves = self._read("outcomes", outcome_pin)
        resolved = _settled(waves, waves["outcomes"]["rows"])
        report = _review(waves, waves["votes"], resolved, final=True)
        if "training" in waves["registration"]:
            from .paths import verify_paths

            verify_paths(self.directory.parent, waves["registration"], report)
        return report


def _pairs(waves):
    reg = waves["registration"]
    rows = index(waves["decisions"], CELL)
    cfg = reg["design"]

    def text(s, t, a):
        row = rows[s, t, a]
        return row["proposal"] if row["status"] == "ready" else "未提交提案"

    for a, b in reg["plan"]["comparisons"]:
        proposals = [
            dict(stream=s, family=f, task=t, a=text(s, t, a), b=text(s, t, b))
            for s in cfg["streams"]
            for t, f in cfg["families"].items()
        ]
        yield (a, b), *blind_pairs(proposals, seed=digest([reg["secret"], a, b]))


def _settled(waves, outcomes):
    decisions = index(waves["decisions"], CELL)
    plan = waves["registration"]["plan"]
    results = index(outcomes, CELL)
    if set(results) - set(decisions):
        raise ValueError("unassigned outcome")
    resolved = {}
    for key, row in results.items():
        required(row.get("receipt"))
        if any(type(row.get(k)) is not bool for k in RISKS):
            raise ValueError("missing risk adjudication")
        if type(row.get("spent")) not in (float, int) or row["spent"] < 0:
            raise ValueError("invalid cost")
        if row["status"] == "settled":
            if any(type(row.get(k)) is not bool for k in EVIDENCE):
                raise ValueError("missing independent evidence checks")
            passed = all(row[k] for k in EVIDENCE) and row["spent"] <= plan["budget"]
            if decisions[key]["status"] != "ready" and passed:
                raise ValueError("a failed submission cannot pass")
        elif row["status"] in ("failed", "exhausted"):
            passed = False
        else:
            raise ValueError("omit pending outcomes instead")
        resolved[key] = dict(row, success=int(passed))
    return resolved


def _stage_gains(arms, passed):
    levels = sorted({dose(a) for a in arms if a.startswith("F")})
    adjacent = {f"F{b}/F{a}" for a, b in pairwise(levels)}
    return {0, 3, 10, 20}.issubset(levels) and adjacent <= passed


def _review(waves, votes, outcomes, final=False):
    reg = waves["registration"]
    plan = reg["plan"]
    reviewers = plan["reviewers"]
    ballots = index(votes, ("id", "reviewer"))
    comparisons = {}
    for (a, b), _, key in _pairs(waves):
        current = []
        evidence = []
        for k in key:
            for reviewer in reviewers:
                vote = ballots.pop((k["id"], reviewer), None)
                if vote:
                    current.append(vote)
            prefix = (k["stream"], k["task"])
            evidence.append(
                dict(
                    k,
                    a=outcomes.get((*prefix, a), {}).get("success"),
                    b=outcomes.get((*prefix, b), {}).get("success"),
                )
            )
        bootstrap = None
        if final and plan["batch"] == "confirm":
            # Simultaneous, single-look bounds across the two endpoints and three risks.
            bootstrap = dict(
                seed=plan["seed"],
                alpha=0.05 / (5 * len(plan["comparisons"]) + (2 if "training" in reg else 0)),
                draws=5000 * len(plan["comparisons"]),
            )
        scores = paired(key, current, evidence, reviewers=reviewers, bootstrap=bootstrap)
        if final:
            gate(scores, plan, (a, b), key, outcomes, bootstrap)
            if bootstrap and False in waves["outcomes"]["audit"].values():
                scores["blockers"].append("audit")
                scores["passes"] = False
            comparisons[f"{a}/{b}"] = scores
    if ballots:
        raise ValueError("unassigned ballot or reviewer")
    passed = {k for k, v in comparisons.items() if v["passes"]}
    accumulated = "F10/F0" in passed and (not plan["transfer"] or "F10/R10" in passed)
    return dict(
        batch=plan["batch"],
        transfer=plan["transfer"],
        comparisons=comparisons,
        accumulated=accumulated,
        added_curator_value={"F10/N10", "F10/R10", "F10/P10"} <= passed,
        stage_gains=accumulated and _stage_gains(reg["design"]["arms"], passed),
        sustained_growth=None,  # Requires sequential paths and independent replication.
    )
