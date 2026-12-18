"""Coverage means an attributable decision, not a search hit or a title in context."""
import json
from types import SimpleNamespace

import pytest

from core.state import State
from nodes.literature.tools import academic_tool, reading
from nodes.literature.tools.finalize_evidence_package import _finalize_evidence_package


def paper(title, doi=None):
    return {"title": title, "doi": "10.1234/" + (doi or title.lower()), "year": 2024}


def page(state, query, topic, papers, *, limit=1, diagnostics=None):
    return academic_tool.first_page(state, query, papers, diagnostics or {}, limit, topic=topic)


def index(state):
    return state.save_artifact(artifact_type="literature_index", name="review", content='{"papers": []}')["id"]


def decision(topic, title, **kwargs):
    return dict(topic=topic, candidate=title, decision="exclude", reason="Wrong method.", **kwargs)


@pytest.mark.asyncio
async def test_public_prefilter_survives_zero_return_and_is_distinct_from_reading(tmp_path):
    state = State.new("literature", tmp_path)
    public = dict(scope="public", before=35, eligible=0, returned=0, adjacent=12,
                  rejected_by={"facets": 24, "relevance": 11}, follow_up="not part of a paper")
    hit = page(state, "tides", "sea", [], diagnostics={"screening": public})
    page(state, "channels", "river", [paper("Delta")])
    idx = index(state)
    saved = await reading.save_reading(state, idx, "review", [], screening=[decision("river", "Delta")])
    coverage = reading._manifest(state, idx)["screening_coverage"]
    assert coverage["candidates"] == coverage["screened"] == 1
    sea = next(t for t in coverage["topics"] if t["topic"] == "sea")
    assert sea["candidates"] == sea["screened"] == 0
    trace = sea["searches"][0]["public_screening"]
    assert trace == {k: v for k, v in public.items() if k not in ("scope", "follow_up")}
    report = state.read_artifact(saved["report"])["content"]
    assert hit["search_id"] in report and "35" in report and "12" in report
    assert public["follow_up"] not in report
    bundle = await _finalize_evidence_package(state, "review", ["tides", "channels"], [], "Partial.",
                                              reading_index_id=idx)
    assert json.loads(state.read_artifact(bundle["artifact_id"])["content"])["screening_coverage"] == coverage


@pytest.mark.asyncio
async def test_multitopic_budget_distinguishes_undelivered_and_undecided(tmp_path):
    state = State.new("literature", tmp_path)
    a = page(state, "one", "flow", [paper("A"), paper("B"), paper("C")])
    b = page(state, "synonym", "flow", [paper("A"), paper("D")])
    page(state, "two", "waves", [paper("W"), paper("X")])
    idx = index(state)
    saved = await reading.save_reading(state, idx, "review", [], screening=[
        decision("flow", "A"), decision("flow", "B and C"), decision("waves", "X")],
        screening_stop="budget_exhausted")
    manifest = reading._manifest(state, idx)
    coverage = manifest["screening_coverage"]
    assert coverage["status"] == "budget_exhausted"
    assert coverage["hits"] == 7 and coverage["candidates"] == 6
    assert coverage["delivered"] == 2 and coverage["screened"] == 1
    assert coverage["awaiting_decision"] == 1 and coverage["unseen"] == 4
    topics = {row["topic"]: row for row in coverage["topics"]}
    flow = {r["search_id"]: r for r in topics["flow"]["searches"]}
    assert flow[a["search_id"]]["unseen"] == [[1, 2]]
    assert flow[b["search_id"]]["unseen"] == [[1, 1]]
    assert topics["flow"]["screened"] == 1 and topics["waves"]["screened"] == 0
    assert topics["waves"]["searches"][0]["awaiting_decision"] == [[0, 0]]
    report = state.read_artifact(saved["report"])["content"]
    assert "flow" in report and "waves" in report and "预算" in report and "未送达" in report
    assert a["search_id"] in report
    out = await _finalize_evidence_package(state, "result", ["one"], [], "No papers.",
                                          reading_index_id=idx)
    bundle = json.loads(state.read_artifact(out["artifact_id"])["content"])
    assert bundle["screening_coverage"] == coverage
    assert any(isinstance(u, dict) and u.get("unscreened") == 5 for u in bundle["unknowns"])
    assert saved["screening_progress"]["unscreened"] == 5


@pytest.mark.asyncio
async def test_next_page_shares_budget_and_never_spends_it_on_repeated_aliases(tmp_path):
    state = State.new("literature", tmp_path)
    a = page(state, "a", "flow", [paper("A"), paper("B"), paper("C"), paper("D")], limit=2)
    synonym = page(state, "reworded", "flow", [
        paper("A"), dict(paper("A"), doi=""), paper("E"), paper("F")])
    waves = page(state, "b", "waves", [paper("W"), paper("X"), paper("Y"), paper("Z")])
    response = await academic_tool.read_candidates(state, "next", limit=1)
    assert response["status"] == "success" and response["search_id"] == waves["search_id"]
    assert response["topic"] == "waves" and response["papers"][0]["title"] == "X"
    seen = set()
    for _ in range(6):
        result = await academic_tool.read_candidates(state, "next", limit=1)
        item, = result["papers"]
        assert item["title"] not in seen
        seen.add(item["title"])
        assert result["search_id"] in (a["search_id"], synonym["search_id"], waves["search_id"])
        direct = await academic_tool.read_candidates(state, result["search_id"],
                                                      offset=item["candidate_index"], detail=True)
        assert direct["papers"][0]["title"] == item["title"]
    assert seen == set("CDEFYZ")
    finished = await academic_tool.read_candidates(state, "next")
    assert finished["delivery_status"] == "all_delivered" and finished["papers"] == []
    assert (await academic_tool.read_candidates(state, "next", offset=0))["status"] == "error"


@pytest.mark.asyncio
async def test_inflight_records_are_reserved_but_never_counted_as_screened(tmp_path):
    from core.tool_request import ToolRequest
    from nodes.literature.tools import search_papers  # noqa: F401
    state = State.new("literature", tmp_path)
    page(state, "a", "one", [paper("A"), paper("B"), paper("C")])
    request = ToolRequest()
    async def read():
        return await request.execute("read_literature_candidates", state, {"search_id": "next", "limit": 1})
    assert (await read())["papers"][0]["title"] == "B"
    assert (await read())["papers"][0]["title"] == "C"
    assert (await read())["delivery_status"] == "reserved"
    result = await reading.save_reading(state, index(state), "review", [], screening=[decision("one", "B")])
    assert result["screening_progress"]["delivered"] == 1
    assert result["screening_progress"]["screened"] == 0
    assert (await academic_tool.read_candidates(state, "next", limit=1))["papers"][0]["title"] == "B"


@pytest.mark.asyncio
async def test_resume_from_index_returns_shown_but_undecided_papers_and_stops_only_after_decision(tmp_path):
    from core.tool_request import ToolRequest
    from nodes.literature.tools import search_papers  # noqa: F401
    state = State.new("literature", tmp_path)
    idx = index(state)
    page(state, "one", "river", [paper("A"), paper("B")], limit=2)
    page(state, "two", "ocean", [paper("W"), paper("X")], limit=2)
    await reading.save_reading(state, idx, "review", [], screening=[decision("river", "A")])
    assert (await academic_tool.read_candidates(state, "next"))["delivery_status"] == "all_delivered"
    request = ToolRequest()
    params = {"search_id": "next", "limit": 1, "index_id": idx}
    async def next_paper():
        return await request.execute("read_literature_candidates", state, params)
    pending = [await next_paper() for _ in range(3)]
    assert [r["papers"][0]["title"] for r in pending] == ["W", "B", "X"] or (
        [r["papers"][0]["title"] for r in pending] == ["W", "X", "B"])
    assert (await next_paper())["delivery_status"] == "reserved"
    assert (await academic_tool.read_candidates(state, **params))["papers"][0]["title"] == "W"
    await reading.save_reading(state, idx, "review", [], screening=[
        dict(topic=p["topic"], search_id=p["search_id"], candidate_indexes=[p["papers"][0]["candidate_index"]],
             decision="exclude", reason="Different setting.") for p in pending])
    assert (await academic_tool.read_candidates(state, **params))["delivery_status"] == "all_screened"
    assert (await academic_tool.read_candidates(state, "next", index_id="missing"))["status"] == "error"


@pytest.mark.asyncio
async def test_preprint_identifier_is_stronger_than_year_and_same_title_is_not_enough(tmp_path):
    state = State.new("literature", tmp_path)
    page(state, "a", "A", [
        {"title": "River network", "year": 2025, "doi": "10.48550/arXiv.2501.12345"},
        {"title": "Survey", "year": 2024},
        {"title": "Model pruning – a review", "year": 2023, "doi": "10.1234/review"}], limit=3)
    page(state, "b", "A", [
        {"title": "River network", "year": 2024, "url": "https://arxiv.org/abs/2501.12345v2"},
        {"title": "Survey", "year": 2025},
        {"title": "Model pruning -- a review", "year": 2023}], limit=1)
    idx = index(state)
    result = await reading.save_reading(state, idx, "review", [])
    assert result["screening_progress"]["candidates"] == 4
    assert result["screening_progress"]["delivered"] == 3
    new = await academic_tool.read_candidates(state, "next")
    assert [(p["title"], p["year"]) for p in new["papers"]] == [("Survey", 2025)]
    assert (await academic_tool.read_candidates(state, "next"))["delivery_status"] == "all_delivered"


@pytest.mark.asyncio
async def test_title_only_alias_of_one_preprint_is_not_an_extra_review(tmp_path):
    state = State.new("literature", tmp_path)
    def preprint(title, number):
        return dict(title=title, year=2025, url=f"https://arxiv.org/abs/2501.{number:05d}")
    page(state, "indexed", "A", [dict(title=t, year=2025) for t in ("One", "Multiple")], limit=2)
    for n, title in enumerate(("One", "Multiple", "Multiple")):
        page(state, str(n), "A", [preprint(title, n)])
    result = await reading.save_reading(state, index(state), "review", [])
    # The ambiguous title cannot stand in for either of the different IDs.
    assert result["screening_progress"]["candidates"] == 4
    assert result["screening_progress"]["delivered"] == 4
    page(state, "publisher", "A", [dict(title="One", year=2025, doi="10.1234/one")])
    saved = await reading.save_reading(state, index(state), "review", [])
    assert saved["screening_progress"]["candidates"] == 4


@pytest.mark.asyncio
async def test_manual_continuation_returns_the_longer_source_at_its_own_offset(tmp_path):
    state = State.new("literature", tmp_path)
    # Two independent retrievals. The earlier snapshot has only a title.
    hit = paper("Shelf tides")
    richer = dict(hit, abstract="The winter response differed.")
    for sid, records in [("a" * 32, [hit]), ("b" * 32, [paper("Other"), richer])]:
        academic_tool._save(state, dict(search_id=sid, topic="ice", query="ice", papers=records, diagnostics={}))
    result = await academic_tool.read_candidates(state, "next", index_id=index(state))
    assert result["search_id"] == "b" * 32
    row, = [r for r in result["papers"] if r["title"] == hit["title"]]
    assert row["candidate_index"] == 1 and row["abstract"] == richer["abstract"]


@pytest.mark.asyncio
async def test_same_search_keeps_richest_matching_abstract_and_its_source(tmp_path, monkeypatch):
    from nodes.literature.tools import platform_sources

    state = State.new("literature", tmp_path)
    short = dict(paper("Match"), abstract="Measurements.", abstract_zh="旧译文",
                 metadata_provenance={"abstract": "short"})
    long = dict(paper("Match"), abstract="Measurements. Upstream discharge doubled.",
                metadata_provenance={"abstract": "full"})
    different = dict(paper("Match", "other"), abstract="Another study. " * 10)
    first = academic_tool.first_page(
        state, "measurements", [short, different, long], {"platform_sources": {"cnki": {"jobs": [{"id": "a"}]}}},
        3, topic="flow", public_and_school=[short, different])
    assert first["candidate_count"] == 2
    row, other = first["papers"]
    assert row["candidate_index"] == 0 and row["abstract"] == long["abstract"]
    assert row["metadata_provenance"]["abstract"] == "full" and not row.get("abstract_zh")
    assert other["abstract"] == different["abstract"]
    assert short["abstract"] == "Measurements."

    async def finished(*args):
        return {"id": "a", "state": "completed", "result": {"papers": [short]}}

    monkeypatch.setattr(platform_sources, "call", finished)
    result = await academic_tool.read_candidates(state, first["search_id"], offset=0, refresh_sources=True)
    kept = result["papers"][0]
    assert kept["candidate_index"] == 0 and kept["abstract"] == long["abstract"]
    assert kept["metadata_provenance"]["abstract"] == "full" and not kept.get("abstract_zh")


@pytest.mark.asyncio
async def test_title_only_first_hit_never_erases_later_distinct_identifiers(tmp_path):
    state = State.new("literature", tmp_path)
    same = {"title": "Same", "year": 2024}
    items = [same, paper("Same", "a"), paper("Same", "b"), paper("Same", "b")]
    result = page(state, "s", "T", items, limit=4)
    assert result["candidate_count"] == 3
    assert [p.get("doi") for p in result["papers"]] == [None, "10.1234/a", "10.1234/b"]
    more = page(state, "arxiv", "T", [dict(same, url=f"https://arxiv.org/abs/2401.0000{i}")
                                        for i in (1, 2, 1)], limit=4)
    assert more["candidate_count"] == 2


@pytest.mark.asyncio
async def test_same_title_and_bulk_screening_use_exact_delivered_positions(tmp_path):
    state = State.new("literature", tmp_path)
    result = page(state, "flow", "F", [paper("Same", "a"), paper("Same", "b"), paper("Third")], limit=2)
    sid = result["search_id"]
    idx = index(state)
    first = await reading.save_reading(state, idx, "review", [], screening=[decision("F", "Same")])
    assert first["screening_progress"]["screened"] == 0
    record = {"topic": "F", "search_id": sid, "candidate_indexes": [0, 1],
              "decision": "exclude", "reason": "Both concern a different fluid."}
    for invalid in ({"topic": "G"}, {"candidate_indexes": [-1]}, {"candidate_indexes": [3]},
                    {"candidate_indexes": [True]}, {"candidate_indexes": [2]}):
        rejected = await reading.save_reading(state, idx, "review", [], screening=[dict(record, **invalid)])
        assert rejected["status"] == "error"
    valid = await reading.save_reading(state, idx, "review", [], screening=[record])
    assert valid["status"] == "success" and valid["screening_progress"]["screened"] == 2
    assert valid["screening_progress"]["unseen"] == 1
    save_again = await reading.save_reading(state, idx, "review", [], screening=[
        dict(record, candidate_indexes=[1], decision="include", reason="Methods section confirms flow.")])
    assert save_again["screening_progress"]["screened"] == 2
    rows = reading._manifest(state, idx)["screening"]
    exact = {p["identity"]: p for p in rows if "identity" in p}
    assert len(rows) == 3
    assert exact["10.1234/a"]["decision"] == "exclude"
    assert exact["10.1234/b"]["decision"] == "include"
    await academic_tool.read_candidates(state, "next", limit=3)
    final = await reading.save_reading(state, idx, "review", [], screening=[dict(record, candidate_indexes=[2])])
    assert final["screening_progress"]["status"] == "screened"
    assert final["screening_progress"]["unscreened"] == 0


@pytest.mark.asyncio
async def test_empty_results_and_incomplete_sources_are_different_without_an_index(tmp_path):
    for diagnostics, status in [({}, "empty"), ({"unavailable_sources": ["arxiv"]}, "source_incomplete")]:
        state = State.new("literature", tmp_path)
        page(state, "flow", "F", [], diagnostics=diagnostics)
        result = await _finalize_evidence_package(state, "empty", ["flow"], [], "No evidence.")
        bundle = json.loads(state.read_artifact(result["artifact_id"])["content"])
        assert bundle["screening_coverage"]["status"] == status
        assert ("arxiv" in str(bundle)) == bool(diagnostics)


@pytest.mark.asyncio
async def test_exclusion_with_doi_in_the_title_reaches_the_actual_follow_up_reader(tmp_path):
    from shared.lib.literature_handoff import unresolved_citations

    state = State.new("literature", tmp_path)
    doi = "10.1234/river-test.42"
    hit = page(state, "flood", "water", [paper("High Water", "river-test.42")])
    idx = index(state)
    saved = await reading.save_reading(state, idx, "review", [], screening=[dict(
        topic="water", search_id=hit["search_id"], candidate_index=0, decision="exclude",
        reason=f"Different outcome ({doi}).")])
    assert doi in state.read_artifact(saved["report"])["content"]
    excluded = {"title": f"High Water (doi:{doi})", "topic": "water", "reason": "Different outcome."}
    for wrong in ({"title": "High Water (doi:10.1234/other)"},
                  {"title": f"Other title (doi:{doi})"}, {"topic": "snow"}, {"doi": "10.1234/other"}, {}):
        result = await _finalize_evidence_package(state, "review", ["flood"], [], "Partial.",
            excluded_papers_json=[{**excluded, **wrong}], reading_index_id=idx)
        data = json.loads(state.read_artifact(result["artifact_id"])["content"])
        row, = data["excluded_papers"]
        assert row.get("doi") == (wrong.get("doi") if wrong else doi)
        if not wrong:
            assert row["title"] == excluded["title"] and row["reason"] == excluded["reason"]
    # The scheduler reads the structured exclusion. A title-derived identity
    # would normalize the DOI's hyphen to a space and request the paper again.
    assert unresolved_citations(state, state.list_artifacts(own_only=True)) is None


@pytest.mark.asyncio
async def test_partial_public_failures_identify_the_source_in_every_review(tmp_path):
    state = State.new("literature", tmp_path)
    limit = dict(code="source_request_failed", sources=["openalex"], reason="error", http_status=429)
    diagnostics = {"unavailable_sources": ["school"], "source_counts": {"crossref": 1},
                   "warnings": [limit, limit, dict(code="source_no_matches", sources=["pubmed"]),
                                dict(code="source_request_failed", sources=["arxiv"], reason="timeout",
                                     detail="private upstream body")]}
    result = page(state, "flow", "river", [paper("Delta")], diagnostics=diagnostics)
    idx = index(state)
    saved = await reading.save_reading(state, idx, "review", [], screening=[decision("river", "Delta")])
    manifest = reading._manifest(state, idx)["screening_coverage"]
    assert manifest["status"] == "source_incomplete" and manifest["unscreened"] == 0
    messages = manifest["topics"][0]["searches"][0]["coverage"]
    assert result["coverage"] == messages
    text = " ".join(messages)
    assert text.count("openalex") == 1 and "openalex（HTTP 429）" in text and "arxiv（超时）" in text
    assert "school" in text and "pubmed" not in text and "private upstream body" not in text
    assert text in state.read_artifact(saved["report"])["content"]
    out = await _finalize_evidence_package(state, "review", ["flow"], [], "Partial.", reading_index_id=idx)
    assert json.loads(state.read_artifact(out["artifact_id"])["content"])["screening_coverage"] == manifest


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "source_request_failed", "cnki_pending"])
async def test_zero_hits_and_screened_out_matches_do_not_mean_service_failure(tmp_path, failure):
    state = State.new("literature", tmp_path)
    warnings = [{"code": code} for code in ("source_no_matches", "low_relevance_candidates_excluded",
                                             "remote_search_no_match")]
    if failure:
        warnings.append({"code": failure})
    page(state, "flow", "river", [], diagnostics={"warnings": warnings})
    out = await reading.save_reading(state, index(state), "review", [])
    progress = out["screening_progress"]
    assert progress["status"] == ("source_incomplete" if failure else "empty")
    assert progress["source_incomplete"] == bool(failure)
    assert "source_no_matches" in state.read_artifact(out["report"])["content"]
    assert "next_call" not in progress


@pytest.mark.asyncio
async def test_save_returns_usable_next_action_for_the_output_index_and_stops_when_screened(tmp_path):
    state = State.new("literature", tmp_path)
    idx = index(state)
    page(state, "one", "river", [paper("A"), paper("B")])
    out = await reading.save_reading(state, idx, "renamed", [], screening=[decision("river", "A")])
    assert out["reading_index"] != idx
    action = out["screening_progress"]["next_call"]
    assert action["tool"] == "read_literature_candidates"
    assert action["args"]["index_id"] == out["reading_index"]
    batch = await academic_tool.read_candidates(state, **action["args"])
    assert [p["title"] for p in batch["papers"]] == ["B"]
    done = await reading.save_reading(state, out["reading_index"], "renamed", [],
                                      screening=[decision("river", "B")])
    assert done["screening_progress"]["status"] == "screened"
    assert "next_call" not in done["screening_progress"]


@pytest.mark.asyncio
async def test_receiving_a_paper_later_cannot_validate_an_earlier_unseen_guess(tmp_path):
    state = State.new("literature", tmp_path)
    idx = index(state)
    page(state, "water", "river", [paper("A"), paper("B")])
    await reading.save_reading(state, idx, "review", [], screening=[decision("river", "B")])
    await academic_tool.read_candidates(state, "next")
    saved = await reading.save_reading(state, idx, "review", [], screening=[decision("river", "A")])
    assert saved["screening_progress"]["screened"] == 1
    pending = await academic_tool.read_candidates(state, "next", index_id=idx)
    assert [p["title"] for p in pending["papers"]] == ["B"]
    saved = await reading.save_reading(state, idx, "review", [], screening=[decision("river", "B")])
    assert saved["screening_progress"]["screened"] == 2
    assert len(reading._manifest(state, idx)["screening"]) == 2


@pytest.mark.asyncio
async def test_incomplete_search_blocks_novelty_claims_with_or_without_a_reading_index(tmp_path):
    state = State.new("literature", tmp_path)
    page(state, "one", "river", [paper("A"), paper("B")])
    idx = index(state)
    claim = "没有人做过这个实验。"
    saved = await reading.save_reading(state, idx, "review", [], synthesis=claim)
    assert claim not in state.read_artifact(saved["report"])["content"]
    for label, linked in (("survey", idx), ("plain", "")):
        result = await _finalize_evidence_package(
            state, label, ["one"], [], claim, reading_index_id=linked)
        data = json.loads(state.read_artifact(result["artifact_id"])["content"])
        assert claim not in data["evidence_summary"]
        assert any("2" in row["reason"] and "未筛选" in row["reason"] for row in data["unknowns"])


@pytest.mark.asyncio
async def test_model_reported_limit_is_distinct_from_the_actual_finish_reason(tmp_path):
    from core import loop_hooks
    from nodes.literature import hooks  # noqa: F401

    state = State.new("literature", tmp_path)
    idx = index(state)
    page(state, "one", "river", [paper("A"), paper("B")])
    saved = await reading.save_reading(state, idx, "review", [], screening_stop="budget_exhausted",
                                       synthesis="Only part of the literature was inspected.")
    bundle = await _finalize_evidence_package(state, "pack", ["one"], [], "Unknown", reading_index_id=idx)
    ctx = loop_hooks.HookContext(None, state, [], 15)
    result = SimpleNamespace(status="completed", terminal_cause="model_finished",
                             final_text="结果已交付。没有任何一篇论文同时满足这些要求。核心缺口是没人测。")
    for _ in range(2):
        await loop_hooks.run_on_end(loop_hooks.list_hooks(["literature_review"]), ctx, result)
    data = reading._manifest(state, idx)
    cov = data["screening_coverage"]
    assert cov["status"] == "partial" and cov["terminal_cause"] == "model_finished"
    assert cov["reported_stop"] == "budget_exhausted"
    assert "预算已用完" not in state.read_artifact(saved["report"])["content"]
    assert "没有任何" not in result.final_text and "没人测" not in result.final_text
    assert result.final_text.count("未筛选") == 1 and "2" in result.final_text
    assert json.loads(state.read_artifact(bundle["artifact_id"])["content"])["screening_coverage"] == cov


@pytest.mark.asyncio
@pytest.mark.parametrize("cause,status", [("turn_cap", "budget_exhausted"), ("model_finished", "partial")])
async def test_last_search_updates_previous_results_even_when_no_turn_remains(tmp_path, cause, status):
    from core import loop_hooks
    from nodes.literature import hooks  # noqa: F401
    state = State.new("literature", tmp_path)
    idx = index(state)
    saved = await reading.save_reading(state, idx, "review", [], synthesis="A preliminary scan.")
    packages = [await _finalize_evidence_package(
        state, name, ["a"], [], "Waiting for articles.", reading_index_id=link, unknowns_json=["manual"])
        for name, link in (("one", idx), ("two", ""))]
    page(state, "a", "floods", [paper("A"), paper("B")])
    ctx = loop_hooks.HookContext(None, state, [], 3)
    result = SimpleNamespace(terminal_cause=cause)
    for _ in range(2):
        await loop_hooks.run_on_end(loop_hooks.list_hooks(["literature_review"]), ctx, result)
    coverage = reading._manifest(state, idx)["screening_coverage"]
    assert coverage["status"] == status
    assert "floods" in state.read_artifact(saved["report"])["content"]
    for package in packages:
        bundle = json.loads(state.read_artifact(package["artifact_id"])["content"])
        assert bundle["screening_coverage"] == coverage
        assert bundle["unknowns"][0] == "manual" and len(bundle["unknowns"]) == 2


@pytest.mark.asyncio
async def test_partial_review_limits_claims_in_each_decision_and_downstream_note(tmp_path):
    state = State.new("literature", tmp_path)
    title = "The only study of flows"
    page(state, "ablation", "river", [paper(title, "a"), paper("B")])
    idx = index(state)
    saved = await reading.save_reading(state, idx, "review", [], screening=[
        dict(topic="river", candidate=title, decision="include",
             reason="唯一同时测量流量和温度的研究。是该方向唯一“流量影响温度”的机制性证据。"
                    "使用唯一标识匹配样本。干预并非唯一的解释。")])
    result = await _finalize_evidence_package(
        state, "river", ["one"], [], "A limited sample.", reading_index_id=idx,
        excluded_papers_json=[{"title": "Other", "reason": "No study has tested both."}],
        unknowns_json=[{"unknown": "变化是否显著？", "detail": "还需对照。无一篇同时测流量与温度。"},
                       "This is the only paper to measure flow."])
    report = state.read_artifact(saved["report"])["content"]
    data = json.loads(state.read_artifact(result["artifact_id"])["content"])
    decisions = reading._manifest(state, idx)["screening"]
    assert decisions == data["screening"]
    assert decisions[0]["candidate"] == title
    assert decisions[0]["reason"] in report
    assert "唯一同时" not in report and "同时测量流量和温度" in report and "唯一标识" in report
    assert "唯一“流量" not in report and "“流量影响温度”的机制性证据" in report
    assert "并非唯一的解释" in report
    assert "无一篇" not in str(data) and "还需对照" in str(data)
    assert "No study has" not in str(data) and "the only paper" not in str(data)
    # Re-saving and late report synchronization do not reintroduce the original claims.
    await reading.save_reading(state, idx, "review", [])
    again = json.loads(state.read_artifact(result["artifact_id"])["content"])
    assert again["screening"] == decisions and again["unknowns"] == data["unknowns"]
