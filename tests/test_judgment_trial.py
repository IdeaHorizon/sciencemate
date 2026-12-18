"""Offline protocol tests. The model and every datum are synthetic, the ledger is real."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from collections import Counter
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from benchmarks.scientific_judgment import trial

MENU = ["base", "better", "other"]


def _pick(method="base", p=0.6):
    return {"operation": "measure", "choice": {"method": method}, "probability": p}


def _answer(pick, *, name="research_learning", count=1):
    fn = {"name": name, "arguments": json.dumps(pick)}
    return SimpleNamespace(
        tool_calls=[{"function": fn} for _ in range(count)],
        usage={"total_tokens": 17},
        response_model="fake",
        finish_reason="tool_calls",
    )


def _read(path):
    return json.loads(path.read_text())


def _case(i):
    return {
        "id": f"site{i}",
        "lineage": f"series{i}",
        "description": f"PUBLIC_CASE_{i}",
        "context": {"climate": "wet"},
        "pilots": [
            {"base": 1, "better": 1, "other": 1.5},
            {"base": 1, "better": 1.03, "other": 1.3},
        ],
    }


class _Experiment:
    METHODS = MENU
    BASELINE = "base"
    DESCRIPTION = "Synthetic forecast."
    __file__ = __file__

    def __init__(self, root):
        self.root = root
        self.out = root / "experiment"
        self.data = [_case(i) for i in range(6)]
        self.data[-1]["lineage"] = self.data[0]["lineage"]
        self.clients = []
        self.active = self.peak = 0
        self.reads = []
        self.deployed = []
        self.fail_reference = None
        self.bad = set()

    def cases(self, folder):
        assert folder == self.root / "fixture"
        return deepcopy(self.data)

    def _panel(self, cid):
        i = int(cid[-1])
        return {"base": 2.5 + i, "better": 0.5 + 0.2 * i, "other": 8 + i}

    def _check_lock(self, cid):
        # At the first read of ANY held-out value the entire group must be committed.
        test = int(cid[-1]) >= 3
        label = "test" if test else "source"
        wave = self.data[3:] if test else self.data[:3]
        locked = [_read(self.out / (d["id"] + ".locked.json")) for d in wave]
        assert _read(self.out / (label + "-lock.json")) == [trial.hashed(row) for row in locked]
        for row in locked:
            assert row["partition"] == label
            assert set(row["choices"]) == (
                {"initial", "control", "pooled", "gated"} if test else {"initial"}
            )
            assert not ({"receipt", "losses", "stats"} & row.keys())
        if not test:
            assert not (self.out / "test-lock.json").exists()

    def holdout(self, folder, cid):
        self._check_lock(cid)
        self.reads.append(("holdout", cid))
        return self._panel(cid)

    def reference(self, folder, cid):
        self._check_lock(cid)
        self.reads.append(("reference", cid))
        result = self._panel(cid)
        if cid == self.fail_reference:
            result["better"] += 0.5
        return result

    def client(self, **kwargs):
        assert kwargs == {"max_retries": 1, "timeout": 110}
        log = []
        self.clients.append(log)

        async def chat(messages, **params):
            assert params["temperature"] == 0 and params["_no_cache"] is True
            assert params["max_tokens"] == 4096 and params["max_retries"] == 1
            assert params["timeout"] == 110
            (schema,) = params["tools"]
            fields = schema["function"]["parameters"]
            assert fields["properties"]["choice"]["properties"]["method"]["enum"] == MENU
            assert set(fields["required"]) == {"choice", "operation", "probability"}
            assert [m.role for m in messages] == ["system", "user"]
            assert messages[0].content == trial.SYSTEM
            prompt = messages[-1].content
            (case,) = [c for c in self.data if c["description"] in prompt]
            cid = case["id"]
            assert not (self.out / (cid + ".json")).exists()
            assert "series" not in prompt and "attained_minimum" not in prompt
            if int(cid[-1]) < 3:
                assert not self.reads
            else:
                assert len(self.reads) == 6
                assert all(int(existing[-1]) < 3 for _, existing in self.reads)
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0)
            finally:
                self.active -= 1
            if "Additional evidence: " in prompt:
                packet = prompt.rsplit("Additional evidence: ", 1)[1].split("\n", 1)[0]
                packet = json.loads(packet)
                arm = "control" if packet is None else "pooled" if "projects" in packet else "gated"
            else:
                arm = "initial"
            log.append((cid, arm, prompt))
            if (cid, arm) in self.bad:
                return _answer(_pick("invalid_method"))
            return _answer(
                {
                    "initial": _pick(),
                    "control": _pick("other", 0.25),
                    "pooled": _pick("base", 0.4),
                    "gated": _pick("better", 0.8),
                }[arm]
            )

        return SimpleNamespace(chat=chat)

    async def run(self):
        await trial.run(self.root, self.out, "fixture")


@pytest.fixture
def experiment(tmp_path, monkeypatch):
    from core import bootstrap, llm, tool_registry
    from core.state import State
    from shared.tools.library.research_learning import research_learning

    x = _Experiment(tmp_path)

    def workspace(home, pid):
        assert Path(os.environ["HARNESS_FRAMEWORK_HOME"]) == home / "home"
        state = State.new("experiment", home / "runs", project_id=pid, tenant_id="fictional")
        state.actor_id = "runner"
        return state

    async def execute(name, state, **kwargs):
        assert name == "research_learning"
        if kwargs["operation"] == "measure":
            x.deployed.append((state.project_id, kwargs))
        return await research_learning(state, **kwargs)

    def no_network(*args, **kwargs):
        pytest.fail("The synthetic experiment must be offline")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(bootstrap, "bootstrap", lambda: None)
    monkeypatch.setattr(llm, "LLMClient", x.client)
    monkeypatch.setattr(tool_registry, "execute", execute)
    monkeypatch.setattr(trial, "workspace", workspace)
    monkeypatch.setitem(trial.TRACKS, "fixture", ("fixture", "fake loss", "ratio"))
    monkeypatch.setitem(sys.modules, "benchmarks.scientific_judgment.fixture", x)
    monkeypatch.chdir(Path(trial.__file__).resolve().parents[2])
    # setup() configures the process as a CLI command would. Restore it even on failure.
    with patch.dict(os.environ, {"HOME": str(tmp_path), "LLM_MODEL": "deepseek"}, clear=True):
        yield x


@pytest.mark.asyncio
async def test_two_waves_commit_every_arm_and_isolate_agents(experiment):
    x = experiment
    await x.run()
    assert x.peak == 2
    assert len(x.clients) == 6
    assert all(len({cid for cid, _, _ in log}) == 1 for log in x.clients)
    assert x.reads == [(part, f"site{i}") for i in range(6) for part in ("holdout", "reference")]
    assert [key for key, _ in x.deployed] == [f"fixture-site{i}" for i in range(6)]
    protocol = _read(x.out / "protocol.json")
    assert protocol["cases"] == trial.hashed(x.data)
    assert protocol["order"] == [c["id"] for c in x.data]
    assert protocol["n_source"] == 3
    assert {"trial.py", "PROTOCOL.md", "scientific_judgment.py"} <= protocol["hashes"].keys()
    expected = [
        ["initial"],
        ["initial"],
        ["initial"],
        ["initial", "control", "pooled", "gated"],
        ["initial", "gated", "pooled", "control"],
        ["initial", "control", "pooled"],
    ]
    cost = 0
    for i, (log, order) in enumerate(zip(x.clients, expected, strict=True)):
        cid = f"site{i}"
        lock = _read(x.out / f"{cid}.locked.json")
        result = _read(x.out / f"{cid}.json")
        assert all(result[k] == v for k, v in lock.items())
        assert [a for _, a, _ in log] == order
        assert [c["arm"] for c in lock["calls"]] == order
        assert all(c["valid"] for c in lock["calls"])
        assert _read(x.out / f"{cid}.calls.json") == lock["calls"]
        cost += sum(c["tokens"] for c in lock["calls"])
        initial = log[0][-1]
        assert lock["task"] == initial
        assert "transfer" not in initial and "candidate" not in initial
        assert "mean_relative_loss" not in initial
        visible = json.loads(initial.split("Local study: ")[1])
        assert visible["pilots"] == x.data[i]["pilots"]
        gate = lock["protocol"]["judgment"]["transfer"]
        for _, arm, text in log[1:]:
            prefix, packet = text.rsplit("Additional evidence: ", 1)
            assert prefix.startswith(initial + "\nYour independent first estimate: ")
            assert json.dumps(_pick(), sort_keys=True) in prefix
            assert (
                json.loads(packet)
                == {"control": None, "pooled": lock["pooled"], "gated": gate}[arm]
            )
        if i < 3:
            assert gate["independent"] == 0 and lock["pooled"] is None
            picked = _pick()
        elif i < 5:
            assert gate["independent"] == 3 and gate["candidate"] == "better"
            assert gate["action"] == "consider" and lock["pooled"]["projects"] == 3
            picked = _pick("better", 0.8)
        else:
            assert gate["independent"] == 2 and gate["action"] == "abstain"
            assert lock["pooled"]["projects"] == 2
            assert lock["coupled"] and lock["choices"]["gated"] == lock["choices"]["control"]
            picked = _pick("other", 0.25)
        assert x.deployed[i][1] == picked
        assert result["losses"] == x._panel(cid)
        assert result["stats"]["settled_forecasts"] == 1
        assert result["stats"]["decisions"] == 1
        assert len(result["receipt"]["pairs"]) == 2
        hit = picked["choice"]["method"] == "better"
        assert result["receipt"]["attained_minimum"] is hit
        assert result["receipt"]["brier"] == pytest.approx((picked["probability"] - hit) ** 2)
    assert cost == 14 * 17


def test_pool_excludes_lineage_normalizes_per_project_and_handles_zero():
    history = [
        {"lineage": "same", "losses": {"a": 10**6, "b": 0}},
        {"lineage": "donor1", "losses": {"a": 1, "b": 3}},
        {"lineage": "donor2", "losses": {"a": 300, "b": 100}},
        {"lineage": "donor3", "losses": {"a": 0, "b": 0}},
    ]
    assert trial.pooled(history[:1], {"lineage": "same"}) is None
    expected = trial.pooled(history, {"lineage": "same"})
    assert expected["projects"] == 3
    assert expected["mean_relative_loss"] == pytest.approx({"a": 2 / 3, "b": 2 / 3})


@pytest.mark.asyncio
async def test_bad_revisions_are_bounded_and_fallback_keeps_probability(experiment):
    x = experiment
    x.bad = {("site3", "gated"), ("site5", "control")}
    await x.run()
    for cid, failed in x.bad:
        row = _read(x.out / f"{cid}.json")
        attempts = [r for r in row["calls"] if r["arm"] == failed]
        assert len(attempts) == 2
        assert all(not r["valid"] for r in attempts)
        assert attempts[0]["prompt"] != attempts[1]["prompt"]
        assert row["choices"]["gated"] == row["choices"][failed] == row["choices"]["initial"]
        assert row["receipt"]["brier"] == pytest.approx(0.6**2)
        if failed == "control":
            assert row["coupled"] and all(r["arm"] != "gated" for r in row["calls"])
    assert sum(map(len, x.clients)) == 14 + len(x.bad)
    assert len(x.reads) == 12


@pytest.mark.asyncio
async def test_unresolved_initial_blocks_entire_test_wave(experiment):
    x = experiment
    x.bad = {("site4", "initial")}
    with pytest.raises(RuntimeError, match="unresolved initial"):
        await x.run()
    assert not (x.out / "test-lock.json").exists()
    assert not list(x.out.glob("site[345].json"))
    assert len(x.reads) == 6 and len(x.deployed) == 3
    assert Counter(arm for cid, arm, _ in x.clients[4] if cid == "site4") == {"initial": 2}
    assert not (x.out / "site4.locked.json").exists()
    attempts = _read(x.out / "site4.calls.json")
    assert [r["valid"] for r in attempts] == [False, False]
    assert sum(r["tokens"] for r in attempts) == 34
    # Other clients finish their independently budgeted calls before run() raises.
    assert x.active == 0
    for cid in ["site3", "site5"]:
        calls = _read(x.out / f"{cid}.calls.json")
        assert calls == _read(x.out / f"{cid}.locked.json")["calls"]
    completed = [r for p in x.out.glob("*.calls.json") for r in _read(p)]
    assert len(completed) == sum(map(len, x.clients)) == 12


@pytest.mark.asyncio
async def test_disagreement_blocks_scoring_and_further_transfer(experiment):
    x = experiment
    x.fail_reference = "site0"
    with pytest.raises(RuntimeError, match="independent calculation disagreed"):
        await x.run()
    assert x.reads == [("holdout", "site0"), ("reference", "site0")]
    assert (x.out / "source-lock.json").is_file()
    assert not (x.out / "site0.json").exists()
    assert not (x.out / "test-lock.json").exists()
    assert len(x.clients) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        _answer(_pick(), count=0),
        _answer(_pick(), count=2),
        _answer(_pick(), name="other_tool"),
        _answer({**_pick(), "operation": "forecast"}),
        _answer({**_pick(), "extra": "no"}),
        _answer({**_pick(), "choice": {"method": "base", "extra": "no"}}),
        _answer(_pick("unknown")),
        _answer(_pick(p=True)),
        _answer(_pick(p=1.01)),
        _answer(_pick(p=-0.1)),
        _answer(_pick(p=float("nan"))),
        _answer(_pick(p="0.3")),
    ],
    ids=[
        "no_call",
        "two_calls",
        "wrong_tool",
        "other_operation",
        "extra_arg",
        "extra_choice",
        "outside_menu",
        "bool",
        "too_large",
        "negative",
        "nan",
        "text_probability",
    ],
)
async def test_retry_uses_same_local_input_and_accounts_for_both_responses(bad, tmp_path):
    prompts = []
    audit = tmp_path / "fake.calls.json"
    answers = iter([bad, _answer(_pick("better", 1))])

    async def chat(messages, **kwargs):
        if prompts:
            (failed,) = _read(audit)
            assert failed["valid"] is False and failed["tokens"] == 17
        prompts.append(messages[-1].content)
        return next(answers)

    calls = []
    limiter = asyncio.Semaphore(1)
    result = await trial.ask(
        SimpleNamespace(chat=chat), limiter, "local pilot", MENU, calls, "initial", audit=audit
    )
    assert result == _pick("better", 1)
    assert _read(audit) == calls
    assert prompts[0] == "local pilot"
    assert prompts[1].startswith(prompts[0] + "\nRetry once")
    assert [c["valid"] for c in calls] == [False, True]
    assert all(c["arm"] == "initial" and c["model"] == "fake" for c in calls)
    assert calls[0]["prompt"] != calls[1]["prompt"]
    assert sum(c["tokens"] for c in calls) == 34
    assert not limiter.locked()


@pytest.mark.asyncio
async def test_context_shift_excludes_unrelated_sources_without_an_extra_call(experiment):
    x = experiment
    x.data[3]["context"] = {"climate": "dry"}
    await x.run()
    target = _read(x.out / "site3.json")
    transfer = target["protocol"]["judgment"]["transfer"]
    assert transfer["independent"] == 0 and transfer["action"] == "abstain"
    assert target["pooled"]["projects"] == 3
    assert target["coupled"] and target["choices"]["control"] == target["choices"]["gated"]
    assert [r["arm"] for r in target["calls"]] == ["initial", "control", "pooled"]
    assert len(x.reads) == 12


@pytest.mark.asyncio
async def test_no_existing_output_is_reused_or_overwritten(experiment):
    x = experiment
    x.out.mkdir()
    prior = x.out / "test-lock.json"
    prior.write_text("existing")
    with pytest.raises(FileExistsError):
        await x.run()
    assert prior.read_text() == "existing"
    assert not x.clients and not x.reads


@pytest.mark.asyncio
async def test_unexpected_provider_is_rejected_before_access(experiment):
    x = experiment
    os.environ["LLM_MODEL"] = "unplanned_provider"
    with pytest.raises(RuntimeError, match="wrong model"):
        await x.run()
    assert not x.clients and not x.reads


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["duplicate_id", "unequal_halves"])
async def test_invalid_split_rejected_before_requests(experiment, issue):
    x = experiment
    if issue == "duplicate_id":
        x.data[3]["id"] = x.data[0]["id"]
    else:
        x.data.pop()
    with pytest.raises((AssertionError, ValueError)):
        await x.run()
    assert not x.clients and not x.reads
