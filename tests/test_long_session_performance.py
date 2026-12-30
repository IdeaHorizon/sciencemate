"""Performance invariants for active sessions, independent of machine speed."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from core import ledger, research_issues, study_history, turn_timing
from core import research_state_reader as reader
from core import summarizer as sm
from core.context_lifecycle import project_long_request
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.progress_breaker import ProgressBreaker
from core.state import State


def save(root, version, scope):
    ledger.write_record(
        root,
        artifact_type="research_state",
        name="research_state",
        directory="plan",
        content=f"evidence-{version}",
        produced_by_node_type="analysis",
        produced_by_run_id="analysis-1",
        metadata={"version": version, "working_study_scope": scope},
    )


def test_only_requested_body_is_recovered_even_in_a_different_study(tmp_path, monkeypatch):
    state = SimpleNamespace(project_worktree=tmp_path)
    for i in range(1, 31):
        save(tmp_path, i, "a" if i < 29 else "b")
    seen = []
    original = ledger.RecordStore.body_for_save

    def body(store, head, row):
        seen.append(row["version"])
        if head.version == row["version"]:
            return original(store, head, row)
        return f"evidence-{row['version']}"

    monkeypatch.setattr(ledger.RecordStore, "body_for_save", body)
    monkeypatch.setattr(research_issues, "enabled", lambda state: True)
    monkeypatch.setattr(study_history, "working_study_scope", lambda state: "a")
    monkeypatch.setattr(research_issues, "working_study_scope", lambda state: "a")
    assert reader.latest(tmp_path, state=state)[1]["content"] == "evidence-28"
    assert seen == [28]
    assert reader.read_for_state(state, 9)["content"] == "evidence-9"
    assert reader.read_for_state(state)["available_versions"] == list(range(1, 29))
    assert reader.read_for_state(state, 30)["status"] == "error"
    assert len(reader.metadata_versions(state)) == 30
    assert seen == [28, 9, 28]
    monkeypatch.setattr(study_history, "working_study_scope", lambda state: "unknown")
    assert reader.latest(tmp_path, state=state) is None
    assert seen == [28, 9, 28]
    monkeypatch.setattr(research_issues, "enabled", lambda state: False)
    assert reader.latest(tmp_path)[1]["content"] == "evidence-30"
    assert seen[-1] == 30
    assert [r["content"] for r in reader.iter_records(tmp_path)] == [
        f"evidence-{i}" for i in range(1, 31)
    ]


def test_deferred_body_cannot_mix_in_a_new_head(tmp_path, monkeypatch):
    save(tmp_path, 1, "a")
    store = ledger.workspace_store(tmp_path)
    header, read = next(store.version_headers(reader.HEAD_STEM))
    save(tmp_path, 2, "a")
    monkeypatch.setattr(ledger.RecordStore, "_git_content", lambda *args: None)
    assert "content" not in header and header["version"] == 1
    assert read() is None
    assert reader.latest(tmp_path)[1]["content"] == "evidence-2"


class Encoder:
    def __init__(self):
        self.calls = 0

    def encode_ordinary(self, text):
        self.calls += 1
        if text == "bad":
            raise ValueError()
        return text


def test_counts_scoped_bounded_and_never_cache_failures(monkeypatch):
    encoder = Encoder()
    monkeypatch.setattr(sm, "_TIKTOKEN_ENC", encoder)
    monkeypatch.setattr(sm._TokenCounts, "max_entries", 2)
    monkeypatch.setattr(sm._TokenCounts, "max_bytes", 2 * sys.getsizeof("123"))
    with sm.token_count_scope():
        for t in ("a", "b", "a", "c", "b"):
            assert sm.estimate_text_tokens(t) == 1
        assert encoder.calls == 4
        for _ in range(2):
            assert sm.estimate_text_tokens("bad") == 3
            assert sm.estimate_text_tokens("abc" * 200) == 600
        assert encoder.calls == 8
        with sm.token_count_scope():
            sm.estimate_text_tokens("b")
        sm.estimate_text_tokens("b")
        assert encoder.calls == 9
        other = Encoder()
        monkeypatch.setattr(sm, "_TIKTOKEN_ENC", other)
        sm.estimate_text_tokens("b")
        assert other.calls == 1
    assert sm._counts.get() is None
    sm.estimate_text_tokens("b")
    assert other.calls == 2


@pytest.mark.asyncio
async def test_simultaneous_runs_do_not_share_text_or_counts(monkeypatch):
    encoder = Encoder()
    monkeypatch.setattr(sm, "_TIKTOKEN_ENC", encoder)

    async def run():
        with sm.token_count_scope():
            sm.estimate_text_tokens("same")
            await asyncio.sleep(0)
            sm.estimate_text_tokens("same")

    await asyncio.gather(run(), run())
    assert encoder.calls == 2


def test_long_view_only_replaces_verified_old_echoes(tmp_path, monkeypatch):
    state = State.new("analysis", tmp_path)
    harness = NodeHarness(node_type="analysis", max_context_tokens=1000000)
    monkeypatch.setattr(sm, "_TIKTOKEN_ENC", False)
    text = "confirmed " * 150

    def pair(i, **extra):
        name = "write_scratchpad"
        fn = {"name": name, "arguments": json.dumps({"content": text})}
        payload = {"board": text.strip(), "status": "success", "revision": i, **extra}
        return [
            LLMMessage(role="assistant", tool_calls=[{"id": str(i), "function": fn}]),
            LLMMessage(role="tool", tool_call_id=str(i), name=name, content=json.dumps(payload)),
        ]

    msgs = [
        *pair(1),
        *pair(2, status="error"),
        *pair(3, board="different"),
        *pair(4, outcome="unknown", do_not_resubmit=True),
        *pair(5),
        *pair(6),
        *pair(7),
    ]

    def project():
        return project_long_request(harness, state, msgs, output_tokens=4096)

    assert project() is msgs
    msgs.insert(0, LLMMessage(role="user", content="x" * 70000))
    rendered = project()
    assert len(rendered) == len(msgs)
    assert all(m is msgs[i] for i, m in enumerate(rendered) if i != 2)
    assert json.loads(msgs[2].content)["board"] == text.strip()
    assert json.loads(rendered[2].content)["board"] == {
        "exact_copy_of_preceding_call_argument": "content.strip()"
    }
    assert json.loads(rendered[2].content)["revision"] == 1
    msgs[2].origin = "caller"
    assert project() is msgs


def test_same_action_warns_without_killing_trials_and_ignores_new_results(tmp_path):
    state = State.new("analysis", tmp_path)
    breaker = ProgressBreaker()

    def check(i, text, **extra):
        return breaker.record(
            state,
            text,
            records=[
                dict(
                    name="measure",
                    args={"sample": 1},
                    result=dict(status="success", data=i, **extra),
                )
            ],
        )

    for i in range(15):
        decision = check(i, "same")
        assert not decision.should_abort and not decision.should_warn
    repeated = [check(99, str(i)) for i in range(12)]
    assert repeated[2].should_warn and repeated[2].cycle_period == 1
    assert not any(d.should_abort for d in repeated)
    assert not any(check(1, str(i), state="running").cycle_period for i in range(12))
    for i in range(12):
        state.hook_state["_project_workspace_fingerprint"] = str(i)
        assert not check(77, str(i)).should_warn


def test_turn_timing_is_disjoint_and_flushed_on_interruption(monkeypatch):
    events = []
    state = SimpleNamespace(
        append_transcript=lambda name, **payload: events.append((name, payload))
    )
    monkeypatch.setattr(
        turn_timing, "monotonic", iter([0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 12]).__next__
    )
    with pytest.raises(asyncio.CancelledError), turn_timing.TurnTiming(state) as timer:
        timer.begin(1)
        for phase in ["workspace", "context", "model", "tools", "child", "other"]:
            timer.switch(phase)
        timer.begin(2)
        timer.switch("model")
        raise asyncio.CancelledError()
    assert len(events) == 2 and events[0][0] == "turn_timing"
    assert events[0][1]["elapsed_ms"] == 8000
    assert events[0][1]["child_ms"] == 1000 and events[0][1]["model_ms"] == 2000
    assert events[1][1]["interrupted"] and events[1][1]["model_ms"] == 2000
    for _, row in events:
        assert row["elapsed_ms"] == sum(
            v for k, v in row.items() if k.endswith("_ms") and k != "elapsed_ms"
        )


@pytest.mark.asyncio
async def test_timings_and_count_scope_reach_actual_loop_and_cleanup(tmp_path):
    from core.agent_loop import run_loop
    from core.bootstrap import bootstrap
    from core.llm import LLMResponse

    bootstrap()
    state = State.new("analysis", tmp_path)
    harness = NodeHarness(node_type="analysis", tools=["list_artifacts"], max_turns=4)

    class Chat:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            assert sm._counts.get() is not None
            await asyncio.sleep(0.001)
            if self.calls == 1:
                return LLMResponse(
                    content="verify",
                    finish_reason="tool_calls",
                    usage={},
                    tool_calls=[
                        {
                            "id": "read",
                            "type": "function",
                            "function": {"name": "list_artifacts", "arguments": "{}"},
                        }
                    ],
                )
            return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})

    result = await run_loop(harness, state, [LLMMessage(role="user", content="go")], Chat())
    assert result.status == "completed"
    assert sm._counts.get() is None
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    rows = [row for row in events if row["event"] == "turn_timing"]
    assert [r["turn"] for r in rows] == [1, 2]
    assert all(r["model_ms"] > 0 and r["context_ms"] > 0 for r in rows)
    assert rows[0]["tools_ms"] > 0 and rows[1]["tools_ms"] == 0
    assert all(r["child_ms"] == 0 for r in rows)
