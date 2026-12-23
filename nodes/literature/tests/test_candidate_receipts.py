import json
from types import SimpleNamespace

import pytest

from core.agent_loop import run_loop
from core.harness import NodeHarness
from core.llm import LLMResponse
from core.state import State
from nodes.literature.tools import academic_tool as tool
from nodes.literature.tools import archive_papers, reading


def reply(name=None, /, **args):
    calls = [] if name is None else [{"id": name + "-" + str(args.get("query")), "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}]
    return LLMResponse(content="" if calls else "done", tool_calls=calls,
                       finish_reason="tool_calls" if calls else "stop", usage={})


@pytest.mark.asyncio
async def test_last_model_edit_does_not_leave_the_survey_detached(tmp_path):
    from shared.tools import builtin  # noqa: F401
    from nodes.literature import hooks  # noqa: F401
    state = State.new("literature", tmp_path)
    index = state.save_artifact(artifact_type="literature_index", name="one", content='{"papers": []}')
    first = await reading.save_reading(state, index["id"], "one", [], synthesis="No papers screened yet.")

    class Edit:
        async def chat(self, messages, **kwargs):
            if not any(m.role == "tool" for m in messages):
                return reply("save_artifact", artifact_type="survey_report", name="one",
                             content="All articles were read in full.")
            return reply()

    harness = NodeHarness(node_type="literature", max_turns=3, tools=["save_artifact"],
                          loop_hooks=["literature_review"])
    run = await run_loop(harness, state, [], Edit())
    assert run.status == "completed"
    report = state.read_artifact(first["report"])
    assert report["metadata"]["reading_index"] == index["id"]
    assert "No papers screened yet." in report["content"] and "read in full" not in report["content"]
    draft = state.read_artifact(index["id"])["metadata"]["survey_draft"]
    assert state.artifact_version(draft["id"], draft["version"])["content"] == "All articles were read in full."


@pytest.mark.asyncio
async def test_archive_recovers_only_a_unique_delivered_identifier_in_this_run(tmp_path, monkeypatch):
    state = State.new("literature", tmp_path / "runs")
    monkeypatch.setattr(archive_papers, "paper_cache_dir", lambda: str(tmp_path))
    def collect(record, *args, **kwargs):
        return dict(record, fulltext_status="unavailable", reading_state="metadata_only")

    monkeypatch.setattr(archive_papers, "_archive_one", collect)
    paper = dict(title="An independent article", year=2024, authors=["First Author"])
    match = dict(paper, authors="First Author, Second", doi="10.48550/arxiv.2410.00001",
                 source="arxiv", url="http://arxiv.org/abs/2410.00001v2", pdf_url="https://other.invalid/file")
    hit = tool.first_page(state, "one", [match, dict(match, title="Unseen", doi="10.1234/unseen")], {}, 1)

    async def archived(name, row):
        result = await archive_papers._archive_papers(state, json.dumps([row]), name)
        return reading._manifest(state, result["artifact_id"])["papers"][0]
    found = await archived("ok", paper)
    assert found.get("doi") == match["doi"]
    assert found["url"] == "https://arxiv.org/abs/2410.00001v2" and not found.get("pdf_url")
    assert found["identifier_receipt"] == {"search_id": hit["search_id"], "candidate_index": 0}
    for i, fields in enumerate([{"year": 2000}, {"authors": ["Other"]}, {"title": "Unseen"},
                                {"url": "https://arxiv.org/abs/2410.00002"}]):
        assert not (await archived(f"mismatch-{i}", dict(paper, **fields))).get("doi")
    tool.first_page(state, "two", [dict(paper, doi="10.1234/other")], {}, 1)
    assert not (await archived("ambiguous", paper)).get("doi")


@pytest.mark.asyncio
async def test_automatic_refresh_keeps_a_previously_frozen_package_at_its_reviewed_version(tmp_path):
    from nodes.literature.tools.finalize_evidence_package import _finalize_evidence_package

    state = State.new("literature", tmp_path)
    idx = state.save_artifact(artifact_type="literature_index", name="ab", content='{"papers": []}')["id"]
    await reading.save_reading(state, idx, "ab", [], synthesis="First review.")
    frozen = await _finalize_evidence_package(state, "fixed", ["x"], [], "First.", reading_index_id=idx)
    state.mark_frozen(frozen["artifact_id"], {})
    before = state.read_artifact(frozen["artifact_id"])
    current = await _finalize_evidence_package(state, "active", ["x"], [], "First.", reading_index_id=idx)
    updated = await reading.save_reading(state, idx, "ab", [], synthesis="New evidence.")
    assert updated["updated_packages"] == [current["artifact_id"]]
    assert state.read_artifact(frozen["artifact_id"]) == before
    assert "New evidence." in state.read_artifact(current["artifact_id"])["content"]


@pytest.mark.asyncio
async def test_new_name_referring_to_the_same_reading_index_cannot_fork_the_review(tmp_path):
    from core import loop_hooks
    from nodes.literature import hooks  # noqa: F401
    from nodes.literature.tools.finalize_evidence_package import _finalize_evidence_package

    state = State.new("literature", tmp_path)
    idx = state.save_artifact(artifact_type="literature_index", name="one", content='{"papers": []}')["id"]
    first = await reading.save_reading(state, idx, "one", [], synthesis="Comparison unknown.")
    result = await _finalize_evidence_package(state, "review", ["one"], [], "Unknown.", reading_index_id=idx)
    draft = f"Based on `{idx}`, all trials succeeded."
    args = dict(artifact_type="survey_report", name="other_name", content=draft)
    alias = state.save_artifact(**args)["id"]
    notes = state.save_artifact(artifact_type="survey_report", name="notes", content="Personal notes.")["id"]
    context = loop_hooks.HookContext(None, state, [], 1, tool_call_records=[
        {"name": "save_artifact", "args": args}])
    hooks._review_edits(context)
    for answer in ("Comparison unknown.", "Different evidence."):
        if answer.startswith("Different"):
            await reading.save_reading(state, idx, "one", [], synthesis=answer)
        ref = state.read_artifact(first["report"])
        other = state.read_artifact(alias)
        assert answer in ref["content"] and other["content"] == ref["content"]
        assert state.read_artifact(notes)["content"] == "Personal notes."
        bundle = json.loads(state.read_artifact(result["artifact_id"])["content"])
        record, = bundle["survey"]["alternate_drafts"]
        assert record["id"] == alias and state.artifact_version(alias, record["version"])["content"] == draft
        assert bundle["survey"]["content_hash"] == other["content_hash"]


@pytest.mark.asyncio
@pytest.mark.parametrize("continued", [False, True])
async def test_model_gets_candidate_and_can_reread_after_reranking(tmp_path, monkeypatch, continued):
    state = State.new("literature", tmp_path)
    rows = [{"title": "材料" * 3000, "doi": "10.1234/long"}, {"title": "Second"},
            {"title": "Independent target", "doi": "10.1234/target", "abstract": "Uses the requested method.",
             "score": 76, "score_breakdown": {"relevance": 76}}]
    calls = []

    async def search(state, query, **_):
        papers = rows if not calls else [rows[2], rows[0], rows[2]]
        calls.append(query)
        return tool.first_page(state, query, papers, {"strategy_diagnostics": {"direct_query": True},
            "source_counts": {"crossref": 3}, "unavailable_sources": ["arxiv"]}, 25)
    monkeypatch.setattr(tool, "search", search)
    monkeypatch.setattr(archive_papers, "paper_cache_dir", lambda: str(tmp_path / "papers"))
    monkeypatch.setattr(archive_papers, "_archive_one", lambda p, *_, **kw: dict(
        p, fulltext_status="unavailable", reading_state="metadata_only"))

    class Reader:
        async def chat(self, messages, **kwargs):
            results = [m for m in messages if m.role == "tool"]
            if not results:
                return reply("search_papers", query="q1")
            payload = json.loads(results[-1].content)
            assert len(results[-1].content.encode()) <= 4096
            if len(calls) == 1 and results[-1].name == "search_papers":
                self.first = payload["search_id"]
                page = payload["record_page"]
                assert page["oversized_field"] == "/papers/0" and page["rows"] == []
                assert "arxiv" in str(payload["coverage"])
                if not continued:
                    return reply("search_papers", query="q2")
                return reply("read_tool_result", result_ref=page["result_ref"],
                             record_offset=page["next_record_offset"])
            if results[-1].name == "read_tool_result":
                page = payload["record_page"]
                assert page["rows"][-1] == [2, "Independent target", None, 2]
                return reply("search_papers", query="q2")
            if results[-1].name == "search_papers":
                assert payload["candidate_count"] == 2
                assert payload["record_page"]["rows"][0] == [0, "Independent target", None, 0]
                assert payload["previously_delivered"] == ([0] if continued else [])
                return reply("read_literature_candidates", search_id=self.first, offset=2, detail=True)
            if results[-1].name == "read_literature_candidates":
                target = payload["papers"][0]
                assert target["candidate_index"] == 2
                assert target["abstract"] == "Uses the requested method."
                assert target["score_breakdown"]["relevance"] == 76
                return reply("archive_papers", papers_json=json.dumps([target]), name="decision")
            if results[-1].name == "archive_papers":
                assert payload["paper_count"] == 1
                return reply("save_literature_reading", index_id=payload["artifact_id"], name="decision",
                             checks=[], screening=[{"topic": "method", "candidate": "Independent target",
                                                    "decision": "include", "reason": "The abstract names the method.",
                                                    "remaining": "Oversized title, arXiv timed out."}])
            assert results[-1].name == "save_literature_reading" and payload["status"] == "success"
            self.index = payload["reading_index"]
            self.report = payload["report"]
            return reply()

    # Exercise structured pagination on a deployment with a 4 KiB page,
    # independent of the default context window.
    harness = NodeHarness(node_type="literature", max_context_tokens=16000,
                          max_output_tokens=2048, max_turns=8,
                          tools=["search_papers", "read_literature_candidates", "read_tool_result",
                                 "archive_papers", "save_literature_reading"])
    reader = Reader()
    run = await run_loop(harness, state, [], reader)
    assert run.status == "completed" and calls == ["q1", "q2"]
    record = reading._manifest(state, reader.index)
    assert record["papers"][0]["doi"] == "10.1234/target"
    assert record["screening"][0]["decision"] == "include"
    assert "The abstract names the method." in state.read_artifact(reader.report)["content"]
    assert "Oversized title" in state.read_artifact(reader.report)["content"]
    deliveries = [receipt for line in state.transcript_path.read_text(encoding="utf-8").splitlines()
                  if (event := json.loads(line)).get("event") == "tool_results_delivered"
                  for receipt in event["results"] if receipt["name"] == "search_papers"]
    assert not deliveries[0]["record_indexes"] and deliveries[0]["total_records"] == 3
    assert deliveries[1]["record_indexes"] == [0]


@pytest.mark.asyncio
async def test_searches_keep_unread_pages_after_old_budget_and_pool_limits(tmp_path):
    state = SimpleNamespace(root=tmp_path, hook_state={})
    papers = [{"title": f"Candidate {i}", "year": 2024} for i in range(160)]
    pages = [tool.first_page(state, str(i), papers, {}, 25) for i in range(11)]
    page = await tool.read_candidates(state, pages[0]["search_id"], offset=130)
    assert page["papers"][0]["candidate_index"] == 130
    assert page["papers"][0]["title"] == "Candidate 130"
    assert page["next_offset"] == 150
    empty = tool.first_page(state, "none", [], {}, 25)
    assert empty["candidate_count"] == 0 and empty["next_offset"] is None
    assert (await tool.read_candidates(state, "../other"))["status"] == "error"


def test_coverage_preserves_planner_fallback_cause_and_leaves_valid_plan_alone():
    result = {"strategy_diagnostics": {"direct_query": True, "planner_status": "bilingual_plan_failed",
                                       "translation_request_status": "fallback_no_credentials"},
              "source_counts": {"crossref": 99}, "unavailable_sources": ["arxiv"]}
    alerts = " ".join(tool._coverage(result))
    assert all(value in alerts for value in ("fallback_no_credentials", "crossref", "arxiv", "未覆盖"))
    assert tool._coverage({"strategy_diagnostics": {"translation_valid": True},
                           "source_counts": {"crossref": 15, "arxiv": 4}}) == []
