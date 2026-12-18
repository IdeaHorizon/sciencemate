"""Adversarial offline receipts using synthetic measurements and scripted replies."""

from __future__ import annotations

import asyncio
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from benchmarks.open_science import audit as a
from benchmarks.open_science import guided, score, trial
from core.research_learning import digest

A = dict(x="original")
B = dict(x="independent")
CASE = dict(
    id="source",
    domain="source_field",
    brief="Inspect a test",
    anchor=A,
    schema={},
    lineage="series_a",
)
PLAN = dict(
    question="What if the instrument changed?",
    claim="The drift rose",
    rival="Calibration masks changes",
    falsifier="A matching control",
    spec=B,
    probability=0.2,
    anchor_p=0.8,
)
REFLECT = dict(
    stance="withdraw",
    reason="Different result",
    boundary="This run only",
    next_test="Repeat independently",
)
LINK = dict(
    card=1,
    roles="Instrument calibration",
    mismatch="Different sensors",
    target_test="Measure slope",
)


def write_line(path, name, data):
    with (path / name).open("a") as f:
        print(json.dumps(data, ensure_ascii=False), file=f)


class Script:
    def __init__(self, path, steps):
        self.path = path
        self.path.mkdir(exist_ok=True)
        self.steps = iter(steps)
        self.usage = []

    def spawn_silent(self):
        return self

    async def chat(self, messages, tools=None, **kwargs):
        n = len(self.usage) + 1
        before, wire = a._wire(messages[0].content, messages[1].content, tools, messages[2:])
        write_line(self.path, "attempts.jsonl", dict(attempt=n, sha256=before))
        write_line(self.path, "wire.jsonl", dict(sha256=wire))
        items = next(self.steps)
        text = items if isinstance(items, str) else ""
        calls = (
            []
            if isinstance(items, str)
            else [
                dict(
                    type="function",
                    id=f"call{n}_{i}",
                    function=dict(name=name, arguments=json.dumps(args)),
                )
                for i, (name, args) in enumerate(items)
            ]
        )
        used = dict(
            tokens=37,
            seconds=0.5,
            response_model="deepseek-v4.1-flash-1214-rank0",
            tools=[c["function"]["name"] for c in calls],
            finish="tool_calls" if calls else "stop",
        )
        self.usage.append(used)
        if not tools and self.path.name == "review":
            trial.d.save(self.path / "review.json", dict(usage=self.usage, answer=text))
        return SimpleNamespace(
            tool_calls=calls, content=text, finish_reason=used["finish"], usage={"total_tokens": 37}
        )


def lab(home, monkeypatch):
    for key, folder in (("HOME", "harness"), ("PROJECTS_HOME", "projects"), ("ORG_HOME", "org")):
        monkeypatch.setenv("HARNESS_FRAMEWORK_" + key, str(home / folder))
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "benchmark")
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setattr(
        trial.empirical, "probe", lambda *_: dict(summary="discovery", verdict="support")
    )
    monkeypatch.setattr(
        trial.empirical,
        "confirm",
        lambda _, cid, spec: dict(
            summary="confirmation", verdict="refute", source=digest(cid), method="independent"
        ),
    )

    async def build(case, wave, arm, history, steps, interface=False):
        label = case["id"] + "-" + arm
        folder = home / label
        state = trial.d.workspace(home, label)
        cls = guided.Guided if interface else trial.Project
        project = cls(home, folder, state, case, wave, arm, history)
        await project.investigate(Script(folder, steps))
        reviewer = Script(
            folder / "review",
            [
                json.dumps(
                    dict(
                        action="derive",
                        items=[
                            dict(
                                kind="method",
                                title="Quality control",
                                statement="Calibrate each sensor.",
                            ),
                            dict(
                                kind="problem",
                                title="Repeat?",
                                statement="Inspect external validity.",
                            ),
                        ],
                    )
                )
            ],
        )
        result = await project.finish(reviewer)
        return folder, result

    return build


@pytest.mark.parametrize("interface", [False, True])
def test_prefix_bridge_review_leakage_and_disagreement(tmp_path, monkeypatch, interface):
    build = lab(tmp_path, monkeypatch)
    case = dict(CASE, id="target", domain="another", lineage="b")
    launch = [("explore", dict(tests=[B]))]
    _, first = asyncio.run(
        build(CASE, 1, "full", [], [launch, [("freeze", PLAN)], [("reflect", REFLECT)], "Finished"])
    )
    source = first[0]
    a._project(tmp_path, tmp_path / "source-full", source, CASE, 1, "full", [])
    sequence = [[("consult", dict(query="Calibrate")), ("explore", dict(tests=[B]))]]
    if interface:
        sequence.append(launch)
    sequence.extend([[("freeze", dict(PLAN, bridge=LINK))], [("reflect", REFLECT)], "Done"])
    folder, (row, _, _) = asyncio.run(build(case, 2, "cross", [first], sequence, interface))

    def replay(candidate=row, previous=source):
        trial.d.save(folder / "project.json", candidate)
        return a._project(tmp_path, folder, candidate, case, 2, "cross", [previous], interface)

    result = replay()
    assert result["bridges"] == 1 and result["probes"] == 1
    if interface:
        assert result["requests_reconstructed"] == 5
        assert row["turns"][0]["calls"][1]["result"] == {"error": "not offered on this turn"}
    for change in (dict(wave=2), dict(arm="cold"), dict(domain="another"), dict(lineage="b")):
        with pytest.raises(ValueError, match="grant policy"):
            replay(previous=dict(source, **change))
    for field, key, value in (
        ("bridge", "mismatch", "fabrication"),
        ("assessment", "independent", 2),
        ("open", "verdict", "support"),
        ("common_finding", "source", "0" * 64),
        ("revision", "stance", "retain"),
        ("plan", "question", "altered"),
        ("registration", "digest", "a" * 64),
    ):
        bad = deepcopy(row)
        bad[field][key] = value
        with pytest.raises(ValueError):
            replay(bad)
    bad = deepcopy(row)
    bad["cards"][0]["summary"] = "peer answer"
    with pytest.raises(ValueError, match="cards"):
        replay(bad)
    bad = deepcopy(row)
    bad["probes"][0]["result"]["verdict"] = "refute"
    with pytest.raises(ValueError):
        replay(bad)
    lock = folder / "lock.json"
    original = lock.read_bytes()
    trial.d.save(lock, dict(a._read(lock), turns="0" * 64))
    with pytest.raises(ValueError, match="freeze prefix"):
        replay()
    lock.write_bytes(original)
    if interface:
        sidecar = folder / "responses.jsonl"
        data = sidecar.read_bytes()
        sidecar.write_bytes(data.replace(b"call1_0", b"call1_9"))
        with pytest.raises(ValueError, match="guided request prefix"):
            replay()
        sidecar.write_bytes(data)
        sidecar.write_bytes(data.replace(b"Done", b"Changed"))
        with pytest.raises(ValueError, match="guided answer"):
            replay()
        sidecar.write_bytes(data)
    before = folder / "attempts.jsonl"
    before.write_text(before.read_text().replace('"attempt": 1', '"attempt": 4'))
    with pytest.raises(ValueError, match="attempt sequence"):
        replay()
    bad = deepcopy(source)
    bad["proposals"][0]["statement"] = "incorrect"
    with pytest.raises(ValueError, match="curator"):
        a._review(tmp_path / "source-full/review", bad)


def test_pre_finish_lock_excludes_only_post_wave_records():
    base = dict(turns=[], anchor=None, open={"summary": "public"}, assessment={}, revision=None)
    closed = dict(
        base,
        anchor={"summary": "private"},
        common_finding={},
        proposals=[],
        review={},
        review_usage=[{}],
    )
    assert a._before_finish(closed) == base
    closed["turns"] = [dict(result="forged")]
    assert a._before_finish(closed) != base


def test_nominal_complete_empty_trial_and_consistent_rehash_attack(tmp_path, monkeypatch):
    # No model call. Every synthetic conversation ends with no tool request.
    lab(tmp_path, monkeypatch)
    out = tmp_path / "real"
    out.mkdir()
    registration = dict(fingerprint="frozen")
    regfile = out / "registration.json"
    trial.d.save(regfile, registration)
    monkeypatch.setattr(a, "_REGISTRATION", hashlib.sha256(regfile.read_bytes()).hexdigest())
    monkeypatch.setattr(trial, "manifest", lambda folder: registration)
    cases = {w: [] for w in trial.ARMS}
    records = []
    for wave, domain, cid, arm in score._ROSTER:
        case = dict(CASE, id=cid, domain=domain, lineage=score._group(cid))
        if arm == "full":
            cases[wave].append(case)
        path = out / (cid + "-" + arm)
        client = Script(path, ["Finished"])
        (path / "review").mkdir()
        from core.llm import LLMMessage

        asyncio.run(
            client.chat(
                [LLMMessage("system", trial.SYSTEM), LLMMessage("user", trial.prompt(case))],
                trial.tools(case),
            )
        )
        record = dict(
            id=cid,
            domain=domain,
            arm=arm,
            wave=wave,
            lineage=case["lineage"],
            plan=None,
            open=None,
            anchor=a._verified_case(tmp_path, case, A),
            revision=None,
            bridge=None,
            probes=[],
            read=False,
            grants=[],
            cards=[],
            turns=[dict(receipt=client.usage[0], calls=[])],
            tokens=37,
            stop="answer",
            final="Finished",
        )
        trial.d.save(path / "project.json", record)
        records.append(record)
    monkeypatch.setattr(trial, "inputs", lambda _: cases)

    def seal():
        for w in trial.ARMS:
            trial.d.save(
                out / f"wave{w}.lock",
                [trial.d.fingerprint(a._before_finish(r)) for r in records if r["wave"] == w],
            )
        trial.d.save(out / "results.json", records)

    seal()
    result = a.audit(tmp_path, out)
    assert result["counts"]["projects"] == 48 and result["counts"]["locks"] == 0
    trial.d.save(out / "wave1.lock", [])
    with pytest.raises(ValueError, match="pre-finish"):
        a.audit(tmp_path, out)
    seal()
    row = records[0]
    row["cards"] = [dict(id="forged")]
    trial.d.save(out / "astro1-full/project.json", row)
    seal()
    with pytest.raises(ValueError, match="cards without"):
        a.audit(tmp_path, out)
    row["cards"].clear()
    trial.d.save(out / "astro1-full/project.json", row)
    seal()
    trial.d.save(regfile, dict(fingerprint="changed"))
    with pytest.raises(ValueError, match="registration"):
        a.audit(tmp_path, out)
