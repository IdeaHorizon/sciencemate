"""A named comparator in a table is a lead, not independent evidence."""
import json

import fitz
import pytest

from core.state import State
from nodes.literature.tools import finalize_evidence_package as package, reading, scihub_fetcher
from nodes.literature.tools.archive_papers import _article_dir_name


@pytest.fixture
def survey(tmp_path, monkeypatch):
    state = State.new("literature", tmp_path / "runs")
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))

    def paper(title, key, content, doi=None):
        row = {"title": title, "url": "https://papers.example/" + key,
               "authors": ["S. Chen"], "year": 2025, "fulltext_status": "unavailable"}
        if doi:
            row["doi"] = doi
        if content:
            path = tmp_path / _article_dir_name(row) / "paper" / (key + ".pdf")
            path.parent.mkdir(parents=True, exist_ok=True)
            with fitz.open() as doc:
                doc.new_page().insert_text((30, 30), content)
                doc.save(path)
            row.update(fulltext_status="downloaded", pdf_path=str(path))
        return row

    parent = paper("River forecasting", "primary",
                   "Table 2: Baselines include Rain-Cast (Ander-\nson et al., 2024), "
                   "and River-Net (Chen et al., 2025).\n"
                   "Method   Error\nRiver-Net  2.1\nOther method  3.2")
    raw = state.save_artifact(artifact_type="literature_index", name="reading",
                              content=json.dumps({"papers": [parent]}))
    return state, raw["id"], paper


@pytest.mark.asyncio
async def test_table_lead_mentioned_in_survey_cannot_disappear(survey):
    state, index, _ = survey
    page = await reading.read_page(state, index, 0, 1)
    assert any(row["label"] == "River-Net" and row["query"] == "River-Net Chen 2025"
               for row in page["comparison_leads"])
    out = await reading.save_reading(state, index, "reading", [],
                                     synthesis="River-Net is a comparator. No one has studied equal budgets.")
    assert out["status"] == "success"
    row, = reading._manifest(state, out["reading_index"])["key_citations"]
    assert row["source_page"] == 1 and "Table 2" in row["location"]
    assert row["decision"] == "unknown" and row["reason"] and row["question"]
    assert row["label"] == "River-Net" and "Chen" in row["quote"]
    assert out["citation_gaps"][0]["label"] == "River-Net"
    report = state.read_artifact(out["report"])["content"]
    assert "River-Net" in report and "No one has studied" not in report


def lead(**overrides):
    return dict({"paper_index": 0, "page": 1, "location": "Table 2",
                 "label": "River-Net", "quote": "River-Net (Chen et al., 2025)",
                 "author": "Chen", "year": 2025, "title": "River-Net: catchment runoff",
                 "question": "Did both forecasts use identical training sets?",
                 "decision": "include", "reason": "The independent paper compares two training sets."}, **overrides)


async def follow(survey, *, citation=None, scope="passage", available=True, other_doi=None, authors=None):
    state, index, paper = survey
    row = lead() if citation is None else citation
    source = reading._manifest(state, index)["papers"][0]
    target = paper(lead()["title"], "secondary", "Both forecasts used identical training sets." if available else "",
                   doi=other_doi)
    if authors is not None:
        target["authors"] = authors
    state.save_artifact(artifact_type="literature_index", name="reading",
                        content=json.dumps({"papers": [source, target]}))
    note = {"paper_index": 1, "page": 1, "scope": scope, "question": lead()["question"],
            "quote": "Both forecasts used identical training sets.", "location": "Methods"}
    result = await reading.save_reading(state, index, "reading", [note], key_citations=[row])
    assert result["status"] == "success", result
    item, = reading._manifest(state, result["reading_index"])["key_citations"]
    return item, result


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_author_list_and_citation_text_agree_without_overstating_fulltext(survey, available):
    doi = "10.1234/second"
    row, _ = await follow(survey, authors=["Shu Chen", "X. Lu", "Lina Yu"],
                          citation=lead(author="Shu Chen, X. Lu, Lina Yu", doi=doi),
                          other_doi=doi, available=available)
    assert row.get("target") == doi
    assert row["decision"] == ("include" if available else "unknown")
    if not available:
        assert "独立全文" in row["reason"]


@pytest.mark.asyncio
async def test_matching_title_and_doi_still_cannot_override_conflicting_coauthors(survey):
    doi = "10.1234/second"
    row, _ = await follow(survey, authors=["Shu Chen", "X. Xu", "Lina Yu"],
                          citation=lead(author="Shu Chen, X. Lu, Lina Yu", doi=doi), other_doi=doi)
    assert row.get("target") is None and row["decision"] == "unknown"


@pytest.mark.asyncio
async def test_citation_follows_an_independent_paper_and_exact_question(survey):
    item, result = await follow(survey)
    assert item["decision"] == "include" and item["source_page"] == 1
    assert item["target"] == "title:river net: catchment runoff"
    assert item["target_location"] == "Methods" and item["target_page"] == 1
    assert not result["citation_gaps"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,expected", [
    ({"citation": lead(title="River forecasting")}, "同一篇"),
    ({"citation": lead(doi="10.1234/first"), "other_doi": "10.1234/second"}, "唯一匹配"),
    ({"citation": lead(author="Adams")}, "唯一匹配"),
    ({"citation": lead(question="Did both forecasts use the same compute budget?")}, "同一问题"),
    ({"citation": lead(quote="River-Net (Chen et al., 2024)")}, "原页"),
    ({"scope": "caption_only"}, "图注"),
    ({"available": False}, "独立全文"),
])
async def test_unverified_citation_preserves_affected_question_and_source(survey, changes, expected):
    item, result = await follow(survey, **changes)
    assert item["decision"] == "unknown" and expected in item["reason"]
    assert item["source"] == "title:river forecasting" and item["source_page"] == 1
    assert item["question"] == changes.get("citation", lead())["question"]
    assert result["citation_gaps"][0]["label"] == "River-Net"
    assert "target_page" not in item


@pytest.mark.asyncio
async def test_matched_row_cannot_inherit_the_next_table_group(survey):
    state, _, paper = survey
    content = ("Table 4. Error by training share\nShare = 15 %\nControl  9.1\nMethod  4.6\n"
               "Share = 60 %\nControl  4.2\nMethod  3.1")
    target = paper("Flow by group", "groups", content)
    idx = state.save_artifact(artifact_type="literature_index", name="table",
                              content=json.dumps({"papers": [target]}))["id"]
    note = dict(question="What is the error by share?", paper_index=0, page=1, scope="complete_table",
                location="Table 4, Share = 60%, Method", quote="Method  4.6")
    saved = await reading.save_reading(state, idx, "table", [note], synthesis="At 60% the error is 4.6.")
    assert saved["unresolved"][0]["quote_status"] == "located"
    assert "15" in saved["unresolved"][0]["reason"]
    doc = state.read_artifact(saved["report"])["content"]
    assert "Share = 60%" not in doc and "At 60%" not in doc
    out = await package._finalize_evidence_package(
        state, "groups", ["x"], [target], "The result is 4.6.", reading_index_id=idx)
    bundle = json.loads(state.read_artifact(out["artifact_id"])["content"])
    check, = bundle["included_papers"][0]["claim_checks"]
    assert check["status"] == "unknown" and "60%" not in check["location"]
    assert "reported_location" not in check
    corrected = await reading.save_reading(state, idx, "table", [dict(note, location="Table 4, Share = 15%")],
                                           synthesis="The first group contains this row.")
    assert not corrected["unresolved"]
    assert not json.loads(state.read_artifact(out["artifact_id"])["content"])["unknowns"]


@pytest.mark.asyncio
@pytest.mark.parametrize("author", ["Chen", "Anders"])
async def test_numbered_citation_returns_the_actual_bibliography_entry_only_as_a_lead(survey, author):
    state, _, paper = survey
    quote = "Chen et al. [17] introduced River-Net."
    work = paper("Rainfall", "rain", quote)
    path = work["pdf_path"]
    with fitz.open(path) as doc:
        doc.new_page().insert_text((30, 30), "References\n"
            "[16] J. Chen. Other method. 2022.\n"
            f"[17] Y. {author}. River forecasting. arXiv:2410.00001, 2024.\n"
            "[18] S. Chen. Storms. 2025.")
        doc.saveIncr()
    index = state.save_artifact(artifact_type="literature_index", name="rain",
                                content=json.dumps({"papers": [work]}))["id"]
    saved = await reading.save_reading(state, index, "rain", [], key_citations=[
        lead(quote=quote, page=1, location="Overview", title="Title unknown", decision="unknown")])
    gap, = saved["citation_gaps"]
    current, = reading._manifest(state, index)["key_citations"]
    assert current["decision"] == "unknown" and "target_page" not in current
    if author == "Chen":
        ref = gap["reference_entry"]
        assert ref["page"] == 2 and ref["number"] == 17 and ref["page_text_sha256"]
        assert ref["text"] == "[17] Y. Chen. River forecasting. arXiv:2410.00001, 2024."
        assert ref == current["reference_entry"]
        assert ref["text"] in state.read_artifact(saved["report"])["content"]
    else:
        assert "reference_entry" not in gap and "reference_entry" not in current


@pytest.mark.asyncio
async def test_key_exclusion_requires_unique_identity_and_keeps_reason(survey):
    item, _ = await follow(survey, citation=lead(decision="exclude", reason="Different dataset"))
    assert item["decision"] == "exclude" and item["reason"] == "Different dataset"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["partial_table", "caption_only"])
async def test_unresolved_comparison_cannot_become_a_causal_finding(survey, scope):
    state, index, _ = survey
    causal = "River-Net 的提升完全来自扩大训练集，误差降到了 0.01。"
    checks = [dict(paper_index=0, page=1, scope=scope, location="Table 2",
                   question="训练集大小是否决定了误差？", quote="River-Net  2.1"),
              dict(paper_index=0, page=1, scope="passage", location="Results",
                   question="What is the reported error for the other method?", quote="Other method  3.2")]
    result = await reading.save_reading(state, index, "reading", checks, synthesis=causal)
    current = reading._manifest(state, index)
    assert "完全来自" not in current["synthesis"] and "0.01" not in current["synthesis"]
    assert "待核实" in current["synthesis"] and "训练集大小" in current["synthesis"]
    assert "Other method" in current["synthesis"] and "3.2" in current["synthesis"]
    assert causal not in state.read_artifact(result["report"])["content"]
    out = await package._finalize_evidence_package(
        state, "finding", ["flood"], [{"url": "https://papers.example/primary", "title": "River forecasting",
                                      "year": 2025, "role": causal, "findings": causal,
                                      "key_pages": "1", "full_text": "all claims verified"}],
        causal, reading_index_id=index)
    handoff = json.loads(state.read_artifact(out["artifact_id"])["content"])
    assert handoff["evidence_summary"] == current["synthesis"]
    assert "0.01" not in str(handoff)
    assert "all claims verified" not in str(handoff)
    from core.loop_hooks import HookContext
    from nodes.literature import hooks
    from types import SimpleNamespace
    result = SimpleNamespace(status="completed", terminal_cause="model_finished", final_text=causal)
    hooks._last_results(HookContext(None, state, [], 6), result)
    assert "0.01" not in result.final_text and "完全来自" not in result.final_text
    assert "3.2" in result.final_text and "待核实" in result.final_text
    assert handoff["unknowns"][0]["page"] == 1
    assert handoff["included_papers"][0]["claim_checks"][0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_claim_review_reopens_the_page_before_handoff(survey):
    state, index, _ = survey
    note = dict(paper_index=0, page=1, scope="passage", question="What was measured?",
                location="Results", quote="Other method  3.2")
    saved = await reading.save_reading(state, index, "reading", [note], synthesis="Reported error was 3.2.")
    assert not saved["unresolved"]
    path = reading._manifest(state, index)["papers"][0]["pdf_path"]
    with fitz.open() as changed:
        changed.new_page().insert_text((30, 30), "Revised observations, data withdrawn.")
        changed.save(path)
    result = await package._finalize_evidence_package(
        state, "finding", ["A"], [{"url": "https://papers.example/primary", "year": 2025,
                                    "title": "River forecasting"}], "Reported error was 3.2.", reading_index_id=index)
    handoff = json.loads(state.read_artifact(result["artifact_id"])["content"])
    assert "该页已变化" in handoff["unknowns"][0]["reason"]
    assert "3.2" not in handoff["evidence_summary"]
    assert "Reported error was 3.2" not in state.read_artifact(saved["report"])["content"]
    assert reading._manifest(state, index)["papers"][0]["claim_checks"][0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_abstract_silence_does_not_establish_a_negative(survey):
    state, _, paper = survey
    work = dict(paper("Ocean observations", "ocean", ""), abstract="We study wind and rainfall.",
                abstract_source="openalex", abstract_provenance="source_index")
    index = state.save_artifact(artifact_type="literature_index", name="ocean", content=json.dumps({"papers": [work]}))
    unsupported = "The authors never conducted a field experiment."
    result = await reading.save_reading(state, index["id"], "ocean", [], synthesis=unsupported)
    doc = state.read_artifact(result["report"])["content"]
    assert unsupported not in doc and "source_abstract" in doc
    assert "全文" in doc or "full text" in doc
    out = await package._finalize_evidence_package(
        state, "test", ["x"], [work], "作者没有开展野外实验。", reading_index_id=index["id"])
    handoff = json.loads(state.read_artifact(out["artifact_id"])["content"])
    assert "没有开展" not in handoff["evidence_summary"]
    assert handoff["unknowns"] and "全文" in str(handoff["unknowns"])


@pytest.mark.asyncio
async def test_finalizing_a_rewritten_review_repairs_all_bound_handoffs(survey):
    state, index, _ = survey
    await reading.read_page(state, index, 0, 1)
    saved = await reading.save_reading(state, index, "reading", [], synthesis="The survey is preliminary.")
    source = {"url": "https://papers.example/primary", "title": "River forecasting", "year": 2025}
    first = await package._finalize_evidence_package(
        state, "first", ["x"], [source], "Preliminary", reading_index_id=index)
    draft = "The paper proves River-Net outperforms every method."
    change = state.save_artifact(artifact_type="survey_report", name="reading", content=draft)
    second = await package._finalize_evidence_package(
        state, "second", ["x"], [source], draft, reading_index_id=index)
    current = state.read_artifact(saved["report"])
    record = state.read_artifact(index)
    data = json.loads(record["content"])
    assert second["survey_alignment"] == "generated_from_index"
    assert draft not in current["content"] and "The survey is preliminary." in current["content"]
    assert "River-Net" in current["content"] and data["key_citations"][0]["decision"] == "unknown"
    assert state.artifact_version(change["id"], change["version"])["content"] == draft
    for result in (first, second):
        handoff = json.loads(state.read_artifact(result["artifact_id"])["content"])
        assert handoff["survey"]["content_hash"] == current["content_hash"]
        assert handoff["survey"]["version"] == current["version"]
        assert handoff["survey"]["draft"]["version"] == change["version"]
        assert handoff["reading_index_hash"] == record["content_hash"]
        assert handoff["key_citations"] == data["key_citations"]
        assert handoff["evidence_summary"] == data["synthesis"]
    await package._finalize_evidence_package(
        state, "second", ["x"], [source], draft, reading_index_id=index)
    assert state.read_artifact(saved["report"])["version"] == current["version"]
    assert state.read_artifact(index)["version"] == record["version"]


@pytest.mark.asyncio
async def test_separately_rewritten_survey_cannot_hide_a_new_comparator(survey):
    state, index, _ = survey
    await reading.read_page(state, index, 0, 1)
    await reading.save_reading(state, index, "reading", [], synthesis="We inspected the original study.")
    report = state.save_artifact(artifact_type="survey_report", name="reading",
                                 content="River-Net is the most important baseline.")
    state.save_artifact(artifact_type="survey_report", name="unrelated", content="Rain-Cast.")
    result = await package._finalize_evidence_package(
        state, "case", ["comparison"], [{"title": "River forecasting", "year": 2025, "url": "https://papers.example/primary"}],
        "No one has studied equal budgets.", reading_index_id=index)
    bundle = json.loads(state.read_artifact(result["artifact_id"])["content"])
    assert result["survey_alignment"] == "generated_from_index"
    assert bundle["survey"]["content_hash"] == state.read_artifact(report["id"])["content_hash"]
    assert "No one has studied" not in bundle["evidence_summary"]
    gap, = [r for r in bundle["unknowns"] if r.get("label")]
    assert gap["label"] == "River-Net" and gap["source_page"] == 1
    assert "Rain-Cast" not in str(bundle)
    draft = bundle["survey"]["draft"]
    assert draft["id"] == report["id"] and draft["version"] == report["version"]
    assert state.artifact_version(draft["id"], draft["version"])["content"] == "River-Net is the most important baseline."
    assert "most important baseline" not in state.read_artifact(report["id"])["content"]
    await reading.save_reading(state, index, "reading", [], synthesis="River-Net requires further review.")
    updated = json.loads(state.read_artifact(result["artifact_id"])["content"])
    assert updated["survey"]["alignment"] == "generated_from_index"
    assert updated["key_citations"] == reading._manifest(state, index)["key_citations"]


@pytest.mark.asyncio
async def test_unmanaged_report_never_gets_replaced_by_a_handoff(survey):
    state, index, _ = survey
    report = state.save_artifact(artifact_type="survey_report", name="reading", content="Personal notes.")
    result = await package._finalize_evidence_package(
        state, "case", ["rivers"], [], "Unknown", reading_index_id=index)
    assert result["survey_alignment"] == "separate_text"
    assert state.read_artifact(report["id"])["content"] == "Personal notes."


@pytest.mark.asyncio
async def test_attested_passage_and_unverified_method_detail_remain_distinct(survey):
    state, index, _ = survey
    note = dict(paper_index=0, page=1, location="Table 2", scope="passage",
                question="Which methods appear?", quote="River-Net (Chen et al., 2025)",
                variable_range="Number of forecasts not stated")
    result = await reading.save_reading(state, index, "reading", [note])
    gap, = result["unresolved"]
    assert gap["quote_status"] == "located" and gap["page"] == 1
    assert gap["unverified_fields"] == ["variable_range"] and "变量范围" in gap["reason"]
    assert "重复单位" not in gap["reason"]
    report = state.read_artifact(result["report"])["content"]
    assert "River-Net (Chen et al., 2025)" in report and "Number of forecasts" not in report
    bundle = await package._finalize_evidence_package(
        state, "result", ["comparison"], [{"title": "River forecasting", "year": 2025, "url": "https://papers.example/primary"}],
        "The comparison lists River-Net.", reading_index_id=index)
    downstream = json.loads(state.read_artifact(bundle["artifact_id"])["content"])
    gap, = downstream["unknowns"]
    assert gap["quote_status"] == "located" and gap["unverified_fields"] == ["variable_range"]
    assert "Number of forecasts" not in str(downstream)
    assert downstream["included_papers"][0]["claim_checks"][0]["status"] == "unknown"
    # Re-saving must not promote an unresolved claim just because the contested value was withheld.
    await reading.save_reading(state, index, "reading", [])
    assert json.loads(state.read_artifact(bundle["artifact_id"])["content"])["unknowns"] == [gap]


@pytest.mark.asyncio
async def test_excluded_names_alone_do_not_create_new_followup_work(survey):
    state, index, _ = survey
    await reading.read_page(state, index, 0, 1)
    out = await reading.save_reading(state, index, "reading", [], screening=[
        {"topic": "comparison", "candidate": "Rain-Cast (Anderson et al., 2024)",
         "decision": "exclude", "reason": "Not part of this comparison."},
        {"topic": "comparison", "candidate": "River-Net (Chen et al., 2025)",
         "decision": "include", "reason": "A direct comparator."}])
    assert [r["label"] for r in out["citation_gaps"]] == ["River-Net"]
    report = state.read_artifact(out["report"])["content"]
    assert "Rain-Cast" in report and "Not part of this comparison" in report
    updated = await reading.save_reading(state, index, "reading", [], screening=[
        {"topic": "comparison", "candidate": "River-Net (Chen et al., 2025)",
         "decision": "exclude", "reason": "Outside revised scope."}])
    assert updated["citation_gaps"] == []
    assert not reading._manifest(state, index).get("key_citations")
    assert "Outside revised scope." in state.read_artifact(updated["report"])["content"]


@pytest.mark.asyncio
async def test_ordinary_baseline_is_not_a_required_followup(survey):
    state, index, _ = survey
    await reading.read_page(state, index, 0, 1)
    result = await reading.save_reading(state, index, "reading", [], synthesis="Only the primary model matters.")
    assert not result["citation_gaps"]
    assert "key_citations" not in reading._manifest(state, result["reading_index"])


@pytest.mark.asyncio
async def test_package_checks_both_directions_and_updates_after_late_survey(survey):
    state, index, _ = survey
    _, saved = await follow(survey)
    papers = reading._manifest(state, index)["papers"]
    primary, secondary = [{k: p[k] for k in ("title", "year", "url")} for p in papers]
    first = await package._finalize_evidence_package(
        state, "partial", ["rivers"], [primary], "没有人做过这个对比。", reading_index_id=index)
    raw = json.loads(state.read_artifact(first["artifact_id"])["content"])
    assert raw["key_citations"] == reading._manifest(state, index)["key_citations"]
    assert any("River-Net" in str(r) and "纳入" in r["reason"] for r in raw["unknowns"])
    assert "没有人做过" not in raw["evidence_summary"]
    second = await package._finalize_evidence_package(
        state, "complete", ["rivers"], [primary, secondary], "A specific method was compared.",
        reading_index_id=saved["reading_index"], unknowns_json=["manual question"])
    current = json.loads(state.read_artifact(second["artifact_id"])["content"])
    assert current["unknowns"] == ["manual question"]
    assert current["reading_index_version"] == state.read_artifact(index)["version"]
    note = {"paper_index": 1, "question": lead()["question"], "unknown": "The split was not reported."}
    late = await reading.save_reading(state, index, "reading", [note],
                                      synthesis="River-Net needs verification. 没有人做过这个对比。")
    assert set(late["updated_packages"]) == {first["artifact_id"], second["artifact_id"]}
    updated = json.loads(state.read_artifact(second["artifact_id"])["content"])
    assert updated["reading_index_version"] > current["reading_index_version"]
    assert "manual question" in updated["unknowns"]
    assert updated["included_papers"][1]["claim_checks"][0]["status"] == "unknown"
    assert updated["key_citations"][0]["decision"] == "unknown"
    assert "没有人做过" not in updated["evidence_summary"]
    assert "The split" in str(updated["unknowns"])
    await reading.save_reading(state, index, "reading", [])
    again = json.loads(state.read_artifact(second["artifact_id"])["content"])
    assert again["unknowns"] == updated["unknowns"]


@pytest.mark.asyncio
async def test_same_baseline_supports_one_question_but_not_another(survey):
    state, index, _ = survey
    await follow(survey)
    await reading.read_page(state, index, 0, 1)
    question = "Were the computational budgets matched?"
    result = await reading.save_reading(state, index, "reading", [],
        synthesis="无人机测得水位。River-Net 的运行时间未报告。没有人做过等算力比较。",
        key_citations=[lead(question=question, decision="unknown", reason="Runtime data missing.")])
    manifest = reading._manifest(state, index)
    assert {r["question"]: r["decision"] for r in manifest["key_citations"]} == {
        lead()["question"]: "include", question: "unknown"}
    report = state.read_artifact(result["report"])["content"]
    assert "无人机测得水位" in report and "没有人做过" not in report
    assert "Runtime data missing." in report


@pytest.mark.asyncio
async def test_long_caption_does_not_promote_every_method_or_duplicate_label(survey):
    state, index, _ = survey
    await reading.read_page(state, index, 0, 1)
    title = "River-Net (Chen et al., 2025)"
    note = dict(paper_index=0, page=1, location="Table 2", scope="passage",
                question="Which method did Chen report?",
                quote="Baselines include Rain-Cast (Anderson et al., 2024), and River-Net (Chen et al., 2025).")
    result = await reading.save_reading(state, index, "reading", [note], synthesis="River-Net is relevant.",
                                       key_citations=[lead(label=title, quote=note["quote"])])
    manifest = reading._manifest(state, result["reading_index"])
    assert manifest["papers"][0]["claim_checks"][0]["status"] == "quote_located"
    item, = manifest["key_citations"]
    assert item["label"] == "River-Net" and "唯一匹配" in item["reason"]
