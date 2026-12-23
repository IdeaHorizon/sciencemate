"""Review public behavior through registered tools, with only the model transport substituted."""
import json
from collections import Counter

import pytest

from core.llm import ModelRequestBinding
from core.state import State
from core.tool_request import ToolRequest
from nodes.literature.tools import academic_tool, reading, search_papers, strategy_transport  # noqa: F401


@pytest.fixture
def review(tmp_path):
    state = State.new("literature", tmp_path)
    idx = state.save_artifact(artifact_type="literature_index", name="survey", content='{"papers":[]}')["id"]
    request = ToolRequest(binding=ModelRequestBinding("reasoning", "", "compatible", "test-model",
                                                      "https://model.example", 32000, ""))
    return state, idx, request


def page(state, topic, titles, limit=1):
    papers = [dict(title=t, year=2024, doi=f"10.2345/{t.lower().replace(' ', '-')}",
                   abstract=f"We test {t} under ice.") for t in titles]
    return academic_tool.first_page(state, topic + " calibration", papers, {}, limit, topic=topic)


async def save(review, **args):
    state, idx, request = review
    return await request.execute("save_literature_reading", state,
                                 dict(index_id=idx, name="survey", checks=[], **args))


def reply(rows):
    return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(rows)}}]}


@pytest.mark.asyncio
async def test_screening_can_cite_the_end_of_a_long_abstract(review, monkeypatch):
    state, idx, _ = review
    finding = "Only the upstream measurements changed."
    abstract = "The experiment measured flow under the ice. " * 75 + finding
    academic_tool.first_page(state, "flow", [dict(title="River discharge", abstract=abstract)],
                             {}, 1, topic="river")
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        sent.extend(json.loads(body["messages"][1]["content"])["papers"])
        return reply([[0, "include", finding, "Reports changes in upstream discharge."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    assert [p["abstract"] for p in sent] == [abstract]
    assert result["screening_progress"]["screened"] == 1
    row, = json.loads(state.read_artifact(idx)["content"])["screening"]
    assert row["evidence"] == finding and row["evidence_field"] == "abstract"


@pytest.mark.asyncio
async def test_variable_batches_keep_every_record_and_isolate_a_large_abstract(review, monkeypatch):
    state, _, _ = review
    papers = [dict(title=f"Study {i}", abstract=a) for i, a in enumerate(
        ["河流沉积速率" * 400] * 6 + ["Depth. " * 3800] + ["Short."] * 27)]
    academic_tool.first_page(state, "flow", papers, {}, 1, topic="flow")
    batches = []

    async def model(url, headers, body, diagnostics, **kwargs):
        batch = json.loads(body["messages"][1]["content"])["papers"]
        batches.append(batch)
        return reply([[p["id"], "adjacent", p["title"], "Records depth in " + p["title"]] for p in batch])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    assert result["screening_progress"]["screened"] == len(papers)
    assert max(map(len, batches)) == 24
    assert all(len(b) == 1 or len(json.dumps(b, ensure_ascii=False).encode()) <= 24 * 1024 for b in batches)
    assert Counter((p["title"], p["abstract"]) for b in batches for p in b) == Counter(
        (p["title"], p["abstract"]) for p in papers)


@pytest.mark.asyncio
async def test_small_window_resumes_oversize_entry_only_on_larger_model(review, monkeypatch):
    state, idx, _ = review
    small = ToolRequest(binding=ModelRequestBinding("reasoning", "", "compatible", "small",
                                                   "https://model.example", 8192, ""))
    articles = [dict(title="Long trial", abstract="潮汐影响输沙量。" * 900),
                dict(title="Short trial", abstract="Flow measurements.")]
    academic_tool.first_page(state, "flow", articles, {}, 1, topic="river")
    submissions = []

    async def model(url, headers, body, diagnostics, **kwargs):
        papers = json.loads(body["messages"][1]["content"])["papers"]
        submissions.append((body["model"], [p["abstract"] for p in papers]))
        return reply([[p["id"], "adjacent", p["title"], "Examines tides in " + p["title"]] for p in papers])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    first = await save((state, idx, small), screening_scope="all")
    assert submissions == [("small", [articles[1]["abstract"]])]
    assert first["model_review"]["requests"] == 1
    assert first["model_review"]["errors"] == {"input_too_long": 1}
    assert first["screening_progress"]["unscreened"] == 1
    assert first["screening_progress"]["next_call"]["tool"] == "read_literature_candidates"
    assert "超出" in state.read_artifact(first["report"])["content"]
    second = await save(review)
    assert second["screening_progress"]["screened"] == 2
    assert submissions[1:] == [("test-model", [articles[0]["abstract"]])]
    assert "screening_failures" not in reading._manifest(state, idx)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 413])
async def test_provider_context_rejection_splits_only_that_batch(review, monkeypatch, status):
    import httpx

    state, idx, _ = review
    page(state, "river", ["Flow upstream", "Long estuary survey", "Midstream survey"])
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        batch = json.loads(body["messages"][1]["content"])["papers"]
        calls.append([p["title"] for p in batch])
        if "Long estuary survey" in calls[-1]:
            httpx.Response(status, request=httpx.Request("POST", url),
                           json={"error": {"code": "context_length_exceeded",
                                           "message": "Sensitive details here"}}).raise_for_status()
        return reply([[p["id"], "adjacent", p["title"], "Measures depth in " + p["title"]] for p in batch])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    res = await save(review, screening_scope="all")
    assert res["screening_progress"]["screened"] == 2
    assert res["model_review"]["errors"] == {"input_too_long": 1}
    assert len(calls) == res["model_review"]["requests"] == 5
    assert "Sensitive details" not in state.read_artifact(res["report"])["content"]
    assert "Sensitive details" not in state.read_artifact(idx)["content"]


@pytest.mark.asyncio
async def test_provider_rejecting_even_single_rows_does_not_retry_entire_pool(review, monkeypatch):
    import httpx

    state, _, _ = review
    page(state, "river", [f"Flow station {i}" for i in range(96)])
    attempts = []

    async def reject(url, headers, body, diagnostics, **kwargs):
        attempts.append(len(json.loads(body["messages"][1]["content"])["papers"]))
        httpx.Response(413, request=httpx.Request("POST", url)).raise_for_status()

    monkeypatch.setattr(strategy_transport, "request_completion", reject)
    res = await save(review, screening_scope="all")
    assert attempts.count(1) == 4 and len(attempts) < 24
    assert res["screening_progress"]["unscreened"] == 96
    assert not res["model_review"].get("invalid")


@pytest.mark.asyncio
async def test_report_counts_title_only_papers_separately_across_topics(review, monkeypatch):
    state, _, _ = review
    shared = dict(title="River flow", doi="10.1234/flow")
    academic_tool.first_page(state, "river", [shared, dict(title="Bed changes", abstract="  ")],
                             {}, 1, topic="river")
    academic_tool.first_page(state, "tidal", [dict(shared, abstract="Upstream flow increases.")],
                             {}, 1, topic="tide")

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        return reply([[p["id"], "adjacent", p["title"], f"Measures {p['title']} for {data['topic']}"]
                      for p in data["papers"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review)
    progress = result["screening_progress"]
    assert progress["batch_reviewed"] == 2
    assert progress["batch_with_abstract"] == progress["batch_title_only"] == 1
    report = state.read_artifact(result["report"])["content"]
    assert "1 篇附有摘要" in report and "1 篇只有题名" in report


@pytest.mark.asyncio
async def test_short_qwen_screening_reserves_output_for_decisions(review, monkeypatch):
    state, idx, _ = review
    page(state, "flow", ["Ice floes"])
    request = ToolRequest(binding=ModelRequestBinding("reasoning", "", "compatible", "qwen3.8-flash-next",
                                                      "https://model.example", 32000, ""))
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        sent.append(body)
        if body.get("chat_template_kwargs") != {"enable_thinking": False}:
            return {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
        return reply([[0, "adjacent", "Ice floes", "Floe shape without flow measurements."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    res = await save((state, idx, request), screening_scope="all")
    assert res["screening_progress"]["screened"] == 1
    assert len(sent) == 1 and "reasoning_effort" not in sent[0]


@pytest.mark.asyncio
async def test_multitopic_review_checks_unseen_papers_and_keeps_main_receipts_distinct(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", ["Sediment size", "River flow", "Lunar craters"])
    page(state, "river", ["Sediment size", "River flow"])
    page(state, "coast", ["River flow", "Salt intrusion"])
    agent_seen = set(state.hook_state[academic_tool.SEEN_KEY])
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        assert url == "https://model.example/v1/chat/completions" and body["model"] == "test-model"
        assert len(body["messages"]) == 2
        data = json.loads(body["messages"][1]["content"])
        rows = []
        for p in data["papers"]:
            title = p["title"]
            sent.append((data["topic"], title))
            if title == "Lunar craters":
                rows.append([p["id"], "exclude", "Lunar craters", "Craters concern planetary surfaces."])
            else:
                rows.append([p["id"], "include", title + " under ice",
                             f"Tests {title} for {data['topic']} in ice."])
        return reply(rows)

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    res = await save(review, screening=[dict(topic="river", candidate="Sediment size",
                                             decision="include", reason="Measures grain size.")])
    assert res["status"] == "success"
    assert Counter(sent) == Counter([("river", "River flow"), ("river", "Lunar craters"),
                                     ("coast", "River flow"), ("coast", "Salt intrusion")])
    assert set(state.hook_state[academic_tool.SEEN_KEY]) == agent_seen
    stats = res["screening_progress"]
    assert stats["screened"] == 4 and stats["unscreened"] == 0
    assert "next_call" not in stats
    rows = json.loads(state.read_artifact(idx)["content"])["screening"]
    assert len(rows) == len({r["reason"] for r in rows}) == 5
    assert sum("batch_id" in r for r in rows) == 4
    assert any(r.get("evidence") == "Salt intrusion under ice" for r in rows)
    assert any(r.get("reason") == "Measures grain size." for r in rows)
    assert (await academic_tool.read_candidates(state, "next", index_id=idx))["delivery_status"] == "all_screened"
    again = await save(review)
    assert len(sent) == 4 and again["screening_progress"]["screened"] == 4


@pytest.mark.asyncio
async def test_aliases_bind_to_exact_subquestions_and_require_evidence_for_direction(review, monkeypatch):
    from nodes.literature.tools import survey_screening
    state, idx, _ = review
    question = "针对河口，分别看潮汐促进输沙、泥沙改变流速。"
    monkeypatch.setattr(survey_screening, "_question", lambda s: question)
    page(state, "tide_transport", ["Tides raise sediment transport in estuaries",
                                   "Tides limit sediment transport in estuaries"])
    page(state, "sediment_speed", ["Sediment slows currents in estuaries"])
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        sent.append(data)
        if "topics" in data:
            return reply([{"topic": "sediment_speed", "focus": "泥沙改变流速", "population": "河口"},
                          ["tide_transport", "潮汐促进输沙", "河口"]])
        if "records" in data:
            assert "question" not in data and len(data["records"]) == 1
            checked = data["records"][0]
            assert checked["focus"] in question and checked["excerpts"]["subject"] == "estuaries"
            assert checked["population"] == "河口"
            assert not all(f in str(data) for f in ("泥沙改变流速", "潮汐促进输沙"))
            # Some providers omit the outer array for a one-record confirmation.
            return reply([checked["id"], True, True, True, True, "研究对象和变化方向一致。"])
        if data["topic"] == "sediment_speed":
            return reply([[0, "direct", ["estuaries", "Sediment", "slows currents"], "研究泥沙如何降低河口流速。"]])
        if len(data["papers"]) == 1:
            return reply([[0, "adjacent", "limit sediment transport", "潮汐减弱输沙，作用方向相反。"]])
        return reply([[0, "inspect", ["estuaries", "Tides", "raise sediment transport"], "研究河口潮汐促进输沙。"],
                      [1, "direct", ["estuaries", "Tides", "raise sediment transport"], "第二条并不包含这段原文。"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review)
    assert result["screening_progress"]["screened"] == 3
    assert len(sent) == 6 and result["model_review"]["confirmation_requests"] == 2
    assert all(row["focus"] in question for row in sent if "papers" in row)
    rows = {r["candidate"]: r for r in reading._manifest(state, idx)["screening"]}
    positive = rows["Tides raise sediment transport in estuaries"]
    assert positive["inspect"] and positive["focus"] == "潮汐促进输沙"
    assert positive["population"] == "河口"
    assert positive["support"]["objective"] == "raise sediment transport"
    assert rows["Tides limit sediment transport in estuaries"]["relevance"] == "adjacent"
    assert len([p for p in sent if len(p.get("papers", ())) == 1 and p["topic"] == "tide_transport"]) == 1
    assert "raise sediment transport" in state.read_artifact(result["report"])["content"]


@pytest.mark.asyncio
async def test_verification_isolates_literal_topics_and_rejects_invented_population(review, monkeypatch):
    from nodes.literature.tools import survey_screening
    state, idx, _ = review
    question = "河口研究。查潮汐输沙、泥沙改变流速。交付短报告。"
    monkeypatch.setattr(survey_screening, "_question", lambda s: question)
    page(state, "潮汐输沙", ["Estuarine tidal sediment"])
    page(state, "泥沙改变流速", ["Sediment slows currents in estuaries"])
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        calls.append(data)
        if "topics" in data:
            return reply([["潮汐输沙", "潮汐输沙", "河口"], ["泥沙改变流速", "泥沙改变流速", "湖泊"]])
        if "records" in data:
            row, = data["records"]
            assert "湖泊" not in str(data)
            if row["focus"] == "潮汐输沙":
                assert row["population"] == "河口" and "改变流速" not in str(data)
            return reply([0, True, True, True, True, "涉及河口范围。"])
        if data["topic"] == "潮汐输沙":
            return reply([[0, "direct", ["Estuarine", "tidal", "sediment"], "研究潮汐输沙。"]])
        return reply([[0, "direct", ["estuaries", "Sediment", "slows currents"], "泥沙减缓河口流速。"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review)
    assert result["screening_progress"]["screened"] == 2
    assert len(calls) == 5 and "湖泊" not in str(reading._manifest(state, idx))


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", range(4))
async def test_only_check_direct_candidates_and_downgrade_a_scope_mismatch(review, monkeypatch, mismatch):
    from nodes.literature.tools import survey_screening
    state, idx, _ = review
    monkeypatch.setattr(survey_screening, "_question", lambda s: "河口潮汐促进输沙")
    page(state, "潮汐促进输沙", ["River sediment", "Tides raise sediment transport in flumes"])
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        calls.append(data)
        if "papers" in data:
            return reply([[0, "adjacent", "River sediment", "河道泥沙只作背景。"],
                          [1, "inspect", ["flumes", "Tides", "raise sediment transport"], "潮汐改变输沙。"]])
        assert [p["id"] for p in data["records"]] == [1]
        flags = [True] * 4
        flags[mismatch] = False
        return reply([[1, *flags, "水槽内观察到的潮汐输沙只作对照。"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    res = await save(review, screening_scope="all")
    assert len(calls) == 2 and not res["model_review"]["inspect"]
    assert res["screening_progress"]["unscreened"] == 0
    rows = reading._manifest(state, idx)["screening"]
    row = next(r for r in rows if r.get("support"))
    assert row["relevance"] == "adjacent" and row["decision"] == "include" and not row.get("inspect")
    assert "水槽" in row["reason"] and len(row["confirmation"]) == 4
    proof = json.loads((state.root / "literature-screening" / (row["batch_id"] + ".json")).read_text())
    assert json.loads(proof["confirmation"]["response"])[0][mismatch + 1] is False
    await save(review)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["offline", "wrong_type", "collision"])
async def test_unconfirmed_direct_stays_pending_and_other_decisions_survive(review, monkeypatch, bad):
    import httpx
    from nodes.literature.tools import survey_screening
    state, idx, _ = review
    monkeypatch.setattr(survey_screening, "_question", lambda s: "潮汐输沙")
    page(state, "潮汐输沙", ["River sediment", "Tides raise sediment transport in estuaries"])
    asked = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        if "papers" in data:
            asked.extend(p["title"] for p in data["papers"])
            return reply([[p["id"], "adjacent", "River sediment", "只讨论河道泥沙。"] if p["title"] == "River sediment"
                          else [p["id"], "direct", ["estuaries", "Tides", "raise sediment transport"], "潮汐增加输沙。"]
                          for p in data["papers"]])
        if bad == "offline":
            httpx.Response(503, request=httpx.Request("POST", url)).raise_for_status()
        i = data["records"][0]["id"]
        one = [i, True, True, "yes" if bad == "wrong_type" else True, True, "河口潮汐增加输沙。"]
        return reply([one, one] if bad == "collision" else [one])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    res = await save(review, screening_scope="all")
    assert res["screening_progress"]["unscreened"] == 1
    assert [r["candidate"] for r in reading._manifest(state, idx)["screening"]] == ["River sediment"]
    if bad == "offline":
        assert res["model_review"]["errors"] == {"HTTP_503": 1}
    bad = None
    done = await save(review)
    assert done["screening_progress"]["screened"] == 2
    assert asked.count("River sediment") == 1


@pytest.mark.asyncio
async def test_named_focus_needs_no_planner_and_cannot_substitute_one_weak_cue(review, monkeypatch):
    from nodes.literature.tools import survey_screening
    state, idx, _ = review
    monkeypatch.setattr(survey_screening, "_question", lambda s: "查潮汐输沙的论文。")
    page(state, "潮汐输沙", ["River sediment"])
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        sent.append(data)
        return reply([[0, "inspect", "River sediment", "This mentions only sediment."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    res = await save(review, screening_scope="all")
    assert res["screening_progress"]["unscreened"] == 1
    assert not res["model_review"]["inspect"]
    assert all("papers" in r for r in sent)


@pytest.mark.asyncio
async def test_same_title_independent_records_can_have_the_same_supported_reason(review, monkeypatch):
    state, idx, _ = review
    title = "Dune migration"
    papers = [dict(title=title, doi=f"10.7777/p{i}", year=year) for i, year in enumerate((1997, 2024))]
    academic_tool.first_page(state, "flow", papers, {}, 1, topic="flow")
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        items = json.loads(body["messages"][1]["content"])["papers"]
        calls.append(len(items))
        return reply([[p["id"], "exclude", title, "The title concerns dunes, not ice motion."] for p in items])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    out = await save(review, screening_scope="all")
    assert out["screening_progress"]["screened"] == 2
    rows = reading._manifest(state, idx)["screening"]
    assert len({r["identity"] for r in rows}) == 2
    assert {r["candidate_index"] for r in rows} == {0, 1}
    assert all(r.get("batch_id") and r["evidence"] == title for r in rows)
    assert (await save(review))["screening_progress"]["screened"] == 2
    assert calls == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "Survey of landforms in contrasting environments. " * 30],
                         ids=["short", "same-opening"])
async def test_same_title_is_not_enough_to_accept_a_copied_decision(review, monkeypatch, prefix):
    state, _, _ = review
    title = "Dune migration"
    papers = [dict(title=title, doi=f"10.7777/p{i}", abstract=prefix + a) for i, a in enumerate(
        ("Sand transport in deserts", "Moving ice and underwater dunes"))]
    academic_tool.first_page(state, "flow", papers, {}, 1, topic="flow")

    async def model(url, headers, body, diagnostics, **kwargs):
        return reply([[i, "exclude", title, "The title concerns dunes, not ice motion."] for i in (0, 1)])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    out = await save(review, screening_scope="all")
    assert out["screening_progress"]["unscreened"] == 2
    assert out["screening_progress"]["next_call"]["tool"] == "read_literature_candidates"


@pytest.mark.asyncio
async def test_shared_notes_get_individual_support_retrying_only_bad_rows(review, monkeypatch):
    state, idx, _ = review
    titles = ["Tracer washout", "Heat transport", "Orbital forcing", "Spring thaw", "Summer flood"]
    river = page(state, "river", titles, limit=5)
    page(state, "coast", ["Beach slope"])
    batches = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        names = [r["title"] for r in data["papers"]]
        if data["topic"] == "coast":
            return reply([[0, "include", "Beach slope", "Relates beach gradient to ice."]])
        batches.append(names)
        if len(batches) == 1:
            return reply([[0, "include", "Tracer washout", "Follows the dye plume."],
                          [1, "exclude", "Orbital forcing", "Evidence belongs to the wrong record."],
                          [2, "exclude", "Orbital forcing", "Unrelated method."],
                          [3, "exclude", "Spring thaw", "Unrelated method."],
                          [4, "include", "Summer flood", "Assesses flooding."],
                          [4, "exclude", "Summer flood", "Conflicting row."]])
        return reply([[r["id"], "include", r["title"], "Tests " + r["title"] + " in ice."]
                      for r in data["papers"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening=[dict(topic="river", search_id=river["search_id"],
                        candidate_indexes=list(range(5)), decision="include", reason="Broad river group.")])
    assert batches == [titles, titles[1:]]
    assert result["screening_progress"]["unscreened"] == 0
    records = json.loads(state.read_artifact(idx)["content"])["screening"]
    assert len(records) == len({r["reason"] for r in records}) == 6
    report = state.read_artifact(result["report"])["content"]
    assert "Broad river group" not in report and "Follows the dye plume." in report
    assert all(row["evidence"] in row["candidate"] for row in records)


@pytest.mark.asyncio
async def test_transport_outage_preserves_work_and_resumes_only_the_gap(review, monkeypatch):
    import httpx
    state, idx, _ = review
    page(state, "river", ["Flow profile"])
    page(state, "coast", ["Storm surge"])
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        topic = json.loads(body["messages"][1]["content"])["topic"]
        sent.append(topic)
        if topic == "coast" and sent.count(topic) == 1:
            raise httpx.ReadTimeout("test detail that must not be persisted")
        if topic == "river":
            return reply([[0, "include", "Flow profile", "Calculates velocity profiles."]])
        return reply([[0, "include", "Storm surge", "Reports storm-driven water levels."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    first = await save(review)
    assert first["status"] == "success"
    assert first["screening_progress"]["screened"] == first["screening_progress"]["unscreened"] == 1
    assert "test detail" not in str(first) and "test detail" not in state.read_artifact(idx)["content"]
    gap = await academic_tool.read_candidates(state, "next", index_id=idx)
    assert [p["title"] for p in gap["papers"]] == ["Storm surge"]
    assert (await save(review))["screening_progress"]["screened"] == 2
    assert Counter(sent) == Counter(river=1, coast=2)


@pytest.mark.asyncio
async def test_only_targeted_lookups_must_not_expand_to_whole_pool(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", ["Flow profile"])
    page(state, "coast", ["Storm surge"])
    calls = []

    async def model(*args, **kwargs):
        calls.append(True)
        return reply([])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    for mode in ("targeted_lookup", "method_lookup", "contradiction_check"):
        state.hook_state["_request_mode"] = mode
        assert (await save(review))["screening_progress"]["unscreened"] == 2
    assert not calls


@pytest.mark.asyncio
async def test_explicit_limits_do_not_spend_model_budget_and_single_topic_can_opt_in(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", ["Channel shape"])
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        sent.append(data["topic"])
        return reply([[0, "include", "Channel shape", "Relates geometry to water flow."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    assert (await save(review))["screening_progress"]["screened"] == 0
    result = await save(review, screening_scope="all")
    assert result["screening_progress"]["screened"] == 1
    assert result["model_review"]["recorded"] == 1
    page(state, "coast", ["Tidal flat"])
    for kwargs in (dict(screening_scope="selected"), dict(screening_stop="budget_exhausted")):
        assert (await save(review, **kwargs))["screening_progress"]["unscreened"] == 1
    assert sent == ["river"]


@pytest.mark.asyncio
async def test_compatible_formats_do_not_confuse_or_invent_row_numbers(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", ["Drop formation", "Turbulent wake", "Wave tank", "Wrong label"])
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        sent = json.loads(body["messages"][1]["content"])["papers"]
        calls.append([row["title"] for row in sent])
        if len(calls) == 1:
            return reply([["0", "include", "Drop formation", "Shows water droplets."],
                          {"id": "1", "decision": "include", "cue": "Turbulent wake",
                           "reason": "Simulates wake mixing."},
                          {"id": 2, "decision": "exclude", "cue": "Wave tank",
                           "reason": "Wave tank omits river currents."},
                          ["03", "exclude", "Wrong label", "Unreliable number."]])
        return reply([[False, "include", "Wrong label", "Booleans are not positions."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    assert calls[1] == ["Wrong label"]
    assert result["screening_progress"]["screened"] == 3
    assert result["screening_progress"]["awaiting_decision"] + result["screening_progress"]["unseen"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["question", "keywords"])
async def test_late_search_extends_one_active_review_without_revisiting_prior_papers(review, monkeypatch, mode):
    from nodes.literature.tools import archive_papers  # noqa: F401
    state, idx, request = review
    page(state, "river", ["Tracer concentration"])
    page(state, "coast", ["Sea level"])
    titles = []

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        rows = []
        for paper in data["papers"]:
            title = paper["title"]
            titles.append(title)
            rows.append([paper["id"], "include", title, "Tests " + title + " variation."])
        return reply(rows)

    async def late(state, query, **kwargs):
        return page(state, "river", ["Tracer concentration", "Silt erosion"])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    monkeypatch.setattr(academic_tool, "search", late)
    monkeypatch.setattr(search_papers, "_search_papers", late)
    assert (await save(review))["screening_progress"]["unscreened"] == 0
    args = dict(query="new sediment retrieval", query_mode=mode)
    result = await request.execute("search_papers", state, args)
    assert Counter(titles) == Counter(["Tracer concentration", "Sea level", "Silt erosion"])
    assert result["review_update"]["recorded"] == 1
    assert reading._manifest(state, idx)["screening_coverage"]["screened"] == 3
    await request.execute("search_papers", state, args)
    assert len(titles) == 3
    assert "Silt erosion" in state.read_artifact("survey_report__survey")["content"]


@pytest.mark.asyncio
async def test_screening_cannot_rule_out_an_experiment_without_reading_it(review, monkeypatch):
    from nodes.literature.tools.candidate_review import CandidatePool
    from nodes.literature.tools.finalize_evidence_package import _finalize_evidence_package

    state, idx, _ = review
    page(state, "river", ["Bank collapse"])

    async def model(*args, **kwargs):
        return reply([[0, "exclude", "Bank collapse", "研究河岸坍塌，不含任何流速对照实验。"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    manifest = reading._manifest(state, idx)
    row, = manifest["screening"]
    assert row["decision"] == "exclude" and row["evidence"] == "Bank collapse"
    assert "不含任何" not in row["reason"] and "未能确认" in row["reason"]
    assert "流速对照实验" in row["reason"] and "河岸坍塌" in row["reason"]
    assert row["reason"] in state.read_artifact(result["report"])["content"]
    pool = CandidatePool(state)
    assert pool.current_review(row)
    assert not pool.current_review(dict(row, reason="Another reason."))
    assert not pool.current_review(dict(row, decision="include"))
    assert (await save(review, screening_scope="selected"))["screening_progress"]["screened"] == 1
    bundle = await _finalize_evidence_package(
        state, "summary", ["river"], [], "Screened.", reading_index_id=idx,
        excluded_papers_json=[{"title": "Bank collapse", "reason": "仅题名；无任何流速对照，未做温度实验。"},
                              {"title": "无监督实验", "reason": "无监督实验，未读全文。尚无任何证据。"},
                              {"title": "Ice", "reason": "The study does not report any data on ice."}])
    content = json.loads(state.read_artifact(bundle["artifact_id"])["content"])
    assert content["screening"] == [row]
    first, other, ice = content["excluded_papers"]
    assert "流速对照" in first["reason"] and "温度实验" in first["reason"]
    assert "无任何" not in first["reason"] and "未做" not in first["reason"]
    assert other == {"title": "无监督实验", "reason": "无监督实验，未读全文。尚无任何证据。"}
    assert ice["reason"] == "It remains unclear whether the study reports any data on ice."


@pytest.mark.asyncio
async def test_tampered_batch_receipt_does_not_validate_a_decision(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", ["Bank collapse"])

    async def model(*args, **kwargs):
        return reply([[0, "include", "Bank collapse", "Reports bank instability."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    assert result["screening_progress"]["screened"] == 1
    receipt = next((state.root / "literature-screening").glob("*.json"))
    receipt.write_bytes(receipt.read_bytes() + b" ")
    assert (await save(review, screening_scope="selected"))["screening_progress"]["unscreened"] == 1


@pytest.mark.asyncio
async def test_high_priority_lead_can_be_read_but_does_not_prove_a_full_text_claim(review, monkeypatch):
    state, idx, _ = review
    first = page(state, "river", ["Water level", "Grain motion"])
    page(state, "coast", ["Tidal zone"])

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        if data["topic"] == "coast":
            return reply([[0, "exclude", "Tidal zone", "Concerns tidal zones only."]])
        return reply([[0, "include", "Water level", "Water level gives supporting context."],
                      [1, "inspect", "Grain motion under ice", "Directly measures grain motion in ice."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, synthesis="No study has measured grain motion.")
    assert result["screening_progress"]["screened"] == 3
    assert result["model_review"]["inspect"][0]["search_id"] == first["search_id"]
    assert result["model_review"]["inspect"][0]["candidate_index"] == 1
    data = reading._manifest(state, idx)
    assert data["papers"] == [] and "No study has" not in data["synthesis"]
    lead = next(row for row in data["screening"] if row["candidate"] == "Grain motion")
    assert lead["decision"] == "include" and lead["evidence_field"] == "abstract"
    report = state.read_artifact(result["report"])["content"]
    assert "初筛" in report and "摘要片段" in report and "Grain motion under ice" in report
    assert "主对话" in report and "分批" in report
    detail = await academic_tool.read_candidates(state, first["search_id"], offset=1, detail=True)
    assert detail["papers"][0]["title"] == "Grain motion"


@pytest.mark.asyncio
async def test_large_screening_keeps_every_reason_in_index_but_highlights_next_reads_in_survey(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", [f"Bank structure {i}" for i in range(80)])
    page(state, "coast", ["Coral distribution"])

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        return reply([[row["id"], "inspect" if row["title"] == "Bank structure 73" else "exclude",
                       row["title"], "Involves " + row["title"] + " under ice."] for row in data["papers"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review)
    data = reading._manifest(state, idx)
    assert len(data["screening"]) == 81
    report = state.read_artifact(result["report"])["content"]
    assert "Bank structure 73" in report
    assert "阅读索引" in report and "screening" in report
    assert report.count("Involves ") < 10
    assert "保留 1" in report and "排除 79" in report


@pytest.mark.asyncio
async def test_declared_topic_search_limit_is_shared_by_modes_but_allows_saved_reads(review, monkeypatch):
    state, _, request = review
    calls = []

    async def search(state, query, **kwargs):
        calls.append(query)
        return page(state, kwargs["topic"], ["Salinity measurement"])

    monkeypatch.setattr(academic_tool, "search", search)
    monkeypatch.setattr(search_papers, "_search_papers", search)
    one = await request.execute("search_papers", state, dict(topic="Estuary", query="water", topic_search_limit=1))
    blocked = await request.execute("search_papers", state, dict(topic="estuary", query="ocean", query_mode="keywords"))
    assert calls == ["water"]
    assert one["topic_budget"]["remaining"] == 0
    assert blocked["delivery_status"] == "topic_search_limit"
    assert blocked["topic_budget"]["search_ids"] == [one["search_id"]]
    assert "candidate_count" not in blocked
    assert (await academic_tool.read_candidates(state, one["search_id"], offset=0, detail=True))["papers"]
    await request.execute("search_papers", state, dict(topic="coast", query="beaches"))
    await request.execute("search_papers", state, dict(topic="coast", query="waves"))
    assert calls == ["water", "beaches", "waves"]


@pytest.mark.asyncio
async def test_no_implicit_limit_on_searches_or_same_topic_reformulation(review, monkeypatch):
    state, _, request = review
    calls = []

    async def search(state, query, **kwargs):
        calls.append(query)
        return page(state, "river", [])

    monkeypatch.setattr(academic_tool, "search", search)
    for i in range(3):
        result = await request.execute("search_papers", state, dict(topic="river", query="river %s" % i))
        assert "topic_budget" not in result
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_opposite_direction_is_a_comparator_not_primary_evidence(review, monkeypatch):
    from nodes.literature.tools.citation_review import table_leads, mentioned_leads

    state, idx, _ = review
    page(state, "induce crystallization", ["Thermal nucleation", "Solvent inhibits nucleation",
                                          "Wind measurements", "Rate of crystal growth"])

    async def model(url, headers, body, diagnostics, **kwargs):
        return reply([[0, "inspect", "Thermal nucleation", "Tests heating as a trigger."],
                      [1, "adjacent", "Solvent inhibits nucleation", "Suppresses nucleation, the reverse direction."],
                      [2, "exclude", "Wind measurements", "Meteorological measurements."],
                      [3, "direct", "crystal growth", "Measures crystal growth."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    assert result["screening_progress"]["screened"] == 4
    assert [l["candidate_index"] for l in result["model_review"]["inspect"]] == [0]
    data = reading._manifest(state, idx)
    relation = {r["candidate"]:r["relevance"] for r in data["screening"]}
    assert relation == {"Thermal nucleation": "direct", "Solvent inhibits nucleation": "adjacent",
                        "Wind measurements": "outside", "Rate of crystal growth": "direct"}
    assert "对照或背景" in state.read_artifact(result["report"])["content"]
    source = {"title": "Phase transitions", "doi": "10.1245/phase"}
    assert table_leads(state, source, 1, "Table 1: Solvent (Martin et al., 2021)", "abc")
    data["papers"] = [source]
    assert not list(mentioned_leads(state, data))
    # A direct mention in the actual review must still be traced.
    data["synthesis"] = "The Solvent method needs to be checked."
    assert len(list(mentioned_leads(state, data))) == 1


@pytest.mark.asyncio
async def test_isolated_unverifiable_reason_gets_a_last_literal_title_check(review, monkeypatch):
    state, idx, _ = review
    page(state, "transport", ["Moving banks", "Suspended sediment"])
    cases = [
        [[0, "direct", "Moving banks", "Examines lateral motion."],
         [1, "direct", "Suspended sediment", "No study has looked at this."]],
        [[0, "direct", "Nonexistent phrase", "Tests suspended transport."]],
        [[0, "direct", "Suspended sediment", "Follows suspended material."]],
    ]
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        papers = json.loads(body["messages"][1]["content"])["papers"]
        sent.append([p["title"] for p in papers])
        return reply(cases.pop(0))

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    assert result["screening_progress"]["unscreened"] == 0
    assert sent == [["Moving banks", "Suspended sediment"], ["Suspended sediment"], ["Suspended sediment"]]
    assert reading._manifest(state, idx)["screening"][-1]["reason"] == "Follows suspended material."


@pytest.mark.asyncio
async def test_short_synthesis_does_not_hide_the_candidate_review_action(review, monkeypatch):
    state, idx, request = review
    page(state, "river", ["Flood extent", "Overflow"])
    page(state, "coast", ["Beach slope"])
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        names = json.loads(body["messages"][1]["content"])["papers"]
        calls.extend(p["title"] for p in names)
        return reply([[p["id"], "adjacent", p["title"], "Studies " + p["title"]] for p in names])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    res = await save(review, screening_scope="selected", synthesis="A short survey.",
                     screening=[dict(topic="river", candidate="Flood extent", decision="include",
                                     reason="Maps the flooded area.")])
    progress = res["screening_progress"]
    assert not calls and progress["unscreened"] == 2
    assert "user" in progress["scope_guidance"]
    follow = progress["next_call"]
    assert follow["tool"] == "save_literature_reading" and follow["args"]["screening_scope"] == "auto"
    assert "scope_guidance" not in reading._manifest(state, idx)["screening_coverage"]
    done = await request.execute(follow["tool"], state, follow["args"])
    assert done["screening_progress"]["unscreened"] == 0
    assert sorted(calls) == ["Beach slope", "Overflow"]
    assert "A short survey." in state.read_artifact(done["report"])["content"]


@pytest.mark.asyncio
async def test_user_stops_and_targeted_lookups_never_suggest_expanding_review(review):
    state, idx, _ = review
    page(state, "river", ["Flood extent"])
    page(state, "coast", ["Beach slope"])
    for mode, stop in [("targeted_lookup", "in_progress"), ("landscape", "budget_exhausted")]:
        state.hook_state["_request_mode"] = mode
        res = await save(review, screening_scope="selected", screening_stop=stop)
        assert "scope_guidance" not in res["screening_progress"]
        assert res["screening_progress"]["next_call"]["tool"] == "read_literature_candidates"


@pytest.mark.asyncio
async def test_partial_time_window_resumes_only_the_unscreened_batch(review, monkeypatch):
    import asyncio
    from nodes.literature.tools import survey_screening

    state, idx, request = review
    page(state, "coast", ["Shelf tide"])
    page(state, "river", ["Braided channel"])
    sent = []

    async def model(url, headers, body, diagnostics, **kwargs):
        title = json.loads(body["messages"][1]["content"])["papers"][0]["title"]
        sent.append(title)
        if title == "Shelf tide" and sent.count(title) == 1:
            await asyncio.sleep(1)
        return reply([[0, "direct", title, f"Measures {title} evolution."]])

    # Shorten only the local screening window. The first batch awaiting
    # its reply must be cancelled without losing the finished sibling.
    monkeypatch.setattr(strategy_transport, "request_completion", model)
    monkeypatch.setattr(survey_screening, "WINDOW_SECONDS", .25)
    result = await save(review)
    action = result["screening_progress"]["next_call"]
    assert action["tool"] == "save_literature_reading"
    assert result["model_review"]["errors"] == {"time_limit": 1}
    assert "本轮初筛时间已用完" in state.read_artifact(result["report"])["content"]
    assert result["screening_progress"]["unscreened"] == 1
    before = reading._manifest(state, idx)
    assert "next_call" not in before["screening_coverage"]
    final = await request.execute(action["tool"], state, action["args"])
    assert final["screening_progress"]["unscreened"] == 0
    assert Counter(sent) == Counter({"Braided channel": 1, "Shelf tide": 2})
    after = reading._manifest(state, idx)
    assert before["screening"][0] in after["screening"]
    assert "screening_failures" not in after


@pytest.mark.asyncio
async def test_unavailable_model_keeps_unchecked_candidates_and_reports_source_of_failure(review, monkeypatch):
    import httpx
    state, idx, _ = review
    page(state, "river", [f"Bridge pier {i}" for i in range(130)])
    attempts = []

    async def model(url, headers, body, diagnostics, **kwargs):
        attempts.append(url)
        httpx.Response(503, request=httpx.Request("POST", url), content=b"private upstream response").raise_for_status()

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    assert 1 <= len(attempts) <= 4
    assert result["model_review"]["errors"] == {"HTTP_503": len(attempts)}
    assert result["screening_progress"]["unscreened"] == 130
    assert reading._manifest(state, idx)["screening"] == []
    report = state.read_artifact(result["report"])["content"]
    assert "503" in report and "private upstream" not in report

    async def working(url, headers, body, diagnostics, **kwargs):
        papers = json.loads(body["messages"][1]["content"])["papers"]
        return reply([[r["id"], "direct", r["title"], "Pier velocity at " + r["title"]] for r in papers])

    monkeypatch.setattr(strategy_transport, "request_completion", working)
    finished = await save(review)
    assert finished["screening_progress"]["unscreened"] == 0
    assert "HTTP_503" not in state.read_artifact(finished["report"])["content"]


@pytest.mark.asyncio
async def test_next_search_reopens_only_the_paper_with_a_better_abstract(review, monkeypatch):
    state, idx, _ = review
    base = dict(title="Shelf exchange", doi="10.1234/shelf")
    short = "Water exchange under ice. " * 50
    long = short + "Return flow intensified in summer."
    other = dict(title="Freshwater lens", doi="10.1234/lens")
    academic_tool.first_page(state, "initial", [dict(base, abstract=short), other], {}, 1, topic="flow")
    submissions = []

    async def model(url, headers, body, diagnostics, **kwargs):
        batch = json.loads(body["messages"][1]["content"])["papers"]
        submissions.extend(p["abstract"] for p in batch)
        return reply([[p["id"], "adjacent", p["title"], "Quantifies flow in " + p["title"]] for p in batch])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    await save(review, screening_scope="all")
    assert submissions == [short, ""]
    richer = academic_tool.first_page(state, "later", [dict(base, abstract=long)], {}, 1, topic="flow")
    after = await save(review)
    assert submissions[2:] == [long]
    assert after["screening_progress"]["screened"] == 2
    row, = [r for r in reading._manifest(state, idx)["screening"] if r["candidate"] == base["title"]]
    assert row["search_id"] == richer["search_id"]
    academic_tool.first_page(state, "repeat", [base], {}, 1, topic="flow")
    await save(review)
    assert submissions[2:] == [long]


@pytest.mark.asyncio
async def test_updated_abstract_rechecked_even_when_title_and_conclusion_are_unchanged(review, monkeypatch):
    state, idx, _ = review
    first = page(state, "coast", ["Shelf tide"])
    prefix = "Seasonal measurements of tide and ice thickness. " * 30
    snapshot = academic_tool._load(state, first["search_id"])
    snapshot["papers"][0]["abstract"] = prefix + "No winter data."
    academic_tool._save(state, snapshot)
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        calls.append(json.loads(body["messages"][1]["content"])["papers"][0]["abstract"])
        return reply([[0, "direct", "Shelf tide", "Studies tides under sea ice."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    await save(review, screening_scope="all")
    before = reading._manifest(state, idx)["screening"][0]
    snapshot = academic_tool._load(state, first["search_id"])
    snapshot["papers"][0]["abstract"] = prefix + "We compare shelf tides under ice in summer and winter."
    academic_tool._save(state, snapshot)
    result = await save(review)
    assert result["screening_progress"]["screened"] == 1
    assert len(calls) == 2 and calls[0] != calls[1]
    assert before["batch_id"] != reading._manifest(state, idx)["screening"][0]["batch_id"]


@pytest.mark.asyncio
async def test_changed_source_record_at_old_position_needs_fresh_screening(review, monkeypatch):
    state, idx, _ = review
    first = page(state, "river", ["Flood impact"])

    async def model(*args, **kwargs):
        return reply([[0, "direct", "Flood impact", "Measures flood effects in ice."]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    assert (await save(review, screening_scope="all"))["screening_progress"]["screened"] == 1
    snapshot = academic_tool._load(state, first["search_id"])
    snapshot["papers"][0] = {"title": "Air temperature", "doi": "10.1234/air-temperature"}
    academic_tool._save(state, snapshot)
    after = await save(review, screening_scope="selected")
    assert after["screening_progress"]["unscreened"] == 1
    report = state.read_artifact(after["report"])["content"]
    assert "Measures flood effects" not in report


@pytest.mark.asyncio
async def test_clearly_exhausted_review_cannot_silently_restart_on_synthesis_only(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", ["Flood impact"])
    page(state, "coast", ["Waves"])
    calls = []

    async def model(url, headers, body, diagnostics, **kwargs):
        title = json.loads(body["messages"][1]["content"])["papers"][0]["title"]
        calls.append(title)
        return reply([[0, "direct", title, "Models " + title]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    await save(review, screening_stop="budget_exhausted")
    result = await save(review, synthesis="Coverage is incomplete.")
    assert result["screening_progress"]["unscreened"] == 2 and not calls
    continued = await save(review, screening_stop="in_progress")
    assert continued["screening_progress"]["screened"] == 2


@pytest.mark.asyncio
async def test_writing_roles_supplement_screening_without_changing_relevance(review, monkeypatch):
    state, idx, _ = review
    page(state, "river", ["Flood depth", "Flow equations", "Sensor calibration", "Coastal analogy",
                          "Unrelated geology", "Uncertain link", "Legacy paper", "Invalid role"])

    async def model(*args, **kwargs):
        return reply([[0, "inspect", "Flood depth", "Tests flood depth directly.", "core"],
                      [1, "adjacent", "Flow equations", "Explains the underlying flow model.", "background"],
                      [2, "adjacent", "Sensor calibration", "Describes calibration for shallow water.", "method"],
                      [3, "adjacent", "Coastal analogy", "Compares coastal flooding outside rivers.", "related"],
                      [4, "exclude", "Unrelated geology", "Studies fault structure.", "background"],
                      [5, "adjacent", "Uncertain link", "Only mentions river banks.", "core"],
                      [6, "direct", "Legacy paper", "Measures river discharge."],
                      [7, "adjacent", "Invalid role", "Discusses flood damage.", "invented"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    saved = await save(review, screening_scope="all")
    assert saved["screening_progress"]["screened"] == 8
    records = json.loads(state.read_artifact(idx)["content"])["screening"]
    assert [r.get("writing_role") for r in records] == [
        "core", "background", "method", "related", None, None, None, None]
    assert [r["relevance"] for r in records[:6]] == [
        "direct", "adjacent", "adjacent", "adjacent", "outside", "adjacent"]
    assert saved["model_review"]["inspect"][0]["title"] == "Flood depth"


@pytest.mark.asyncio
async def test_large_review_keeps_writing_leads_beyond_the_first_adjacent_example(review, monkeypatch):
    state, idx, _ = review
    studies = {
        "Meniscus overshoot": ("inspect", "core", "Compares height curves."),
        "Inertial capillarity": ("adjacent", "background", "Explains the inertial term."),
        "Optical height tracking": ("adjacent", "method", "Describes how to measure the interface."),
        "Oscillations in U tubes": ("adjacent", "related", "Uses a different tube geometry."),
    }
    page(state, "rise", [*studies, *(f"Coastal survey {i}" for i in range(50))])

    async def model(url, headers, body, diagnostics, **kwargs):
        batch = json.loads(body["messages"][1]["content"])["papers"]
        rows = []
        for p in batch:
            title = p["title"]
            decision, role, reason = studies.get(title, ("exclude", None, "Maps a beach in " + title))
            rows.append([p["id"], decision, title, reason, role])
        return reply(rows)

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    data = json.loads(state.read_artifact(idx)["content"])
    assert len(data["screening"]) == 54 and data["papers"] == []
    report = state.read_artifact(result["report"])["content"]
    assert "各专题取舍" in report
    guide = report.split("## 写作参考", 1)[1]
    for title, (_, role, reason) in studies.items():
        entry, = data["writing_guide"][role]
        row = data["screening"][entry["screening_index"]]
        assert row["candidate"] == title and row["reason"] == reason
        assert title in guide and reason in guide
    assert "10.2345/optical-height-tracking" in guide and "Coastal survey" not in guide
    assert "先核对原文" in guide and "引言" in guide and "讨论" in guide
    assert (await save(review))["screening_progress"]["screened"] == 54
    assert state.read_artifact(result["report"])["content"] == report


@pytest.mark.asyncio
async def test_writing_guide_links_only_the_matching_original_and_drops_overruled_leads(review, tmp_path, monkeypatch):
    import fitz
    from nodes.literature.tools import scihub_fetcher
    from nodes.literature.tools.archive_papers import _article_dir_name

    state, idx, _ = review
    monkeypatch.setattr(scihub_fetcher, "paper_cache_dir", lambda: str(tmp_path))
    title = "Measuring water height"
    first = dict(title=title, doi="10.1234/first")
    second = dict(title=title, doi="10.1234/second", abstract="Optical tracking of waves.")
    result = academic_tool.first_page(state, "waves", [first, second], {}, 2, topic="water")
    path = tmp_path / _article_dir_name(second) / "paper" / "paper.pdf"
    path.parent.mkdir(parents=True)
    quote = "We used optical tracking to measure the position."
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), quote)
        pdf.save(path)
    archived = dict(second, pdf_path=str(path), fulltext_status="downloaded")
    state.save_artifact(artifact_type="literature_index", name="survey",
                        content=json.dumps({"papers": [archived]}))

    async def model(*args, **kwargs):
        return reply([[0, "adjacent", title, "Title mentions measuring water.", "method"],
                      [1, "adjacent", "Optical tracking", "Uses optical wave tracking.", "method"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    _, _, request = review
    args = dict(index_id=idx, name="survey", screening_scope="all",
                checks=[dict(paper_index=0, question="Which method?", page=1, scope="passage",
                             location="Methods", quote=quote)])
    receipt = await request.execute("save_literature_reading", state, args)
    data = json.loads(state.read_artifact(idx)["content"])
    leads = {lead["doi"]: lead for lead in data["writing_guide"]["method"]}
    assert "paper_index" not in leads[first["doi"]]
    assert leads[second["doi"]]["paper_index"] == 0
    guide = state.read_artifact(receipt["report"])["content"].split("## 写作参考")[1]
    assert "仅题名" in guide and "第 1 页" in guide
    changed = await save(review, screening=[dict(topic="water", search_id=result["search_id"],
                         candidate_index=1, decision="exclude", reason="Different wave regime.")])
    guide = state.read_artifact(changed["report"])["content"].split("## 写作参考")[1]
    assert first["doi"] in guide and second["doi"] not in guide and "第 1 页" not in guide


@pytest.mark.asyncio
async def test_writing_guide_updates_one_publication_across_topics_and_new_abstracts(review, monkeypatch):
    state, idx, _ = review
    paper = dict(title="Sediment profiles", doi="10.1234/profile")
    for topic in ("tides", "waves"):
        academic_tool.first_page(state, topic, [paper], {}, 1, topic=topic)

    async def model(url, headers, body, diagnostics, **kwargs):
        data = json.loads(body["messages"][1]["content"])
        if data["papers"][0]["abstract"]:
            return reply([[0, "adjacent", "Acoustic sampling", "Describes the acoustic method.", "method"]])
        return reply([[0, "adjacent", paper["title"], "Explains transport for " + data["topic"], "background"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    before = await save(review)
    assert before["screening_progress"]["screened"] == 1
    assert len(json.loads(state.read_artifact(idx)["content"])["writing_guide"]["background"]) == 1
    academic_tool.first_page(state, "wave probes", [dict(paper, abstract="Acoustic sampling.")], {}, 1, topic="waves")
    await save(review)
    data = json.loads(state.read_artifact(idx)["content"])
    assert set(data["writing_guide"]) == {"background", "method"}
    assert len(data["screening"]) == 2
    assert data["screening"][data["writing_guide"]["method"][0]["screening_index"]]["topic"] == "waves"


@pytest.mark.asyncio
@pytest.mark.parametrize("accepts_options", [True, False])
async def test_deepseek_alias_returns_screening_rows_even_on_a_strict_gateway(review, monkeypatch, accepts_options):
    import httpx

    state, idx, _ = review
    request = ToolRequest(binding=ModelRequestBinding("reasoning", "", "compatible", "deepseek",
                                                      "https://model.example", 32000, ""))
    page(state, "rise", ["Wetting benchmark"])
    attempts = []

    async def model(url, headers, body, diagnostics, **kwargs):
        assert body["model"] == "deepseek"
        short = body.get("thinking") == {"type": "disabled"} and body.get("reasoning_effort") == "none"
        attempts.append(short)
        if not accepts_options and short:
            httpx.Response(400, request=httpx.Request("POST", url),
                           text="unsupported parameter: thinking").raise_for_status()
        if accepts_options and not short:
            return {"choices": [{"finish_reason": "length", "message": {"content": ""}}],
                    "usage": {"completion_tokens": 3072}}
        return reply([[0, "adjacent", "Wetting benchmark", "Compares simulation methods.", "method"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    out = await save((state, idx, request), screening_scope="all")
    assert out["screening_progress"]["screened"] == 1
    assert attempts == ([True] if accepts_options else [True, False])


@pytest.mark.asyncio
async def test_writing_guide_retains_all_leads_and_prefers_records_with_abstracts(review, monkeypatch):
    state, idx, _ = review
    records = [dict(title=f"Water level station {i}", year=2025, doi=f"10.1234/station{i}") for i in range(55)]
    records[-1]["abstract"] = "Optical tracking of surface elevation."
    academic_tool.first_page(state, "river", records, {}, 1, topic="rivers")

    async def model(url, headers, body, diagnostics, **kwargs):
        batch = json.loads(body["messages"][1]["content"])["papers"]
        return reply([[p["id"], "adjacent", p["title"], "Calibration at " + p["title"], "method"]
                      for p in batch])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    entries = json.loads(state.read_artifact(idx)["content"])["writing_guide"]["method"]
    assert len(entries) == 55
    guide = state.read_artifact(result["report"])["content"].split("## 写作参考")[1]
    assert "10.1234/station54" in guide
    assert len(guide) < 2500


@pytest.mark.asyncio
async def test_writing_guide_preserves_a_preprint_version_without_assuming_full_text(review, monkeypatch):
    state, idx, _ = review
    paper = dict(title="Capillary rise benchmark", arxiv_id="1907.05054v1")
    academic_tool.first_page(state, "capillary rise", [paper], {}, 1, topic="rise")

    async def model(*args, **kwargs):
        return reply([[0, "adjacent", paper["title"], "Benchmark for wetting models.", "method"]])

    monkeypatch.setattr(strategy_transport, "request_completion", model)
    result = await save(review, screening_scope="all")
    entry, = json.loads(state.read_artifact(idx)["content"])["writing_guide"]["method"]
    assert entry["arxiv_id"] == paper["arxiv_id"] and "paper_index" not in entry
    guide = state.read_artifact(result["report"])["content"].split("## 写作参考")[1]
    assert "arXiv:1907.05054v1" in guide and "仅题名" in guide
