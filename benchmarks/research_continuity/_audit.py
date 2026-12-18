"""Read-only verification of the four saved decision waves. Never initialize an agent."""

from __future__ import annotations

import json
import re
from hashlib import sha256
from pathlib import Path
from statistics import fmean

from . import decisions as d
from . import real_data as data
from . import transfer

DOSES = {"source": 0, "cold": 0, "half": 6, "full": 12}
MODEL = re.compile(r"deepseek-v4\.1-flash-1214-rank[01]")
RETRY = "\nRetry once. Output only the exact requested tool arguments."


def check(condition, label):
    if not condition:
        raise ValueError(f"continuity audit failed ({label})")


def equal(actual, expected, label):
    # Canonical JSON distinguishes booleans from numeric 0/1.
    check(d.fingerprint(actual) == d.fingerprint(expected), label)


def read(path):
    def unique(pairs):
        result = dict(pairs)
        check(len(result) == len(pairs), f"{path.name} duplicate key")
        return result

    obj = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    d.fingerprint(obj)  # reject non-finite JSON values
    return obj


def digest_string(x):
    return isinstance(x, str) and bool(re.fullmatch("[0-9a-f]{64}", x))


def registration(folder, cases):
    paths = [
        Path(d.__file__),
        Path(data.__file__),
        Path(d.__file__).with_name("PROTOCOL.md"),
        folder / "protocol.json",
        folder / "manifest.json",
    ]
    return dict(
        inputs=d.fingerprint(cases),
        files={p.name: sha256(p.read_bytes()).hexdigest() for p in paths},
    )


def _calls(calls, stage, text, where):
    check(isinstance(calls, list) and 1 <= len(calls) <= 2, where + " attempt budget")
    schema = d.schema(stage)
    for i, c in enumerate(calls):
        check(
            set(c) == {"model", "stage", "tokens", "finish", "prompt", "valid"},
            where + " call fields",
        )
        check(c["stage"] == stage and type(c["valid"]) is bool, where + " call stage")
        check(isinstance(c["model"], str) and MODEL.fullmatch(c["model"]), where + " model")
        t = c["tokens"]
        check(t is None or (type(t) is int and t >= 0), where + " usage")
        check(not i or not calls[i - 1]["valid"], where + " retry after success")
        task = text + (RETRY if i else "")
        check(c["prompt"] == d.fingerprint([d.SYSTEM, task, schema]), where + " prompt")
    check(calls[-1]["valid"] or len(calls) == 2, where + " premature failure")
    return calls[-1]["valid"]


def _packet(directory, case, row):
    cid = case["id"]
    where = f"{directory.name}/{cid}"
    packet = row["packet"]
    path = directory / (cid + ".packet.json")
    if not DOSES[directory.name]:
        check(packet is None and not path.exists(), where + " unexpected transfer")
        return None
    check(
        isinstance(packet, dict)
        and set(packet) == {"context", "results", "uncertainty", "question"},
        where + " packet structure",
    )
    fixed = {k: packet[k] for k in ("context", "results", "uncertainty")}
    equal(fixed["context"], case["context"], where + " context")
    check(fixed["uncertainty"] == transfer.NOTE, where + " uncertainty")
    artifact = read(path)
    check(
        set(artifact) == {"anchor", "review", "question"}
        and artifact["anchor"] == d.fingerprint(fixed),
        where + " history receipt",
    )
    question = packet["question"]
    equal(artifact["question"], question, where + " question")
    review = artifact["review"]
    status = review["status"]
    check(
        status in ("skipped", "ready", "blocked", "unchanged", "failed", "curated"),
        where + " curator state",
    )
    if status != "skipped":
        check(
            review["project_id"] == directory.name + cid
            and review["mode"] == "science"
            and review["node_type"] == "_curator"
            and digest_string(review["result_digest"]),
            where + " curator origin",
        )
        t = review.get("tokens")
        check(t is None or (type(t) is int and t >= 0), where + " curator usage")
    if question is not None:
        check(status == "curated" and review["derived"] >= 1, where + " unverified question origin")
        check(
            isinstance(question, dict)
            and {"title", "statement"} <= question.keys()
            and question.keys() <= {"title", "statement", "test"},
            where + " question fields",
        )
        for k, v in question.items():
            check(
                isinstance(v, str)
                and v.strip()
                and len(v) <= {"title": 160, "statement": 1200, "test": 500}[k],
                where + " question value",
            )
            check(
                not re.search(r"\b(?:USGS-\d{8}|dev\d{2}|test\d{2}|[0-9a-f]{64})\b", v, re.I),
                where + " identifier in question",
            )
    return review


def _decision(folder, directory, case, row, receipts):
    cid = case["id"]
    where = f"{directory.name}/{cid}"
    check(
        set(row)
        == {"case", "packet", "plan", "observed", "final", "calls", "before", "after", "fallback"},
        where + " row fields",
    )
    equal(row["case"], case, where + " station")
    pre = read(directory / (cid + ".plan.json"))
    calls = read(directory / (cid + ".calls.json"))
    equal(row["calls"], calls, where + " calls")
    plan, final = row["plan"], row["final"]
    for phase, action in (("plan", plan), ("revise", final)):
        d.validate(action, d.schema(phase)["function"]["parameters"])
    check(
        plan["mechanism"].strip().casefold() != plan["rival"].strip().casefold(),
        where + " identical rival",
    )
    equal(
        pre,
        dict(case=case, packet=row["packet"], plan=plan, calls=pre["calls"]),
        where + " precommitment",
    )
    n = len(pre["calls"])
    equal(calls[:n], pre["calls"], where + " plan log")
    review = _packet(directory, case, row)
    text = d.prompt(case, row["packet"])
    check(_calls(calls[:n], "plan", text, where), where + " unresolved plan")
    observed = data.observe(folder, cid, plan["probe"])
    equal(row["observed"], observed, where + " pilot")
    valid = _calls(calls[n:], "revise", d.revision(text, plan, observed), where)
    check(row["fallback"] is (not valid), where + " fallback flag")
    if not valid:
        equal(
            final,
            dict(
                prediction=plan["prediction"],
                limitation="Unresolved revision",
                next_test="Replicate",
            ),
            where + " fallback",
        )
    for field in ("before", "after"):
        token = row[field]
        check(
            digest_string(token) and token not in receipts,
            where + " duplicate or malformed receipt",
        )
        receipts.add(token)
    return review


def verify_locks(folder, online):
    """Validate all 48 decisions, external receipts and pilot values before grading anything."""
    cases = data.cases(folder)
    check(
        len(cases) == 24
        and len({r["id"] for r in cases}) == 24
        and len({r["lineage"] for r in cases}) == 24,
        "case identities",
    )
    check([r["partition"] for r in cases] == ["source"] * 12 + ["test"] * 12, "split")
    reg = read(online / "registration.json")
    equal(reg, registration(folder, cases), "registration")
    manifest = read(folder / "manifest.json")
    check(len({manifest[c["id"]]["final"]["canonical"] for c in cases}) == 24, "sample identities")
    waves = {}
    reviews = {}
    receipts = set()
    locks = {}
    for label in DOSES:
        directory = online / label
        selected = cases[:12] if label == "source" else cases[12:]
        rows = [read(directory / (c["id"] + ".json")) for c in selected]
        lock = read(directory / "lock.json")
        equal(lock, [d.fingerprint(r) for r in rows], label + " lock")
        locks[label] = d.fingerprint(lock)
        for suffix in (".calls.json", ".plan.json", ".packet.json"):
            expected = (
                set()
                if suffix == ".packet.json" and not DOSES[label]
                else {c["id"] + suffix for c in selected}
            )
            check(
                {p.name for p in directory.glob("*" + suffix)} == expected,
                label + " file inventory",
            )
        reviews[label] = {}
        for case, row in zip(selected, rows, strict=True):
            reviews[label][case["id"]] = _decision(folder, directory, case, row, receipts)
        waves[label] = rows
    return (
        waves,
        reviews,
        dict(
            registration=reg,
            lock_digests=locks,
            decision_receipts=len(receipts),
            locks_checked=4,
            planned_cases=48,
            verified_pilots=48,
            transfer_code_sha256=sha256(Path(transfer.__file__).read_bytes()).hexdigest(),
        ),
    )


def matched(sources, case, n):
    return [
        row["case"]["id"]
        for row in sources[:n]
        if row["case"]["context"] == case["context"] and row["case"]["lineage"] != case["lineage"]
    ]


def verify_history(waves, truth):
    """Rebuild counts, exceptions and ranges without the graph's aggregation code."""
    for label in ("half", "full"):
        for row in waves[label]:
            case = row["case"]
            ids = matched(waves["source"], case, DOSES[label])
            check(ids, "empty historical stratum")
            expected = []
            for key in sorted(data.ANCHORS):
                values = [truth[cid][key]["estimate"] for cid in ids]
                supports = sum(v > 0.10 for v in values)
                refutes = len(ids) - supports
                status = (
                    "conflict"
                    if supports and refutes
                    else "conditional"
                    if supports
                    else "counterevidence"
                )
                expected.append(
                    dict(
                        test=dict(
                            protocol=data.VERSION,
                            metric=key,
                            unit="difference",
                            relation="gt",
                            threshold=0.1,
                        ),
                        independent=len(ids),
                        supports=supports,
                        refutes=refutes,
                        mixed=0,
                        unclear=0,
                        status=status,
                        range=[min(values), max(values)],
                        mean=fmean(sorted(values)),
                    )
                )
            equal(
                row["packet"]["results"],
                expected,
                label + "/" + case["id"] + " matched historical measurements",
            )


def outcomes(folder, rows):
    results = {}
    for r in rows:
        cid = r["case"]["id"]
        result = data.holdout(folder, cid)
        equal(result, data.reference(folder, cid), cid + " independent calculation")
        check(result.keys() == set(data.ANCHORS + data.OPEN), cid + " truth keys")
        for item in result.values():
            check(
                type(item["n"]) is int
                and item["n"] > 0
                and type(item["positive"]) is bool
                and item["positive"] == (item["estimate"] > 0.10),
                cid + " event",
            )
        results[cid] = result
    return results
