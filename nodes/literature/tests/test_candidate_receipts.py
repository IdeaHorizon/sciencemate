import json
from types import SimpleNamespace

import pytest

from core.agent_loop import run_loop
from core.harness import NodeHarness
from core.llm import LLMResponse
from core.state import State
from nodes.literature.tools import academic_tool as tool


def reply(name=None, **args):
    calls = [] if name is None else [{"id": name + "-" + str(args.get("query")), "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}]
    return LLMResponse(content="" if calls else "done", tool_calls=calls,
                       finish_reason="tool_calls" if calls else "stop", usage={})


@pytest.mark.asyncio
async def test_model_gets_candidate_and_can_reread_after_reranking(tmp_path, monkeypatch):
    state = State.new("literature", tmp_path)
    rows = [{"title": "材料" * 3000, "doi": "10.1234/long"}, {"title": "Second"},
            {"title": "Independent target", "doi": "10.1234/target", "abstract": "Full source text."}]
    calls = []

    async def search(state, query, **_):
        papers = rows if not calls else [rows[2], rows[0], rows[2]]
        calls.append(query)
        return tool.first_page(state, query, papers, {"strategy_diagnostics": {"direct_query": True},
            "source_counts": {"crossref": 3}, "unavailable_sources": ["arxiv"]}, 25)
    monkeypatch.setattr(tool, "search", search)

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
                return reply("read_tool_result", result_ref=page["result_ref"],
                             record_offset=page["next_record_offset"])
            if results[-1].name == "read_tool_result":
                page = payload["record_page"]
                assert page["rows"][-1] == [2, "Independent target", None, 2]
                return reply("search_papers", query="q2")
            if results[-1].name == "search_papers":
                assert payload["candidate_count"] == 2
                assert payload["record_page"]["rows"][0] == [0, "Independent target", None, 0]
                assert payload["previously_delivered"] == [0]
                return reply("read_literature_candidates", search_id=self.first, offset=2, detail=True)
            assert payload["papers"][0]["candidate_index"] == 2
            assert payload["papers"][0]["abstract"] == "Full source text."
            return reply()

    harness = NodeHarness(node_type="literature", max_turns=6,
                          tools=["search_papers", "read_literature_candidates", "read_tool_result"])
    run = await run_loop(harness, state, [], Reader())
    assert run.status == "completed" and calls == ["q1", "q2"]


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
