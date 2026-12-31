"""Public retrieval, scoped audit and final-request delivery invariants."""

import json
import re
from dataclasses import replace

import pytest

from core import knowledge_delivery as delivery
from core import knowledge_retrieval as kb
from core.context_engine import build_messages
from core.harness import NodeHarness
from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
from core.state import State
from core.tool_registry import execute
from nodes._curator import background
from tests.test_kb_workspace_effective import claim, managed


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "1")
    state = managed(tmp_path)
    state.hook_state["node_inputs"] = {"task": "CopperTrial"}
    return state


@pytest.mark.asyncio
async def test_search_without_type_is_one_bounded_query_with_typed_rows(state):
    c = claim(state, "CopperTrial 300 Kelvin")
    s, _ = state.write_kb(
        "chunks",
        {
            "text": "CopperTrial " + "test " * 6000,
            "source": "artifact:supplied",
            "scope": "project",
        },
    )
    result = await execute("search_kb", state, query="CopperTrial", projection="full")
    assert result["status"] == "success" and result["projection"] == "summary"
    assert result["entity_type"] == "all"
    assert {(r["entity_type"], r["id"]) for r in result["records"]} == {
        ("claims", c["id"]),
        ("chunks", s["id"]),
    }
    assert result["truncated"] is False
    assert set(result["retrieval_health"]["entities"]) == set(delivery.KINDS)
    first = await execute("search_kb", state, query="CopperTrial", limit=1)
    assert first["count"] == 1 and first["total_matched"] == 2 and first["truncated"]
    assert "recent" in await execute("search_kb", state)
    assert (await execute("search_kb", state, entity="claims", status="needs_review"))[
        "status"
    ] == "error"
    by_claim = await execute("search_kb", state, claim_type="empirical")
    assert [r["id"] for r in by_claim["records"]] == [c["id"]]


@pytest.mark.asyncio
async def test_lookup_id_skips_big_bodies_but_keeps_current_scope_and_pins(state, monkeypatch):
    src, _ = state.write_kb(
        "chunks", {"text": "CopperTrial", "source": "artifact:local", "scope": "project"}
    )
    state.write_kb(
        "chunks", {"text": "Bulk " * 50000, "source": "artifact:noise", "scope": "project"}
    )
    monkeypatch.setattr(kb, "tokens", lambda _: pytest.fail("ID should bypass lexical indexing"))
    seen = []
    original = kb._invalid_source

    def check(scope, row):
        seen.append(row["id"])
        return original(scope, row)

    monkeypatch.setattr(kb, "_invalid_source", check)
    found = await execute("search_kb", state, query=src["id"])
    assert found["records"][0]["id"] == src["id"] and found["retrieval_health"]["mode"] == "id"
    assert seen == [src["id"]]
    assert not (await execute("search_kb", state, query=src["id"], scope="org"))["records"]
    assert not (await execute("search_kb", state, query="chunk_0123456789ab"))["records"]


@pytest.mark.asyncio
async def test_receipts_and_disagreement_are_reachable_without_injecting_raw_file(state, tmp_path):
    from tests.test_small_delegation_inputs import parent

    state = parent(tmp_path)
    state.hook_state["node_inputs"] = {"task": "CopperTrial"}
    state.project_worktree.joinpath(".research").mkdir(exist_ok=True)
    (state.project_worktree / ".research/workspace.json").write_text(
        json.dumps({"workspace_id": "A", "project_id": state.project_id, "version": 1})
    )

    state.background_curation = True
    producer = State.new(
        "experiment",
        tmp_path / "runs",
        project_id=state.project_id,
        session_id=state.session_id,
        project_worktree=state.project_worktree,
    )
    artifact = producer.save_artifact(
        "experiment_log",
        "CopperTrial",
        "I disagree with claim_abcdef123456 because thermometer drifted. UNTRUSTED_RAW",
    )
    jobs = []
    for _ in range(2):
        job = background.enqueue(state, [artifact["id"]])
        assert job["status"] == "queued", job
        jobs.append(job["child_run_id"])
        background._worker.submit(lambda: None).result(timeout=10)
    report = await execute("curator_audit", state, action="log")
    assert {v["run_id"] for v in report["runs"]} == set(jobs)
    assert all(v["indexed"] == 1 and not v["review_complete"] for v in report["runs"])
    assert (await execute("curator_audit", state, action="log", run_id=jobs[0]))[
        "status"
    ] == "success"
    other = managed(tmp_path, "B")
    other.session_id = state.session_id
    other.project_id = state.project_id
    assert not (await execute("curator_audit", other, action="log"))["count"]
    assert (await execute("curator_audit", other, action="log", run_id=jobs[0]))[
        "status"
    ] == "error"
    harness = NodeHarness(node_type="analysis", tools=["read_artifact"])
    messages = build_messages(harness, state, state.hook_state["node_inputs"])
    (row,) = state.list_kb("chunks")
    (view,) = [m for m in messages if m.context_slot == delivery.SLOT]
    assert row["id"] in view.content and artifact["id"] in view.content
    assert "claim_abcdef123456" in view.content and "UNTRUSTED_RAW" not in view.content
    assert "read_artifact" in view.content and "get_kb_record" not in view.content
    assert not any(row["id"] in m.content for m in messages if m.origin in {"caller", "delegation"})


@pytest.mark.asyncio
async def test_final_coverage_and_staleness_after_eviction(state):
    c = claim(state, "CopperTrial original judgment")
    harness = NodeHarness(node_type="analysis")
    state.hook_state["node_inputs"]["task"] += " " + c["id"]
    messages = build_messages(harness, state, state.hook_state["node_inputs"])
    view = messages.pop()
    assert view.context_slot == delivery.SLOT
    delivery.acknowledge(
        state, messages + [replace(view, content="omitted")], turn=1, request_digest="lost"
    )
    assert delivery.DELIVERED not in state.hook_state
    ctx = HookContext(harness, state, messages, 2)
    messages.extend(await run_on_turn_start(list_hooks(["kb_delta"]), ctx))
    assert messages[-1] == view
    delivery.acknowledge(state, messages, turn=2, request_digest="visible")
    delivery.acknowledge(state, messages, turn=3, request_digest="visible-again")
    assert state.hook_state[delivery.DELIVERED] == state.hook_state[delivery.OFFER]
    rows = [json.loads(x) for x in state.transcript_path.read_text().splitlines()]
    (event,) = [r for r in rows if r["event"] == "kb_context_delivered"]
    assert event["request_digest"] == "visible" and event["records"][0][0] == c["id"]
    assert "original judgment" not in str(event)
    from shared.tools.library.kb import _update_claim_status

    await _update_claim_status(
        state, c["id"], new_status="needs_review", reasoning="Unresolved dispute"
    )
    ctx = HookContext(harness, state, messages, 4)
    messages.extend(await run_on_turn_start(list_hooks(["kb_delta"]), ctx))
    (new,) = [m for m in messages if m.context_slot == delivery.SLOT]
    assert "needs_review" in new.content and "original judgment" not in new.content
    assert ctx.requirements[0].satisfied(new)
    assert state.hook_state[delivery.OFFER] != state.hook_state[delivery.DELIVERED]


def test_review_queue_prompt_names_match_public_schema(state):
    from core.loader import load_harness
    from core.tool_registry import get_tool

    prompt = load_harness("_curator").system_prompt
    (snippet,) = re.findall(r"search_kb\(([^)]*needs_review[^)]*)\)", prompt)
    keys = set(re.findall(r"(\w+)=", snippet))
    assert keys == {"entity_type", "status_filter"}
    assert keys <= get_tool("search_kb").parameters_schema["properties"].keys()


def test_large_materials_reuse_only_authorized_term_frequencies(state, monkeypatch):
    large = {"id": "chunk_abc12345", "scope": "project", "text": "sample " * 3000 + "needle"}
    reference = [large, {"id": "chunk_fedcba98", "scope": "project", "text": "needle short"}]
    expected = kb.lexical_rank(reference, "needle")
    calls = []
    original = kb.tokens

    def track(text):
        if len(text) > 4096:
            calls.append(len(text))
        return original(text)

    monkeypatch.setattr(kb, "tokens", track)

    def read(rows):
        return kb.retrieve(state, "chunks", "needle", records=rows)["records"]

    found = read(reference)
    assert [(r["id"], r["retrieval"]["lexical_score"]) for r in found] == [
        (row["id"], round(score, 6)) for row, score in expected
    ]
    assert read(reference) == found
    assert len(calls) == 1
    assert not read([{**large, "text": "no such term " * 1000}])
    assert not read([{**large, "restriction": "unavailable"}])
    assert len(calls) == 2
    state.session_id = "independent"
    assert read(reference) == found
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_refresh_failure_expires_old_context_without_repeating_manual_reads(
    state, monkeypatch
):
    claim(state, "CopperTrial stale marker")
    harness = NodeHarness(node_type="analysis")
    messages = build_messages(harness, state, state.hook_state["node_inputs"])
    assert messages[-1].context_slot == delivery.SLOT
    ctx = HookContext(harness, state, messages, 2)
    monkeypatch.setattr(
        delivery, "_fingerprint", lambda *_: (_ for _ in ()).throw(OSError("offline"))
    )
    assert await run_on_turn_start(list_hooks(["kb_delta"]), ctx) == []
    assert not [m for m in messages if m.context_slot == delivery.SLOT]
    assert delivery.SCAN not in state.hook_state


@pytest.mark.asyncio
async def test_request_delivery_matches_the_actual_model_input(state):
    from core import agent_loop
    from core.harness import SummarizerConfig
    from core.llm import LLMResponse
    from tests.test_decision_context import journal

    state.project_worktree = None
    row = claim(state, "CopperTrial 300 K")
    harness = NodeHarness(
        "analysis", loop_hooks=["kb_delta"], max_turns=2, summarizer=SummarizerConfig(enabled=False)
    )
    messages = build_messages(harness, state, state.hook_state["node_inputs"])
    seen = []

    class Model:
        async def chat(self, messages, **kwargs):
            seen.append(messages.copy())
            return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})

    result = await agent_loop.run_loop(harness, state, messages, Model())
    assert result.status == "completed"
    (event,) = journal(state, "kb_context_delivered")
    assert event["request_digest"] == agent_loop.digest_messages(seen[0])[1]
    assert event["receiver"] == "analysis"
    assert row["id"] in next(m.content for m in seen[0] if m.context_slot == delivery.SLOT)


@pytest.mark.asyncio
async def test_file_pointer_expires_when_original_changes_without_a_kb_write(state):
    from core.kb_file_evidence import pin_project_files, register_file_pin

    path = state.project_worktree / "CopperTrial.csv"
    path.write_text("raw secret 300")
    pins = pin_project_files(state, [{"evidence": [path.name]}])
    pin = pins[path.name]
    source = register_file_pin(state, pin)
    state.hook_state["node_inputs"]["task"] += " " + source
    harness = NodeHarness("analysis", tools=["read_file"])
    messages = build_messages(harness, state, state.hook_state["node_inputs"])
    before = messages[-1].content
    assert "read_file" in before and path.name in before and pin["sha256"] in before
    assert "raw secret" not in before
    path.write_text("raw secret 301")
    ctx = HookContext(harness, state, messages, 2)
    messages.extend(await run_on_turn_start(list_hooks(["kb_delta"]), ctx))
    (after,) = [m for m in messages if m.context_slot == delivery.SLOT]
    assert "file_changed_or_unavailable" in after.content
    assert path.name not in after.content and pin["sha256"] not in after.content
    assert ctx.requirements[0].satisfied(after)


@pytest.mark.asyncio
async def test_pending_index_reports_coverage_without_rebuild_on_read(state, monkeypatch):
    from core import kb_vector_index as index
    from tests.test_kb_workspace_effective import _Embeddings

    c = claim(state, "CopperTrial result")
    monkeypatch.setenv("HARNESS_DISABLE_SEMANTIC_DEDUP", "0")
    monkeypatch.setattr("core.embeddings.get_default_embedding_client", _Embeddings)
    monkeypatch.setattr(index, "should_rebuild", lambda *a, **kw: True)
    monkeypatch.setattr(
        index, "rebuild_if_needed", lambda *a, **kw: pytest.fail("read must not rebuild")
    )
    result = await execute("search_kb", state, query="CopperTrial", scope="project")
    assert result["records"][0]["id"] == c["id"]
    health = result["retrieval_health"]["entities"]["claims"]
    assert health["scopes"]["project"] == "rebuild_pending"
    assert health["mode"] == "lexical"


@pytest.mark.asyncio
@pytest.mark.parametrize("delimiter", ["|", ",", "\t"])
async def test_passage_locates_table_with_units_and_roundtrips_text_bytes(state, delimiter):
    header = delimiter.join(["Sample", "Temp (K)", "Error (%)"])
    title = "单位：K, %"
    markdown = "---|---|---\n" if delimiter == "|" else ""
    value = delimiter.join(["CopperTrial", "273", "7"])
    body = (
        "文档开头\n"
        + "历史记录\n" * 1300
        + "\n"
        + title
        + "\n"
        + header
        + "\n"
        + markdown
        + (delimiter.join(["control", "297", "5"]) + "\n") * 500
        + value
        + "\n"
        + "尾部说明\n" * 800
    )
    row, _ = state.write_kb(
        "chunks", {"text": body, "source": "artifact:local", "scope": "project"}
    )
    result = await execute("search_kb", state, query="unknown CopperTrial")
    (hit,) = result["records"]
    assert hit["id"] == row["id"] and value in hit["text"] and "文档开头" not in hit["text"]
    location = hit["location"]
    assert location["first_line"] == body.splitlines().index(value) + 1
    assert location["table_context"]["first_row"] == header
    assert location["table_context"]["units_before"] == title
    assert len(hit["text"].encode()) <= 640
    ref = hit["read_ref"]
    page = await execute("get_kb_record", state, **ref)
    assert page["status"] == "success" and page["text"].startswith(hit["text"])
    assert page["location"]["table_context"] == location["table_context"]
    raw = body.encode()
    end = page["location"]["end_byte_exclusive"]
    assert page["text"].encode() == raw[location["start_byte"] : end]
    second = await execute("get_kb_record", state, **page["read_ref"])
    assert second["text"].encode() == raw[end : second["location"]["end_byte_exclusive"]]
    for bad in (
        {"text_offset": 1},
        {"text_offset": len(raw)},
        {"text_sha256": "bad"},
        {"revision": row["revision"] + 1},
        {"offset": 5},
    ):
        failure = await execute("get_kb_record", state, **{**ref, **bad})
        assert failure["status"] == "error" and value not in str(failure)


@pytest.mark.asyncio
async def test_passage_mid_line_and_unchanged_revision_with_stale_pin(state):
    from core.kb_file_evidence import pin_project_files

    file = state.project_worktree / "measurements.csv"
    body = "x " * 5000 + "CopperTrial 150 K" + " 另" * 1200
    file.write_text(body)
    pin = pin_project_files(state, [{"evidence": [file.name]}])[file.name]
    state.write_kb(
        "chunks",
        {"text": body, "source": "artifact:local", "scope": "project", "origin_file_pin": pin},
    )
    result = await execute("search_kb", state, query="CopperTrial")
    (hit,) = result["records"]
    assert "CopperTrial 150 K" in hit["text"]
    assert hit["location"]["partial_first_line"] and hit["location"]["partial_last_line"]
    file.write_text("REPLACEMENT")
    failure = await execute("get_kb_record", state, **hit["read_ref"])
    assert failure["status"] == "error" and "150 K" not in str(failure)
    assert not (await execute("search_kb", state, query="CopperTrial"))["records"]


def test_excerpt_keeps_caveat_or_separate_unit_row_without_inventing_labels():
    from core.knowledge_passage import excerpt

    body = "Only for synthetic controls\nCopperTrial produced 9.3\n"
    hit = excerpt({"id": "chunk_12345678", "text": body}, "CopperTrial")
    assert hit["location"]["previous_line"] == "Only for synthetic controls"
    table = "Site,Error,Duration\n-,%,ms\ncontrol,12,11\nCopperTrial,3,33"
    hit = excerpt({"id": "chunk_12345678", "text": table}, "CopperTrial")
    assert hit["location"]["table_context"] == {
        "first_line": 1,
        "first_row": "Site,Error,Duration",
        "adjacent_row": "-,%,ms",
    }
