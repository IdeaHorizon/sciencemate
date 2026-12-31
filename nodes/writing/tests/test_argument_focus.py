"""Writing selects an argument from existing results without replanning research."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from core.state import State
from nodes.writing.tools import w_brief, w_dossier, w_figures

RESULTS = {
    "Q1": "共用图库与枚举方法已经建立。",
    "Q2": "谱与度平方和确定独立三元组数量。",
    "Q3": "另一命题的分类检验完成，独立结论另行报告。",
    "Q4": "补充命题得到边界条件，尚不属于本文论证。",
    "Q5": "两个规模的随机图测量完成，属于项目总体成果。",
    "Q6": "两张六顶点图谱与度平方和相同，三元组均为7，四元组分别为2和1。",
}


@pytest.fixture
def writing(tmp_path, monkeypatch):
    ws = tmp_path / "project"
    (ws / "sources").mkdir(parents=True)
    source = ws / "sources" / "completed-results.md"
    source.write_text(
        "# 已有项目成果\n\n" + "\n\n".join(f"## {key}\n{text}" for key, text in RESULTS.items()),
        encoding="utf-8",
    )
    state = State(
        run_id="argument-focus",
        node_type="writing",
        root=tmp_path / "run",
        project_worktree=ws,
        workspace_root=ws / "paper",
    )
    state.hook_state["node_inputs"] = {
        "research_question": "请用已有成果写研究论文，不重新开展研究。"
    }

    async def measured(_state):
        return {"works": True}

    monkeypatch.setattr("shared.lib.pdf_toolchain.ensure_measured", measured)
    dossier = w_dossier.build_dossier(state)
    ids = {
        entry["heading"]: key
        for key, entry in dossier["entries"].items()
        if entry.get("heading") in RESULTS
    }
    assert set(ids) == set(RESULTS)
    return state, ids, source


def outline(ids, *, summary=False):
    selected = list(RESULTS) if summary else ["Q2", "Q6"]
    included = set(RESULTS) if summary else {"Q1", "Q2", "Q6"}
    parts = (
        ["introduction", "results", "conclusion"]
        if summary
        else ["abstract", "introduction", "methods", "results", "discussion", "conclusion"]
    )
    return {
        "parts": [
            {
                "id": part,
                "claims": (
                    [{"text": RESULTS[q], "evidence": [ids[q]]} for q in selected]
                    if part == "results"
                    else (
                        [{"text": RESULTS["Q1"], "evidence": [ids["Q1"]]}]
                        if part == "methods"
                        else []
                    )
                ),
            }
            for part in parts
        ],
        "editorial_focus": {
            "main_question": "项目各项工作取得了什么？"
            if summary
            else "谱信息能确定到哪一阶独立集计数？",
            "main_finding": "逐项回顾六项已有成果。" if summary else RESULTS["Q6"],
            "dependent_questions": ["Q2", "Q6"] if not summary else list(RESULTS),
            "evidence_selection": [
                {
                    "evidence": [ids[q]],
                    "placement": "body" if q in included else "project_only",
                    "reason": "支撑本文主张或必要方法"
                    if q in included
                    else "独立成果保留在项目，不并入本文正文",
                }
                for q in RESULTS
            ],
        },
        "figures": [],
        "tables": [],
    }


def test_brief_retains_original_request_and_explicit_questions(writing):
    state, _ids, _source = writing
    request = "用户明确要求同时回答Q1、Q2、Q3，允许相依子问，不授权删去任何一问。"
    state.hook_state["node_inputs"]["research_question"] = request
    questions = [{"id": q, "text": f"必须回答{q}原问题"} for q in ["Q1", "Q2", "Q3"]]
    result = asyncio.run(
        w_brief._write_brief(
            state, genre="sci_article_zh", title="工作标题", required_questions=questions
        )
    )
    assert result["status"] == "success"
    assert w_brief.load_brief(state)["source_request"] == request
    assert w_brief.load_brief(state)["required_questions"] == questions


def test_same_materials_are_selected_differently_for_article_and_project_summary(writing):
    state, ids, source = writing
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    for genre, summary in [("sci_article_zh", False), ("project_summary", True)]:
        state.hook_state["node_inputs"]["research_question"] = (
            "请逐项总结项目的六项已有成果。"
            if summary
            else "请用已有成果写研究论文，不重新开展研究。"
        )
        result = asyncio.run(w_brief._write_brief(state, genre=genre, title="已有成果成稿"))
        assert result["status"] == "success", result
        written = asyncio.run(w_brief._write_outline(state, outline(ids, summary=summary)))
        assert written["status"] == "success", written
        saved = w_brief.load_outline(state)
        results = next(part for part in saved["parts"] if part["id"] == "results")
        expected = list(RESULTS) if summary else ["Q2", "Q6"]
        assert [claim["text"] for claim in results["claims"]] == [RESULTS[q] for q in expected]
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    stored = w_dossier.build_dossier(state)
    assert all(
        text in {entry.get("text") for entry in stored["entries"].values()}
        for text in RESULTS.values()
    )


def test_required_questions_cannot_be_silently_deferred_by_editorial_focus(writing):
    state, ids, _source = writing
    questions = [{"id": q, "text": f"请回答{q}"} for q in ["Q2", "Q3", "Q6"]]
    asyncio.run(
        w_brief._write_brief(
            state, genre="sci_article_zh", title="多问论文", required_questions=questions
        )
    )
    plan = outline(ids)
    plan["question_coverage"] = {
        "Q2": {"placement": "body", "part": "results"},
        "Q6": {"placement": "body", "part": "results"},
        "Q3": {"placement": "project_only"},
    }
    result = asyncio.run(w_brief._write_outline(state, plan))
    assert any("Q3" in issue and "用户" in issue for issue in result["issues"])
    plan["question_coverage"]["Q3"] = {
        "placement": "appendix",
        "part": "appendix",
        "reason": "用户允许附录回答",
    }
    assert any(
        "Q3" in issue for issue in asyncio.run(w_brief._write_outline(state, plan))["issues"]
    )
    plan["parts"].append(
        {"id": "appendix", "claims": [{"text": RESULTS["Q3"], "evidence": [ids["Q3"]]}]}
    )
    next(
        selection
        for selection in plan["editorial_focus"]["evidence_selection"]
        if selection["evidence"] == [ids["Q3"]]
    )["placement"] = "appendix"
    assert asyncio.run(w_brief._write_outline(state, plan))["status"] == "success"


def test_declared_material_disposition_matches_actual_claim_placement(writing):
    state, ids, _source = writing
    asyncio.run(w_brief._write_brief(state, genre="sci_article_zh", title="材料取舍"))
    plan = outline(ids)
    next(
        selection
        for selection in plan["editorial_focus"]["evidence_selection"]
        if selection["evidence"] == [ids["Q2"]]
    )["placement"] = "project_only"
    result = asyncio.run(w_brief._write_outline(state, plan))
    assert any(ids["Q2"] in issue and "冲突" in issue for issue in result["issues"])


def test_figure_dispatch_consumes_persisted_claim_and_comparison(writing, monkeypatch):
    state, ids, _source = writing
    asyncio.run(w_brief._write_brief(state, genre="sci_article_zh", title="反例比较"))
    from shared.tools.library.artifact_intake import _import_artifact
    from shared.tools.run_node import _resolve_forward_artifacts

    imported = asyncio.run(
        _import_artifact(
            state,
            artifact_type="source_material",
            name="completed_results",
            source_path="sources/completed-results.md",
        )
    )
    assert imported["status"] == "success", imported
    plan = outline(ids)
    plan["figures"] = [
        {
            "key": "fig:counterexample",
            "source": "planned",
            "message": "看出相同信息下的差别",
            "claim": RESULTS["Q6"],
            "comparison": "并排比较两张六顶点图与独立四元组计数",
            "reader_takeaway": "相同谱和度平方和不能确定独立四元组数量",
            "evidence": [ids["Q6"]],
        }
    ]
    assert asyncio.run(w_brief._write_outline(state, plan))["status"] == "success"
    dispatched = []

    async def postprocess(_state, **kwargs):
        dispatched.append(kwargs)
        # Exercise the existing forwarding boundary, not only the input keys.
        available, missing = _resolve_forward_artifacts(_state, kwargs["forward_artifact_ids"])
        assert not missing
        assert len(available) == 1 and available[0]["provenance"]["kind"] == "imported"
        assert RESULTS["Q6"] in available[0]["content"]
        return {"status": "success"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", postprocess)
    result = asyncio.run(
        w_figures._request_figures(
            state,
            [
                {
                    "figure_key": "fig:counterexample",
                    "intent": "请表达已选定的比较",
                    "asset_kind": "schematic",
                    "spec": {"nodes": [{"id": "left"}, {"id": "right"}], "edges": []},
                }
            ],
        )
    )
    assert result["status"] == "success", result
    payload = json.dumps(dispatched[0]["node_inputs"], ensure_ascii=False)
    for field in ["claim", "comparison", "reader_takeaway"]:
        assert plan["figures"][0][field] in payload
    assert ids["Q6"] in payload
    assert RESULTS["Q6"] in payload
    assert "sources/completed-results.md" in payload
    request = dispatched[0]["node_inputs"]["visual_requests"][0]
    assert request["source_artifact_ids"] == [imported["artifact_id"]]
    assert dispatched[0]["forward_artifact_ids"] == [imported["artifact_id"]]


def test_unregistered_dossier_source_reaches_child_as_readable_material(writing, monkeypatch):
    state, ids, source = writing
    asyncio.run(w_brief._write_brief(state, genre="sci_article_zh", title="已有材料比较"))
    asyncio.run(w_brief._write_outline(state, outline(ids)))
    dispatched = []

    async def postprocess(_state, **kwargs):
        dispatched.append(kwargs)
        return {"status": "success"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", postprocess)
    asyncio.run(
        w_figures._request_figures(
            state,
            [
                {
                    "intent": "比较已有反例",
                    "asset_kind": "quantitative",
                    "source_artifact_ids": [ids["Q6"]],
                }
            ],
        )
    )
    request = dispatched[0]["node_inputs"]["visual_requests"][0]
    item, = request["constraints"]["source_material"]
    assert item["source_path"] == str(source) and RESULTS["Q6"] in item["text"]
    assert RESULTS["Q6"] not in request["intent"]
    assert not request.get("source_artifact_ids") and not dispatched[0]["forward_artifact_ids"]
    assert not state.list_artifacts()  # No fabricated writing-owned evidence.


@pytest.mark.parametrize("field", ["source_paths", "source_artifact_ids"])
def test_gui_csv_goes_to_figure_node_as_a_file_without_brief(writing, monkeypatch, field):
    state, _, _ = writing
    source = state.project_worktree / "sources" / "measurements.csv"
    source.write_bytes(b"group,value\nA,42\nB,18\n")
    calls = []

    async def dispatch(_state, **kwargs):
        calls.append(kwargs)
        return {"status": "success"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", dispatch)
    request = {"asset_kind": "quantitative", "intent": "Show that B exceeds A",
               "constraints": {"text_language": "zh", "width": "single_column", "min_font_pt": 7.5,
                               "source_material": [{"value": "invented"}]},
               field: [str(source) if field.endswith("_ids") else "sources/measurements.csv"]}
    assert not w_brief.load_brief(state)
    result = asyncio.run(w_figures._request_figures(state, [request]))
    assert result["status"] == "success" and result["policy_applied"]["text_language"] == "zh"
    child, = calls
    assert child["node_type"] == "postprocess" and child["forward_artifact_ids"] == []
    sent, = child["node_inputs"]["visual_requests"]
    from nodes.postprocess.contracts import caller_policy, normalize_request

    child_request = normalize_request(sent)
    policy = caller_policy(child_request)
    assert (policy["medium"], policy["min_font_pt"]) == ("single_column", 7.5)
    assert child_request["request_id"] == sent["request_id"]
    assert "not an expected result" in child_request["normalized_intent"]
    assert "source_artifact_ids" not in sent and "source_paths" not in sent
    assert child_request["constraints"]["source_material"] == [{
        "source_path": "sources/measurements.csv",
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }]
    assert not state.list_artifacts()
    rejected = asyncio.run(w_figures._request_figures(state, [{**request, field: [
        str(state.project_worktree / "sources" / ".." / "paper" / "dossier.json")
    ]}]))
    assert rejected["status"] == "error" and len(calls) == 1


def test_selected_figures_do_not_expand_to_all_project_figures(writing):
    state, ids, _source = writing
    figures = Path(state.project_worktree) / "figures"
    figures.mkdir()
    original = Path(__file__).parent / "fixtures/rebuild/figures/fig1_wall_time.pdf"
    (figures / "independent_project_result.pdf").write_bytes(original.read_bytes())
    w_dossier.build_dossier(state, force=True)
    asyncio.run(w_brief._write_brief(state, genre="sci_article_zh", title="有取舍的图"))
    asyncio.run(w_brief._write_outline(state, outline(ids)))
    from nodes.writing.tools.w_render import _stage_figures
    result = asyncio.run(_stage_figures(state, w_brief.load_outline(state)))
    assert not result["staged"]
    assert (figures / "independent_project_result.pdf").read_bytes() == original.read_bytes()


def test_project_summary_uses_existing_renderer_and_validation(writing):
    from nodes.writing.tools.w_common import load_genre
    from nodes.writing.tools.w_render import _assemble, hard_lines

    state, ids, _source = writing
    asyncio.run(w_brief._write_brief(state, genre="project_summary", title="项目总结"))
    asyncio.run(w_brief._write_outline(state, outline(ids, summary=True)))
    from nodes.writing.tools.w_common import manuscript_dir, write_text
    for part in ("introduction", "results", "conclusion"):
        write_text(state, manuscript_dir(state) / "sections" / f"{part}.tex", f"Section: {part}.")
    brief = w_brief.load_brief(state)
    main = _assemble(state, brief, load_genre(brief["genre"]))
    text = main.read_text()
    assert all(
        rf"\input{{sections/{part}}}" in text for part in ["introduction", "results", "conclusion"]
    )
    assert r"\documentclass[scheme=chinese,12pt,a4paper]{ctexart}" in text
    checks = hard_lines(state, ["项目总结\n项目目标与范围\n工作与成果回顾\n总结与后续"], "")
    assert checks["H1_title_block"]["passed"]


def test_existing_brief_and_outline_remain_usable_without_new_fields(writing):
    state, ids, _source = writing
    asyncio.run(w_brief._write_brief(state, genre="sci_article_zh", title="旧稿续写"))
    old = outline(ids)
    old.pop("editorial_focus")
    assert asyncio.run(w_brief._write_outline(state, old))["status"] == "success"
    assert w_brief.load_outline(state)["parts"] == old["parts"]


def test_title_block_identifies_sample_authors_on_the_rendered_byline(writing):
    from nodes.writing.tools.w_render import hard_lines
    state = writing[0]
    for byline, expected in [("Author One and Author Two", True), ("Anonymous Authors", False),
                             ("Ada Lovelace", False)]:
        observed = hard_lines(state, [f"Test title\n{byline}\nAbstract\nPeer-review draft."], "")["H1_title_block"]
        assert bool(observed.get("sample_byline")) == expected


def test_reformat_same_assignment_keeps_explicit_questions_and_requirements(writing):
    state, _, _ = writing
    original = asyncio.run(w_brief._write_brief(
        state, "Scheduling", genre="project_summary", language_body="en",
        required_questions=["Latency?", "Peak memory?"], must_haves=["Report batch size."]))
    revised = asyncio.run(w_brief._write_brief(state, "Scheduling", venue="Preprint"))
    for key in ("required_questions", "must_haves", "genre", "language"):
        assert revised["brief"][key] == original["brief"][key]
    adjusted = asyncio.run(w_brief._write_brief(state, "Scheduling", required_questions=[]))
    assert adjusted["brief"]["required_questions"] == []
    state.hook_state["node_inputs"]["research_question"] = "Write a separate manuscript."
    fresh = asyncio.run(w_brief._write_brief(state, "New project"))
    assert not fresh["brief"]["must_haves"] and not fresh["brief"]["venue"]
