import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core import learning_review as c
from core.research_learning import Notebook
from core.review_receipts import complete
from core.state import State


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    state = State.new("analysis", tmp_path / "runs", project_id="A")
    book = Notebook(state)
    obs = c.observation(book, "src", {"lesson": "interval=2"})
    return state, book, obs


def test_one_lease_bound_retry_and_recovery(setup):
    state, book, obs = setup
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(r["new"] for r in pool.map(lambda _: c.queue(book, [obs]), range(60))) == 1
    assert not c.lease(book, now=100, daily_tokens=0)
    first = c.lease(book, now=100, daily_tokens=3 * c._RESERVE)
    assert not c.lease(book, now=110, daily_tokens=3 * c._RESERVE)
    second = c.lease(Notebook(state), now=281, daily_tokens=3 * c._RESERVE)
    assert second["attempt"] == 2
    with pytest.raises(RuntimeError):
        c.close_job(book, first, "ready", {}, now=282)
    assert c.close_job(book, second, "ready", {}, now=282) == "ready"
    assert not c.lease(book, now=320, daily_tokens=3 * c._RESERVE)
    last = c.lease(book, now=355, daily_tokens=3 * c._RESERVE)
    assert c.close_job(book, last, "ready", {}, now=360) == "failed"
    assert not c.lease(book, now=1000, daily_tokens=5 * c._RESERVE)


def test_queue_has_limit_and_no_self_generation(setup):
    _, book, obs = setup
    with pytest.raises(ValueError):
        c.queue(book, [obs, obs], mode="synthesize")
    for i in range(20):
        assert c.queue(book, [c.observation(book, str(i), {"n": i})])["new"]
    assert c.queue(book, [obs])["status"] == "deferred"


class Model:
    calls = 0
    response = {"action": "test", "finding": "interval=2", "boundary": "hourly", "check": "grid"}

    def spawn_silent(self):
        return self

    async def chat(self, messages, **kw):
        assert self.priority == "low" and "tools" not in kw and kw["max_retries"] == 0
        self.calls += 1
        return SimpleNamespace(content=json.dumps(self.response), usage={"total_tokens": 500})


@pytest.mark.asyncio
async def test_read_only_worker_and_manual_review(setup):
    state, book, obs = setup
    model = Model()
    c.queue(book, [obs])
    result = await c.work_once(state, model, daily_tokens=9000)
    assert result["status"] == "proposed" and not complete(result)
    assert not book.retrieve("test", {})["records"]
    (change,) = c.pending_changes(book)
    with pytest.raises(ValueError):
        c.decide_change(state, change["id"], expected="wrong", actor="owner", accept=True)
    accepted = c.decide_change(
        state, change["id"], expected=change["approval_digest"], actor="owner", accept=True
    )
    assert accepted == model.response and not c.pending_changes(book)
    assert not c.queue(book, [obs])["new"]
    await c.work_once(state, model, daily_tokens=9000)
    assert model.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["oversize", "none", "invalid", "budget", "synthesis"])
async def test_worker_refuses_unknown_and_never_spends_with_zero_budget(setup, case):
    state, book, obs = setup
    m = Model()
    if case == "oversize":
        obs = c.observation(book, "huge", {"text": "x" * 4300})
    if case == "none":
        m.response = {"action": "none"}
    if case == "invalid":
        m.response = {"action": "activate"}
    if case == "synthesis":
        c.queue(book, [obs, c.observation(book, "two", {"data": 5})], mode="synthesize")
    else:
        c.queue(book, [obs])
    out = await c.work_once(state, m, daily_tokens=0 if case == "budget" else 9000)
    assert (
        out["status"]
        == {
            "oversize": "blocked",
            "invalid": "blocked",
            "budget": "skipped",
            "none": "unchanged",
            "synthesis": "proposed",
        }[case]
    )
    assert m.calls == int(case not in ("budget", "oversize"))


def test_missing_tenant_actor_skips_question_review_but_keeps_frozen_ledger(monkeypatch, tmp_path):
    from tests.test_small_delegation_inputs import parent

    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HARNESS_FRAMEWORK_USER_ID", raising=False)
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "0")
    state = State.new(
        "analysis", tmp_path / "runs", project_id="short-inputs",
        tenant_id="personal", project_worktree=parent(tmp_path).project_worktree,
    )
    book = Notebook(state)
    record = state.save_artifact("analysis_report", "evidence", "interval=2")
    state.mark_frozen(record["id"])
    assert c.queue_questions(state, book) == 0
    c.kick(state, Model(), {"artifacts": state.list_artifacts(own_only=True)})
    job = c.lease(book, daily_tokens=c._RESERVE, now=time.time())
    assert job and job["payload"] == [c.artifact(state, record["id"])]


@pytest.mark.asyncio
async def test_frozen_artifact_schedule_and_recover(monkeypatch, tmp_path):
    from tests.test_small_delegation_inputs import parent

    state = parent(tmp_path)
    model = Model()
    record = state.save_artifact("analysis_report", "evidence", "interval=2")
    state.mark_frozen(record["id"])
    summary = {"artifacts": state.list_artifacts(own_only=True)}
    c.kick(state, model, summary)
    assert not model.calls
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "0")
    c.kick(state, model, summary)
    assert not model.calls
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "9000")
    c.kick(state, model)
    await asyncio.gather(*c._ACTIVE)
    assert model.calls == 1, summary
    assert c.pending_changes(Notebook(state))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quote,expected",
    [
        (None, "blocked"),
        ("interval=1", "blocked"),
        ("inter", "blocked"),
        ("interval=2", "proposed"),
    ],
)
async def test_evidence_must_quote_checked_source_without_copying_quote(setup, quote, expected):
    state, book, obs = setup
    model = Model()
    model.response = dict(model.response, action="evidence", support=quote)
    c.queue(book, [obs])
    result = await c.work_once(state, model, daily_tokens=9000)
    assert result["status"] == expected
    assert all("support" not in p["suggestion"] for p in c.pending_changes(book))
    assert not book.retrieve("test", {})["records"]
