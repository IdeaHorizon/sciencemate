"""read_artifact 的输出必须有界 —— 与 KB 读取、read_file 同一条不变量。

E2E v20 实测：一个 1.8 MB 的 V-T 平表 artifact 让 postprocess 的**第一次** LLM
调用直接 HTTP 400（253953 input tokens / 262144 上限），整个 run 当场 error。
报错说的是"上下文超了"，完全看不出是哪个工具把它撑爆的。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute
from shared.tools.builtin import _MAX_ARTIFACT_CHARS


def _state(tmp_path: Path) -> State:
    bootstrap(force=True)
    return State.new(node_type="postprocess", base_dir=tmp_path / "runs")


def test_small_artifact_is_returned_whole(tmp_path: Path) -> None:
    state = _state(tmp_path)
    saved = state.save_artifact("clean_results", "small", json.dumps({"a": 1}))
    result = asyncio.run(execute("read_artifact", state, artifact_id=saved["id"]))
    assert result["status"] == "success"
    assert result["truncated"] is False
    assert json.loads(result["artifact"]["content"]) == {"a": 1}


def test_large_metadata_is_addressable_at_its_original_version(tmp_path):
    state = _state(tmp_path)
    metadata = {"diagnostics": "中文" * 70000, "finding": "Correct the unit in Table 4."}
    record = state.save_artifact("clean_results", "bounded", "short", metadata=metadata)
    arguments = {"artifact_id": record["id"], "version": record["version"]}
    first = asyncio.run(execute("read_artifact", state, **arguments))
    assert first["artifact"]["content"] == "short"
    assert len(json.dumps(first, ensure_ascii=False)) < 15000
    assert first["metadata_locator"]["version"] == record["version"]
    page = asyncio.run(execute("read_artifact", state, **arguments, field="metadata",
                               metadata_key="diagnostics", offset=20100))
    assert page["content"] == json.dumps(metadata["diagnostics"], ensure_ascii=False)[20100:20100+_MAX_ARTIFACT_CHARS]
    direct = asyncio.run(execute("read_artifact", state, **arguments, field="metadata", metadata_key="finding"))
    assert json.loads(direct["content"]) == metadata["finding"]


def test_subject_metadata_selector_follows_the_frozen_artifact_across_compaction(tmp_path):
    from shared.tools.builtin import _compact_artifact_read

    state = _state(tmp_path)
    context = {"prior_concerns": ["earlier source result"] * 1400}
    saved = state.save_artifact("clean_results", "snapshot", "first paper", metadata={"revision_context": context})
    later = state.save_artifact("clean_results", "snapshot", "second paper", metadata={"revision_context": {}})
    assert later["version"] > saved["version"]
    address = {"artifact_id": saved["id"], "version": saved["version"]}

    def read(**kwargs):
        return asyncio.run(execute("read_artifact", state, **address, **kwargs))

    selected = read(metadata_key="revision_context")
    assert selected == read(field="metadata", metadata_key="revision_context")
    compact = json.loads(_compact_artifact_read(json.dumps(selected)))
    cursor = compact["next_offset"]
    assert compact["field"] == "metadata" and compact["metadata_key"] == "revision_context"
    assert compact["version"] == saved["version"] and compact["content_excerpt"] == selected["content"][:cursor]
    tail = read(metadata_key="revision_context", offset=cursor)
    assert (compact["content_excerpt"] + tail["content"]).startswith(selected["content"])
    assert read()["artifact"]["content"] == "first paper"
    absent = read(metadata_key="absent")
    assert absent["metadata_locator"] == {**address, "field": "metadata"}
    listing = asyncio.run(execute("read_artifact", state, **absent["metadata_locator"]))
    assert "revision_context" in listing["metadata_keys"]
    assert read(field="content", metadata_key="revision_context")["status"] == "error"
    assert read(metadata_key="revision_context", finding_index=0)["status"] == "error"


def test_huge_artifact_is_capped_and_says_so(tmp_path: Path) -> None:
    state = _state(tmp_path)
    payload = "x" * (_MAX_ARTIFACT_CHARS * 3)
    saved = state.save_artifact("clean_results", "huge", payload)

    result = asyncio.run(execute("read_artifact", state, artifact_id=saved["id"]))

    assert result["status"] == "success"
    assert result["truncated"] is True, "超限必须明说，不能静默截断"
    assert len(result["artifact"]["content"]) == _MAX_ARTIFACT_CHARS
    assert result["total_chars"] == len(payload)
    assert result["next_offset"] == _MAX_ARTIFACT_CHARS
    # 截断了就必须**指名**正确做法，否则模型只会反复 offset 把上下文读爆。
    assert "execute_python" in result["instruction"]
    assert Path(result["file_path"]).is_file()


def test_offset_reads_a_later_window(tmp_path: Path) -> None:
    state = _state(tmp_path)
    payload = "a" * _MAX_ARTIFACT_CHARS + "b" * 100
    saved = state.save_artifact("clean_results", "offsetable", payload)

    tail = asyncio.run(
        execute("read_artifact", state, artifact_id=saved["id"], offset=_MAX_ARTIFACT_CHARS)
    )

    assert tail["artifact"]["content"] == "b" * 100
    assert tail["next_offset"] is None, "读到结尾就不该再给下一段"


def test_output_size_is_independent_of_artifact_size(tmp_path: Path) -> None:
    """同一条第一性原理：工具输出不随被读对象的大小增长。"""
    state = _state(tmp_path)
    sizes = []
    for factor in (2, 8):
        saved = state.save_artifact(
            "clean_results", f"grow{factor}", "y" * (_MAX_ARTIFACT_CHARS * factor)
        )
        out = asyncio.run(execute("read_artifact", state, artifact_id=saved["id"]))
        sizes.append(len(json.dumps(out, ensure_ascii=False)))
    assert abs(sizes[0] - sizes[1]) < 2000, f"输出随产物变大了: {sizes}"


def test_file_path_points_at_the_same_record_that_was_read(tmp_path: Path) -> None:
    """路径和内容必须来自同一份文件，否则 execute_python 会去算另一个东西。"""
    state = _state(tmp_path)
    saved = state.save_artifact("clean_results", "pathcheck", "z" * (_MAX_ARTIFACT_CHARS + 5))
    result = asyncio.run(execute("read_artifact", state, artifact_id=saved["id"]))
    # 正文就是文件：file_path 指向原生文件，读出来就是 content 本身
    on_disk = Path(result["file_path"]).read_text(encoding="utf-8")
    assert on_disk.startswith(result["artifact"]["content"][:1000])


def test_current_review_index_and_targeted_historical_read_survive_compaction(tmp_path):
    from core.artifact_capabilities import save_typed_artifact
    from core.ledger import sha256_text
    from shared.tools.builtin import _compact_artifact_read

    bootstrap(force=True)
    state = State.new(node_type="_reviewer", base_dir=tmp_path / "runs")
    concerns = [{"title": f"Finding {i}", "evidence": "measured " * 450} for i in range(35)]
    report = {"revision_review": {"assessments": [{"status": "resolved"}] * 90},
              "final_claim_checks": [{"status": "contradicted"}] * 12, "concerns": concerns}
    args = dict(artifact_type="review_critique", name="independent")
    original = save_typed_artifact(state, **args, content=json.dumps(report))
    later = save_typed_artifact(state, **args, content=json.dumps({"concerns": [{"title": "Later opinion"}]}))
    assert original["id"] == later["id"] and original["version"] < later["version"]
    address = {"artifact_id": original["id"], "version": original["version"]}

    def read(**kwargs):
        return asyncio.run(execute("read_artifact", state, **address, **kwargs))

    first = read()
    compact = json.loads(_compact_artifact_read(json.dumps(first)))
    assert {k: compact[k] for k in address} == address
    index = compact["opinion_excerpt"]["concern_index"]
    assert index["row_count"] == len(concerns)
    assert [row["title"] for row in index["entries"]] == [row["title"] for row in concerns[:24]]
    assert compact["opinion_excerpt"]["findings"][0]["status"] == "contradicted"
    one = read(field="finding", finding_group=index["finding_group"], finding_index=33)
    assert read(finding_group="concerns", finding_index=33) == one
    assert json.loads(one["content"]) == concerns[33]
    focused = json.loads(_compact_artifact_read(json.dumps(one)))
    assert focused["finding_index"] == 33 and focused["content_hash"] == sha256_text(json.dumps(report))
    assert "Finding 33" in focused["content_excerpt"]
    more = read(field="finding", finding_group="concerns", finding_index=33, offset=focused["next_offset"])
    assert focused["content_excerpt"] + more["content"] == one["content"]
    assert read(field="finding", finding_group="revision_review.assessments", finding_index=89)["status"] == "success"
    assert read(field="finding", finding_group="concerns", finding_index=-1)["status"] == "error"
    assert read(field="finding", finding_group="x", finding_index=0)["status"] == "error"
    assert read(field="metadata", finding_group="concerns", finding_index=0)["status"] == "error"


def test_old_cut_window_recovers_only_observed_strings_and_marks_partial():
    from shared.tools.builtin import _compact_artifact_read

    rows = [{"title": 'complete quote "and brace }"', "evidence": "old"},
            {"title": "second title", "description": "a cut description"}]
    body = json.dumps({"concerns": rows})
    def compact(prefix, offset=0):
        old = {"artifact": {"type": "review_critique", "version": 4, "content": prefix,
                            "metadata": {"revision_review": {"assessments": [{"status": "resolved"}] * 30}}},
               "truncated": True, "offset": offset, "file_path": "/never/read/from/compactor"}
        return json.loads(_compact_artifact_read(json.dumps(old)))

    view = compact(body[:body.index("a cut") + 2])["opinion_excerpt"]
    assert view["partial_window"]
    assert view["concern_index"]["observed_rows"] == 2
    assert [r["title"] for r in view["concern_index"]["entries"]] == [r["title"] for r in rows]
    assert all("description" not in r for r in view["findings"])
    cut_quote = compact(body[:body.index("second title") + 3])["opinion_excerpt"]
    assert [v["title"] for v in cut_quote["concern_index"]["entries"]] == [rows[0]["title"]]
    middle = compact(body, offset=400)
    assert not middle["opinion_excerpt"]["concern_index"]["entries"]
    assert middle["content_excerpt"] == body


def test_report_window_boundaries_preserve_character_offsets():
    from types import SimpleNamespace

    from shared.tools.builtin import _read_artifact_window

    state = SimpleNamespace(find_artifact_path=lambda _: None)
    for n in (19_999, 20_000, 20_001, 39_000):
        text = "文" * (n - 8) + " NOT_RUN"
        rec = dict(id="demo", version=1, type="experiment_log", content=text, metadata={})

        def read(offset):
            return _read_artifact_window(state, rec, "demo", offset)

        first = read(0)
        assert first["truncated"] is (n > 20_000)
        if n <= 20_000:
            assert "report_index" not in first and first["artifact"]["content"] == text
            continue
        assert first["next_offset"] == 20_000
        tail = read(first["next_offset"])
        assert "report_index" not in tail
        assert first["artifact"]["content"] + tail["artifact"]["content"] == text
        index = first["report_index"]
        assert index["outside_window"] == [20_000, n]
        assert "NOT_RUN" in read(index["markers"][0]["offset"])["artifact"]["content"]


def test_report_index_reaches_original_version_after_an_update(tmp_path):
    from core.tool_result_view import MAX_PAGE_BYTES, page_result
    from shared.tools.builtin import _compact_artifact_read

    state = _state(tmp_path)
    text = "# 研究概况\n" + "逐项核对\n" * 9000 + "## 局限性\n- 第十三项 未执行\n"
    saved = state.save_artifact("experiment_log", "long", text)
    first = asyncio.run(execute("read_artifact", state, artifact_id=saved["id"]))
    address = {k: first[k] for k in ("artifact_id", "version")}
    index = first["report_index"]
    offset = index["sections"][-1]["offset"]
    assert text[offset:].startswith("## 局限性")
    assert "第十三项" not in json.dumps(first, ensure_ascii=False)
    assert index["markers"][-1]["marker"] == "未执行"
    page = page_result(
        first, json.dumps(first), "report", MAX_PAGE_BYTES, compactor=_compact_artifact_read
    )
    assert len(page.encode()) <= MAX_PAGE_BYTES
    assert json.loads(page)["report_index"] == index
    newer = state.save_artifact("experiment_log", "long", "Revision without the old rows")
    assert newer["version"] > address["version"]
    tail = asyncio.run(execute("read_artifact", state, offset=offset, **address))
    assert tail["artifact"]["content"] == text[offset:] and not tail["file_path"]


def test_versioned_manuscript_index_locates_the_abstract_after_results(tmp_path):
    from core.tool_result_view import MAX_PAGE_BYTES, page_result
    from nodes.writing.tools.w_project import manuscript_reading_text
    from shared.tools.builtin import _compact_artifact_read

    bootstrap(force=True)
    state = State.new("writing", tmp_path / "runs")
    main = Path("main.tex")
    text = manuscript_reading_text(main, [
        (main, r"\input{sections/abstract.tex}"),
        (Path("sections/01_methods.tex"), "实验方法\n" * 5000),
        (Path("sections/02_results.tex"), "Outcomes at the matched point."),
        (Path("sections/abstract.tex"), "The preliminary conclusion."),
        (Path("refs.bib"), "References"),
    ])
    saved = state.save_artifact("manuscript", "study", text)
    address = {"artifact_id": saved["id"], "version": saved["version"]}
    first = asyncio.run(execute("read_artifact", state, **address))
    page = page_result(first, json.dumps(first), "study", MAX_PAGE_BYTES, compactor=_compact_artifact_read)
    locators = {row["title"]: row["offset"] for row in json.loads(page)["report_index"]["sections"]}
    assert set(locators) == {"main.tex", "01_methods.tex", "02_results.tex", "abstract.tex"}
    assert "preliminary conclusion" not in page
    state.save_artifact("manuscript", "study", "New edition")
    tail = asyncio.run(execute("read_artifact", state, offset=locators["abstract.tex"], **address))
    assert tail["artifact"]["content"].startswith("% === source: sections/abstract.tex ===\nThe preliminary")


def test_single_source_manuscript_indexes_tex_or_markdown_headings():
    from shared.lib.report_navigation import report_index

    text = "% === source: main.tex ===\n" + r"\begin{abstract}" + "\n" + "文" * 21000
    text += "\n" + r"\section*{结果与局限}" + "\n" + r"% \section{Old}"
    abstract, results = report_index(text, "manuscript", 20_000)["sections"]
    assert abstract["title"] == "abstract" and results["title"] == "结果与局限"
    assert text[results["offset"]:].startswith(r"\section*{结果与局限}")
    index = report_index("# Draft\n" + "文" * 21000 + "\n## Discussion", "manuscript", 20_000)
    assert index["sections"][-1]["title"] == "Discussion"


def test_report_index_caps_headings_and_markers_and_excludes_large_json(tmp_path):
    from shared.lib.report_navigation import report_index

    text = ("### " + "长标题" * 90 + "\nfailed\n") * 1000 + "## 局限\nmissing\n"
    index = report_index(text, "experiment_log", 20_000)
    assert index["sampled"] and index["section_count"] == 1001
    assert len(index["sections"]) == len(index["markers"]) == 8
    assert index["marker_count"] > 500
    assert index["sections"][-1]["title"] == "局限" and index["markers"][-1]["marker"] == "missing"
    assert len(json.dumps(index, ensure_ascii=False).encode()) < 2000
    state = _state(tmp_path)
    payload = json.dumps([{"status": "not_run"}] * 20_000 + ["private-tail"])
    saved = state.save_artifact("experiment_log", "table", payload)
    first = asyncio.run(execute("read_artifact", state, artifact_id=saved["id"]))
    assert "report_index" not in first and "private-tail" not in json.dumps(first)
    assert len(first["artifact"]["content"]) == _MAX_ARTIFACT_CHARS
    assert "execute_python" in first["instruction"]


def test_report_offsets_are_not_bound_to_diverged_working_bytes(tmp_path):
    state = _state(tmp_path)
    saved = state.save_artifact("experiment_log", "edited", "recorded")
    state.find_artifact_path(saved["id"]).write_text("# Live\n" + "x" * 21000 + " NOT_RUN")
    view = asyncio.run(execute("read_artifact", state, artifact_id=saved["id"]))
    assert "report_index" not in view and "version" in view["coverage_note"]
