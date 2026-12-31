"""Issue 1676, fixed provider records and author inputs; no live services or model.

Exercise each registered tool and inspect the resulting source ZIP. Assertions at
each handoff locate the first loss of intent. The supplied question breakdown and
prose are fixtures, not an evaluation of a model's interpretation or writing.
"""
from copy import deepcopy
from zipfile import ZipFile

import httpx
import pytest

from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute
from nodes.literature.tools import academic_strategy, local_index, search_engines as engines
from nodes.writing.tests.test_author_sources import _state as writing_state
from nodes.writing.tools.w_brief import load_brief

ROWS = {
    "arxiv": ("R1", "At batch size 8, X has lower latency than Y (12 vs 18 ms)."),
    "crossref": ("R2", "At batch size 8, X uses more peak memory than Y (640 vs 480 MiB)."),
    "openalex": ("R3", "At batch size 128, Y has lower latency than X (76 vs 95 ms)."),
}
QUESTIONS = [{"id": "latency", "text": "比较任务调度算法 X 和 Y 的平均延迟"},
             {"id": "memory", "text": "比较任务调度算法 X 和 Y 的峰值内存"}]


@pytest.fixture
def providers(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(tmp_path / "literature"))
    monkeypatch.delenv("HARNESS_LITERATURE_ACCESS_FILE", raising=False)
    bootstrap()
    class FixtureIndex(local_index.LocalPaperIndex):
        def __init__(self):
            super().__init__(tmp_path / "index.sqlite")

    index = FixtureIndex()
    monkeypatch.setattr(local_index, "get_index", lambda: index)
    monkeypatch.setattr(local_index, "LocalPaperIndex", FixtureIndex)
    calls, down = [], set()
    plan = {"english_query": "task scheduling", "concept_groups": [["task scheduling"]],
            "bilingual_queries": [{"label": "topic", "en": "task scheduling", "zh": "任务调度"}]}
    monkeypatch.setattr(academic_strategy, "generate_academic_strategy", lambda q: (deepcopy(plan), {}))

    async def offline(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    for name, provider in (("arxiv", engines.ArxivSearch), ("crossref", engines.CrossrefSearch),
                           ("openalex", engines.OpenAlexSearch)):
        monkeypatch.setitem(engines.SEARCH_ENGINES, name, {"enabled": True})

        async def search(self, query, *args, source=name, **kwargs):
            calls.append((source, query))
            if source in down:
                raise TimeoutError("simulated timeout")
            key, evidence = ROWS[source]
            return [engines.Paper(title=f"Task scheduling {key}", source=source, year=2025,
                                  doi=f"10.1000/{key}", abstract="Task scheduling. " + evidence,
                                  venue="Fixture", authors=["Fixture"], url=f"https://example.invalid/{key}")]

        monkeypatch.setattr(provider, "search", search)
        if name == "crossref":
            monkeypatch.setattr(provider, "search_title", search)
    return calls, down, index


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list("ABCDEF"))
async def test_review_retrieval_through_author_source_export(case, tmp_path, providers):
    calls, down, _ = providers
    if case == "E":
        down.add("crossref")
    layout = "arXiv 风格排版" if case == "B" else "单栏预印本格式"
    document = "英文技术简报" if case == "F" else "英文应用综述"
    scope = "只讨论峰值内存" if case == "D" else "平均延迟与峰值内存"
    task = f"请写一篇{document}，比较任务调度算法 X 和 Y 的{scope}。使用{layout}。"
    if case == "C":
        task += "只允许从 arXiv 检索资料。"
    questions = QUESTIONS[1:] if case == "D" else QUESTIONS
    lookup = State.new("literature", tmp_path / "runs")
    lookup.hook_state["node_inputs"] = {"research_question": task, "required_questions": questions}
    if case == "C":
        lookup.hook_state["node_inputs"]["only_sources"] = ["arxiv"]

    # Compatibility switches keep the same three providers for all six cases.
    page = await execute("search_papers", lookup, query="task scheduling",
                         include_cnki=False, include_s2=False)
    assert page["status"] == "success", page
    allowed = {"arxiv"} if case == "C" else set(ROWS)
    assert {name for name, _ in calls} == set(page["attempted_sources"]) == set(page["requested_sources"]) == allowed
    assert page["required_questions"] == questions
    assert set(page["returned_sources"]) == allowed - down
    assert page.get("only_sources") == (["arxiv"] if case == "C" else None)
    assert set(page["unavailable_sources"]) == down
    if down:
        assert any("超时" in text and "crossref" in text for text in page["coverage"])
    screening = await execute("read_literature_screening", lookup, search_id=page["search_id"])
    for key in ("required_questions", "only_sources", "unavailable_sources"):
        assert screening.get(key) == page.get(key)
    papers = {p["source"]: p for p in page["papers"]}
    assert papers.keys() == allowed - down
    for name, p in papers.items():
        assert ROWS[name][1] in p["abstract"]

    # Fixed author decisions. The same questions reach Writing via the receipt,
    # independent of whether a paper could be retrieved for each one.
    author = writing_state(tmp_path, {"task": task, "language_body": "en", "target_venue": layout,
                                      "required_questions": page["required_questions"]})
    genre = "project_summary" if case == "F" else "sci_article_en"
    title = "Task scheduling with X and Y"
    initial = await execute("write_brief", author, title=title, genre=genre, must_haves=[document])
    assert initial["status"] == "success", initial
    revision = await execute("write_brief", author, title=title, venue=layout)
    brief = load_brief(author)
    assert revision["brief"] == brief and brief["source_request"] == task
    assert brief["required_questions"] == questions and brief["venue"] == layout
    assert brief["genre"] == genre and brief["language"]["body"] == "en"
    assert brief["must_haves"][0]["text"] == document
    # Record the requested style on a neutral working file; no official template
    # or compliance with an external venue is asserted by this fixture.
    prepared = await execute("prepare_manuscript_format", author, format_id="generic", columns=1,
                             venue=brief["venue"], title=title, section_ids=["comparison"])
    assert prepared["status"] == "success" and prepared["format"]["venue"] == layout, prepared
    body = []
    if "latency" in {q["id"] for q in questions}:
        body.extend(papers[k]["abstract"] for k in ("arxiv", "openalex") if k in papers)
    if "crossref" in papers:
        body.extend([papers["crossref"]["abstract"], "Peak memory at batch size 128 is unknown."])
    else:
        body.append("Peak memory is unknown. " + ("Crossref timed out." if down else "Only arXiv was permitted."))
    coverage = {q["id"]: {"placement": "body", "part": "comparison"} for q in questions}
    outline = await execute("write_outline", author, outline={"question_coverage": coverage,
        "parts": [{"id": "comparison", "path": "sections/comparison.tex"}]})
    assert not any("用户明确要求" in issue for issue in outline["issues"]), outline
    written = await execute("write_file", author, path=prepared["section_paths"]["comparison"],
                            content="\n\n".join(body))
    assert written["status"] == "success", written
    submitted = await execute("submit_manuscript", author, source_only=True)
    assert submitted["status"] == "success", submitted
    metadata = author.read_artifact(submitted["artifact"]["id"])["metadata"]
    assert metadata["manuscript_format"]["venue"] == layout and metadata["required_questions"] == questions
    with ZipFile(author.project_worktree / metadata["source_bundle_path"]) as bundle:
        output = bundle.read(next(path for path in bundle.namelist() if path.endswith("sections/comparison.tex"))).decode()
    assert ("12 vs 18 ms" in output) == (case != "D")
    assert ("76 vs 95 ms" in output) == (case not in "CD")
    assert ("640 vs 480 MiB" in output) == (case not in "CE")
    assert "unknown" in output
    assert ("Only arXiv was permitted." in output) == (case == "C")
    assert ("Crossref timed out." in output) == (case == "E")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["question", "keywords"])
async def test_followup_keeps_assignment_scope_across_cache_and_outage(mode, tmp_path, providers, monkeypatch):
    calls, down, index = providers
    # Index rows merge DOI metadata. A whitelisted source label does not imply
    # that its cached abstract was obtained from the permitted provider.
    index.add_papers([engines.Paper(title="Task scheduling R1", source="arxiv", doi="10.1000/R1",
                                    abstract="Task scheduling from the mixed cache",
                                    metadata_provenance={"abstract": "crossref"})])
    original = engines.ArxivSearch.search

    async def without_abstract(*args, **kwargs):
        rows = await original(*args, **kwargs)
        rows[0].abstract = ""
        return rows

    monkeypatch.setattr(engines.ArxivSearch, "search", without_abstract)
    state = State.new("literature", tmp_path / "runs")
    state.hook_state["node_inputs"] = {"only_sources": ["arxiv"]}
    options = {"query": "Task scheduling R1", "query_mode": mode}
    first = await execute("search_papers", state, **options)
    assert first["returned_sources"] == ["arxiv"] and not first["papers"][0]["abstract"]
    previous = len(calls)
    blocked = await execute("search_papers", state, **options, only_sources=["crossref"])
    assert blocked["code"] == "invalid_sources" and len(calls) == previous
    down.add("arxiv")
    again = await execute("search_papers", state, **options)
    assert again["requested_sources"] == again["attempted_sources"] == again["unavailable_sources"] == ["arxiv"]
    assert not again["papers"] and len(calls) > previous and {s for s, _ in calls} == {"arxiv"}


@pytest.mark.asyncio
async def test_a_failed_crossref_lane_does_not_hide_partial_success(tmp_path, providers, monkeypatch):
    previous = engines.CrossrefSearch.search

    async def title_only(*args, **kwargs):
        if not kwargs.get("title_only"):
            raise TimeoutError("subject search failed")
        return await previous(*args, **kwargs)

    monkeypatch.setattr(engines.CrossrefSearch, "search", title_only)
    state = State.new("literature", tmp_path / "runs")
    state.hook_state["_request_mode"] = "targeted_lookup"
    page = await execute("search_papers", state, query="task scheduling", query_mode="keywords",
                         only_sources=["crossref"])
    assert page["status"] == "success", page
    assert page["returned_sources"] == ["crossref"] and not page["unavailable_sources"]
    assert any("超时" in entry for entry in page["coverage"])

@pytest.mark.asyncio
async def test_crossref_title_success_is_preserved_when_subject_search_times_out(tmp_path, providers, monkeypatch):
    async def timeout(*args, **kwargs):
        raise TimeoutError("simulated subject outage")

    monkeypatch.setattr(engines.CrossrefSearch, "search", timeout)
    state = State.new("literature", tmp_path / "runs")
    page = await execute("search_papers", state, query="Task scheduling R2", only_sources=["crossref"])
    assert page["returned_sources"] == ["crossref"] and not page["unavailable_sources"]
    assert any("超时" in entry for entry in page["coverage"])
