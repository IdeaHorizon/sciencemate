"""说了完成，交付物清单就得**机械地**递到调度器手上。

## 缺口（wangd 2026-08-23）

「你哪怕出了一篇论文、搞定了之后，调度器到最后是不是得给用户一个明确的答复
啊？说做了什么、输出有哪些，然后把 PDF、图片摆出来。现在是没有这一套。」

查证属实：机械的只有否定门（`core/closure.py`：没闭环不许说完成）。正面义务
为零。实测三种失败：v27 写了汇报但产物是**纯文本路径点不开**、v28 报了
completed 却根本没冻结、v29 卡死一个字都没有。

本文件钉的是"送达"这一半：框架扫盘算出清单并递过去，摆不摆、摆哪几件归模型
（同 PR#634 的分工）。

夹具按现行记录模型造：正文是节点目录下的原生文件（`paper/manuscript__paper.tex`），
冻结是工作区账本（`core/ledger`）上的一行 —— 清单读的就是这本账。
"""
from __future__ import annotations

from coordinator_turn_fixture import settle

from pathlib import Path

import pytest

from core import closing_manifest as cm
from core.artifact_provenance import produced
from core.ledger import workspace_store
from core.project_workspace import _NODE_WORKSPACES as _DIRS  # 节点 → 目录


def _workspace(tmp_path: Path, *, node: str = "writing") -> Path:
    (tmp_path / _DIRS[node]).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _freeze(ws: Path, *, node: str, artifact_id: str, metadata: dict | None = None,
            version: int = 1, frozen_at: str = "2026-08-23T00:00:00+00:00") -> Path:
    """落一份记录并冻结：正文进节点目录，冻结是账本上的一行，文件一个字节不动。

    `version` 大于账本上的当前版本时，同一身份连续 save 到那一版再冻 —— 账本记
    版本，快照与 git 历史留旧版。返回正文文件的绝对路径。
    """
    # 夹具的 id 形状照真产物（`<type>__<slug>`）；没写类型前缀的就当论文。
    artifact_type = artifact_id.split("__", 1)[0] if "__" in artifact_id else "manuscript"
    store = workspace_store(ws)
    head = store.head(artifact_id)
    current = head.version if head is not None else 0
    for _ in range(max(version - current, 0 if head is not None else 1)):
        previous = store.head(artifact_id)
        store.save(
            artifact_id=artifact_id, artifact_type=artifact_type, name=artifact_id,
            content="x", metadata=metadata or {}, directory=ws / _DIRS[node],
            created_at=frozen_at, provenance=produced(node, "fixture"),
            produced_by_node_type=node, produced_by_run_id="fixture",
            by_node=node, by_run="fixture",
            amendment=({"from_version": previous.version, "reason": "Updated fixture source"}
                       if previous and previous.frozen and previous.frozen_version == previous.version else None),
        )
    store.freeze(artifact_id, metadata_patch={}, by_node=node, by_run="fixture",
                 frozen_at=frozen_at)
    return store.abs_path(store.head(artifact_id))


# ── 清单本身 ────────────────────────────────────────────────────────────────

def test_a_frozen_artifact_shows_up_with_a_workspace_relative_path(tmp_path) -> None:
    ws = _workspace(tmp_path)
    _freeze(ws, node="writing", artifact_id="manuscript__paper")
    [item] = cm.frozen_deliverables(ws)
    assert item.artifact_id == "manuscript__paper"
    assert item.path == "paper/manuscript__paper.tex"


def test_an_absolute_pdf_path_is_relativised(tmp_path) -> None:
    """真样本形状：frozen manuscript 的 `metadata.pdf_path` 是**绝对路径**。

    渲染层只放行工作区相对路径（那是零点击外泄的防线，不是格式讲究），
    所以原样抄进正文 = 用户看到一串点不开的字符。必须相对化。
    """
    ws = _workspace(tmp_path)
    pdf = ws / "paper" / "latex_build" / "paper_clean" / "main_clean.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.4\n")
    _freeze(ws, node="writing", artifact_id="manuscript__paper",
            metadata={"pdf_path": str(pdf)})
    [item] = cm.frozen_deliverables(ws)
    assert item.companions == ["paper/latex_build/paper_clean/main_clean.pdf"]


def test_a_node_relative_figure_path_is_found(tmp_path) -> None:
    """真产物形状：图的路径相对于**产物自己的节点目录**，不是工作区根。

    真样本（RW_FPT clean_results v2）记的是 `runtime/clean/fig1_tail_loglog.png`，
    而产物在 `experiments/` —— 只按工作区根解析就永远找不到那两张图，
    而"把图片摆出来"正好是用户要的一半。这条是回归钉：跑真数据之前我写的
    第一版就是只按根解析，单测全绿。
    """
    ws = _workspace(tmp_path, node="experiment")
    fig = ws / "experiments" / "runtime" / "clean" / "fig1_tail_loglog.png"
    fig.parent.mkdir(parents=True)
    fig.write_bytes(b"\x89PNG")
    _freeze(ws, node="experiment", artifact_id="clean_results__x",
            metadata={"figures": ["runtime/clean/fig1_tail_loglog.png"]})
    [item] = cm.frozen_deliverables(ws)
    assert item.companions == ["experiments/runtime/clean/fig1_tail_loglog.png"]


def test_a_path_buried_in_a_descriptive_sentence_is_still_found(tmp_path) -> None:
    """真产物形状：图记在 metadata 里，但记成了**带说明的句子**。

    Buffon 课题实测（2026-08-23，部署之后拿刚跑完的真课题验才照出来）：

        "runtime/out/convergence.png (log-log, 9 点 chi2 CI 误差线, OLS 线, …)"

    整串不是路径。只把整个字符串当路径试，这个课题唯一的一张图一件都找不到 ——
    而"把图片摆出来"正好是用户要的一半。前一个课题（RW_FPT）记的是干净路径，
    所以第一版在它身上是好的：**两个真项目两种写法**，一个样本证明不了通用。

    误报由"这个文件在工作区里真的存在"兜住：捞错的字符串命中不了真文件。
    """
    ws = _workspace(tmp_path, node="experiment")
    fig = ws / "experiments" / "runtime" / "out" / "convergence.png"
    fig.parent.mkdir(parents=True)
    fig.write_bytes(b"\x89PNG")
    _freeze(ws, node="experiment", artifact_id="experiment_log__x", metadata={
        "figures": ["runtime/out/convergence.png (log-log, 9 点 chi2 CI 误差线, OLS 线)"],
    })
    [item] = cm.frozen_deliverables(ws)
    assert item.companions == ["experiments/runtime/out/convergence.png"]


def test_prose_that_names_no_real_file_yields_nothing(tmp_path) -> None:
    """从散文里捞路径**不能**变成瞎猜：捞出来的东西必须真在盘上。"""
    ws = _workspace(tmp_path)
    _freeze(ws, node="writing", artifact_id="m", metadata={
        "note": "见 v2.1 的 report.pdf 与 figure-3.png（都还没生成）",
        "version": "1.2.3",
    })
    [item] = cm.frozen_deliverables(ws)
    assert item.companions == []


def test_figures_and_pdfs_outrank_source_fragments(tmp_path) -> None:
    """伴随文件按**可呈现性**排序，不是按 dict 遍历顺序。

    真数据实测：manuscript v4 的 metadata 走一遍能命中十几个文件，按遍历顺序
    取前 6 选出来的是 main.tex / frontmatter.tex / abstract.tex 这些 tex 碎片，
    而两张真该摆的图被挤掉了。拿迭代顺序当重要性，和当初 orientation 拿字母序
    当重要性是同一个错。
    """
    ws = _workspace(tmp_path)
    files = ["a.tex", "b.tex", "c.tex", "d.tex", "e.tex", "f.tex",
             "main.pdf", "fig.png"]
    for name in files:
        (ws / "paper" / name).write_bytes(b"x")
    _freeze(ws, node="writing", artifact_id="m",
            metadata={"parts": [f"{n}" for n in files]})
    [item] = cm.frozen_deliverables(ws)
    assert item.companions[0] == "paper/fig.png"
    assert item.companions[1] == "paper/main.pdf"


def test_a_path_outside_the_workspace_is_dropped(tmp_path) -> None:
    """别人机器上的路径、或平台缓存里的东西，摆出来只会是死链。"""
    outside = tmp_path.parent / "elsewhere.pdf"
    outside.write_bytes(b"%PDF")
    ws = _workspace(tmp_path)
    _freeze(ws, node="writing", artifact_id="m", metadata={"pdf_path": str(outside)})
    [item] = cm.frozen_deliverables(ws)
    assert item.companions == []


def test_companions_are_found_by_scanning_values_not_a_key_list(tmp_path) -> None:
    """判据是"这个字符串是不是工作区里真实存在的文件"，不是查一份键名单。

    写死 `("pdf_path", "figure_paths", …)` 就是名单式护栏：新加的键默认漏过，
    而且漏了没人会发现。这里用一个**从没有人见过的键名**验它默认被覆盖。
    """
    ws = _workspace(tmp_path)
    fig = ws / "paper" / "figures" / "fig1.png"
    fig.parent.mkdir(parents=True)
    fig.write_bytes(b"\x89PNG")
    _freeze(ws, node="writing", artifact_id="m",
            metadata={"some_key_nobody_has_ever_written": {"nested": [str(fig)]}})
    [item] = cm.frozen_deliverables(ws)
    assert item.companions == ["paper/figures/fig1.png"]


def test_a_ledger_row_whose_file_is_gone_is_not_offered(tmp_path) -> None:
    """账本里有、盘上没有：报出去只会让模型引一个 404。"""
    ws = _workspace(tmp_path)
    path = _freeze(ws, node="writing", artifact_id="m")
    path.unlink()
    assert cm.frozen_deliverables(ws) == []


def test_the_latest_freeze_wins(tmp_path) -> None:
    """账本是 append-only：冻了、修订到 v7、再冻 → 多行 freeze，报最近冻结的那版。"""
    ws = _workspace(tmp_path)
    _freeze(ws, node="writing", artifact_id="m", version=1, frozen_at="2026-08-01T00:00:00+00:00")
    _freeze(ws, node="writing", artifact_id="m", version=7, frozen_at="2026-08-23T00:00:00+00:00")
    [item] = cm.frozen_deliverables(ws)
    assert item.version == 7


# ── 「摆出来了没有」的判据 ───────────────────────────────────────────────────

def test_a_bare_path_in_prose_does_not_count_as_presented(tmp_path) -> None:
    """v27 的收尾汇报就是这样写的：路径提了，但用户点不开。

    判据必须落在**效果**上（可点），不能落在"提没提过"上。
    """
    ws = _workspace(tmp_path)
    _freeze(ws, node="writing", artifact_id="m")
    items = cm.frozen_deliverables(ws)
    prose = "论文 PDF（终稿）：paper/m.tex"
    assert cm.unpresented(items, prose) == items


def test_presenting_the_pdf_settles_the_whole_deliverable(tmp_path) -> None:
    """论文的可点入口是 PDF，不是那份 .tex —— 要求两个都摆是形式主义。"""
    ws = _workspace(tmp_path)
    pdf = ws / "paper" / "latex_build" / "main.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF")
    _freeze(ws, node="writing", artifact_id="m", metadata={"pdf_path": str(pdf)})
    items = cm.frozen_deliverables(ws)
    text = "论文终稿：[UK food culture (PDF)](paper/latex_build/main.pdf)"
    assert cm.unpresented(items, text) == []


def test_an_inline_image_counts_too(tmp_path) -> None:
    ws = _workspace(tmp_path)
    fig = ws / "paper" / "fig1.png"
    fig.write_bytes(b"\x89PNG")
    _freeze(ws, node="writing", artifact_id="m", metadata={"figure": str(fig)})
    items = cm.frozen_deliverables(ws)
    assert cm.unpresented(items, "![尾部 log-log](paper/fig1.png)") == []


# Final facts are projected by the runtime without another author turn.
def test_actual_files_are_appended_idempotently_without_review_claim(tmp_path):
    ws = _workspace(tmp_path)
    pdf = ws / "paper" / "main.pdf"
    pdf.write_bytes(b"%PDF")
    _freeze(ws, node="writing", artifact_id="manuscript__paper", metadata={"pdf_path": str(pdf)})
    state = _ctx(ws, "").state
    original = "研究结论及限制。"
    out = cm.append_to_reply(state, original)
    assert original in out and "[main.pdf](paper/main.pdf)" in out
    assert "不表示科学审读通过" in out
    assert cm.append_to_reply(state, out) == out


def test_large_catalog_only_fills_the_main_entry_points_once(tmp_path):
    ws = _workspace(_workspace(tmp_path, node="experiment"))
    for i in range(cm.MAX_LISTED + 2):
        _freeze(ws, node="experiment", artifact_id=f"clean_results__trial_{i}")
    for name in ("a.tex", "notes.md", "paper.pdf", "source.zip", "plot.png"):
        (ws / "paper" / name).write_bytes(b"test")
    _freeze(ws, node="writing", artifact_id="manuscript__paper",
            metadata={"parts": ["notes.md", "a.tex", "paper.pdf", "plot.png", "source.zip"]})
    state = _ctx(ws, "").state
    out = cm.append_to_reply(state, "结论和限制。")
    assert cm._markdown_targets(out) == {"paper/paper.pdf", "paper/source.zip"}
    assert "clean_results" not in out and out.count("未查到同版独审意见") == 1
    assert cm.append_to_reply(state, out) == out
    assert len(cm.frozen_deliverables(ws)) == cm.MAX_LISTED + 3


@pytest.mark.parametrize("unattended", [True, False])
def test_current_submission_does_not_advertise_an_inherited_paper_or_frozen_logs(tmp_path, unattended):
    from core.state import State
    from tests.test_project_workspace import _worktree
    ws = _worktree(tmp_path)
    (ws / "paper/old.pdf").write_bytes(b"previous")
    _freeze(ws, node="writing", artifact_id="manuscript__old", metadata={"pdf_path": "old.pdf"})
    state = State.new("_orchestrator", tmp_path / "runs", project_worktree=ws)
    state.submission_id = "current"
    if unattended:
        state.unattended_submission_id = "current"
        state.submission_id = "steering"
    state.append_transcript("subagent_call_end", child_run_id="another")
    settle(state)
    assert cm.append_to_reply(state, "本轮只补做了实验。") == "本轮只补做了实验。"
    _freeze(ws, node="experiment", artifact_id="experiment_log__trial")
    assert not cm.frozen_deliverables(ws, for_reply=True, producers={"another"})
    assert len(cm.frozen_deliverables(ws, for_reply=True)) == 1
    state.append_transcript("subagent_call_end", child_run_id="fixture")
    out = cm.append_to_reply(state, "本轮取得了相应的稿件。")
    assert "[old.pdf]" in out and "experiment_log" not in out


def test_verified_working_links_are_pinned_once_to_the_submitted_version(tmp_path, monkeypatch):
    from tests.test_registered_writing_delivery import submitted_author

    author, result = submitted_author(tmp_path, monkeypatch, "draft")
    ws = author.project_worktree
    meta = author.read_artifact(result["artifact"]["id"])["metadata"]
    state = _ctx(ws, "").state
    pdf = "[论文](paper/manuscript.pdf)"
    pair = pdf + " · [源码](paper/manuscript-source.zip)"
    out = cm.append_to_reply(state, pair)
    assert "未查到同版独审意见" in out and "paper/manuscript.pdf" not in out
    assert out.count(meta["pdf_path"]) == out.count(meta["source_bundle_path"]) == 1
    assert cm.append_to_reply(state, out) == out
    single = cm.append_to_reply(state, pdf)
    assert single.count(meta["source_bundle_path"]) == single.count(meta["pdf_path"]) == 1
    assert "paper/manuscript.pdf" not in single
    assert single.count("未查到同版独审意见") == 1
    (ws / "paper/manuscript.pdf").write_bytes(b"changed")
    assert cm.append_to_reply(state, out) == out
    updated = cm.append_to_reply(state, pair)
    assert meta["pdf_path"] in updated and "未查到与这份 PDF 同版" in updated


def test_an_observation_failure_never_swallows_the_original_reply(tmp_path, monkeypatch):
    state = _ctx(_workspace(tmp_path), "").state
    def fail(_):
        raise OSError("ledger unavailable")
    monkeypatch.setattr(cm, "frozen_deliverables", fail)
    reply = "已完成草稿。"
    assert cm.append_to_reply(state, reply) == reply


def test_delivery_and_read_only_observers_cannot_veto_finishing():
    import core.loop_hooks_builtin
    import nodes._reviewer.hooks
    from core.loop_hooks import get_loop_hook
    for name in ("closing_manifest", "presentation_gate", "read_only_promise", "offer_to_the_organisation"):
        assert get_loop_hook(name).on_before_finish is None
    # The reviewer can be asked to save its actual opinion. That authority
    # never extends to a manuscript author's decision to finish.
    from types import SimpleNamespace
    reviewer = get_loop_hook("reviewer_critique_lands")
    assert reviewer.on_before_finish(SimpleNamespace(state=SimpleNamespace(node_type="writing"))) is None


def _ctx(ws: Path, assistant_text: str):
    """最小 HookContext：本 hook 只用到 messages / state.project_worktree。"""
    from core.llm import LLMMessage
    from core.loop_hooks import HookContext

    class _State:
        project_worktree = ws
        hook_state: dict = {}

        def append_transcript(self, *_a, **_k):
            return None

    state = _State()
    settle(state)
    return HookContext(
        harness=None, state=state, turn=3,
        messages=[
            LLMMessage(role="user", content="继续"),
            LLMMessage(role="assistant", content=assistant_text),
            LLMMessage(role="system", content="别的 hook 追加的东西"),
        ],
    )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_registered_draft_links_keep_the_stage_without_freeze_or_another_author_turn(tmp_path):
    import hashlib
    from types import SimpleNamespace
    from core.artifact_delivery import SUBMISSION_FIELD, submission_receipt
    ws = _workspace(tmp_path)
    pdf = ws / "paper/draft.pdf"
    pdf.write_bytes(b"%PDF-1.4\nactual draft")
    metadata = {"deliverable": True, "quality_status": "draft", "pdf_path": str(pdf),
                "pdf_sha256": "sha256:" + hashlib.sha256(pdf.read_bytes()).hexdigest()}
    author = SimpleNamespace(node_type="writing", run_id="original-author")
    metadata[SUBMISSION_FIELD] = submission_receipt(author, "Actual draft source", metadata)
    workspace_store(ws).save(artifact_id="manuscript__draft", artifact_type="manuscript", name="draft",
        content="Actual draft source", metadata=metadata, directory=ws / _DIRS["writing"],
        created_at="2026-11-29T00:00:00+00:00", provenance=produced("writing", author.run_id),
        produced_by_node_type="writing", produced_by_run_id=author.run_id,
        by_node="writing", by_run=author.run_id)
    state = _ctx(ws, "").state
    reply = "已有研究草稿，科学缺口尚未解决。"

    output = cm.append_to_reply(state, reply)

    assert reply in output
    assert "[draft.pdf](paper/draft.pdf)（作者标记 draft，未查到同版独审意见）" in output
    assert cm.append_to_reply(state, output) == output
    assert not workspace_store(ws).head("manuscript__draft").frozen


def test_a_real_unregistered_draft_link_needs_no_submission_to_preserve_the_reply(tmp_path):
    ws = _workspace(tmp_path)
    (ws / "paper/draft.tex").write_text("An existing source draft")
    state = _ctx(ws, "").state
    reply = "已有[源码草稿](paper/draft.tex)，本轮仍有未完成项。"

    assert cm.append_to_reply(state, reply) == reply


def _observed_file_state(tmp_path):
    import hashlib
    from core.state import State
    from tests.test_project_workspace import _worktree
    ws = _worktree(tmp_path)
    state = State.new("_orchestrator", tmp_path / "runs", project_worktree=ws)
    path = ws / "paper/first.pdf"
    path.write_bytes(b"%PDF-1.4\nfirst known draft")
    item = {"path": str(path), "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            "kind": "pdf", "basis": "current_render", "current": True}
    return state, path, item


def test_presented_output_does_not_repeat_on_an_unrelated_reply_and_a_new_child_still_appears(tmp_path):
    import hashlib
    state, first, item = _observed_file_state(tmp_path)
    state.append_transcript("subagent_call_end", child_run_id="first-child", observed_files=[item])
    first_reply = cm.append_to_reply(state, "本轮稿件已保存。")
    assert "[first.pdf](paper/first.pdf)" in first_reply

    unrelated = "这个问题需要区分测量范围与推断。"
    assert cm.append_to_reply(state, unrelated) == unrelated
    second = first.with_name("second.pdf")
    second.write_bytes(b"%PDF-1.4\nnew child output")
    new = {**item, "path": str(second), "sha256": "sha256:" + hashlib.sha256(second.read_bytes()).hexdigest()}
    state.append_transcript("subagent_call_end", child_run_id="second-child", observed_files=[new])
    second_reply = cm.append_to_reply(state, "新的子任务已返回。")
    assert "[second.pdf](paper/second.pdf)" in second_reply
    assert "first.pdf" not in second_reply


def test_a_model_presented_link_records_the_same_display_boundary_without_repeating_it(tmp_path):
    import json
    state, path, item = _observed_file_state(tmp_path)
    state.append_transcript("subagent_call_end", child_run_id="original-child", observed_files=[item])
    reply = "已有[本轮稿件](paper/first.pdf)，其科学结论仍须核查。"

    assert cm.append_to_reply(state, reply) == reply
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    [presented] = [row for row in events if row.get("event") == "observed_output_links_presented"]
    assert presented["paths"] == ["paper/first.pdf"]
    assert presented["files"][0]["sha256"] == item["sha256"]
    assert cm.append_to_reply(state, "这是另一个说明。") == "这是另一个说明。"


def test_an_output_first_observed_after_pause_is_still_presented_once(tmp_path):
    state, path, item = _observed_file_state(tmp_path)
    state.append_transcript("subagent_call_paused", child_run_id="original-child")
    waiting = "原任务仍在等待答复。"
    assert cm.append_to_reply(state, waiting) == waiting
    state.append_transcript("subagent_call_end", child_run_id="original-child", observed_files=[item])

    result = cm.append_to_reply(state, "原子任务已恢复并返回文件。")
    assert "[first.pdf](paper/first.pdf)" in result
    assert cm.append_to_reply(state, "后续补充。") == "后续补充。"


def test_a_changed_observed_file_is_visible_with_its_version_uncertainty(tmp_path):
    state, path, item = _observed_file_state(tmp_path)
    state.append_transcript("subagent_call_end", child_run_id="original-child", observed_files=[item])
    assert "[first.pdf](paper/first.pdf)" in cm.append_to_reply(state, "先前文件已保存。")
    path.write_bytes(b"%PDF-1.4\nchanged outside the original render")
    # A later observation knows the old binding; actual bytes are different.
    state.append_transcript("subagent_call_end", child_run_id="later-child", observed_files=[item])

    result = cm.append_to_reply(state, "后续文件已发生变化。")
    assert "[first.pdf](paper/first.pdf)（文件字节已变化；尚未核实同版）" in result
    assert cm.append_to_reply(state, "不再重复旧文件。") == "不再重复旧文件。"


def test_an_unverified_file_already_linked_in_prose_keeps_the_version_finding(tmp_path):
    state, path, item = _observed_file_state(tmp_path)
    state.append_transcript("subagent_call_end", child_run_id="original-child",
                            observed_files=[{**item, "basis": "observed_file", "current": False}])
    reply = "[已有稿件](paper/first.pdf)"

    result = cm.append_to_reply(state, reply)
    assert reply in result and "尚未核实同版" in result
    assert result.count("](paper/first.pdf)") == 1
    assert cm.append_to_reply(state, "另一个问题。") == "另一个问题。"


def test_a_new_child_can_present_the_same_named_output_but_duplicate_collection_cannot(tmp_path):
    state, path, item = _observed_file_state(tmp_path)
    state.append_transcript("subagent_call_end", child_run_id="original-child", observed_files=[item])
    assert "[first.pdf](paper/first.pdf)" in cm.append_to_reply(state, "原子任务结果。")
    state.append_transcript("subagent_call_end", child_run_id="original-child", observed_files=[item])
    assert cm.append_to_reply(state, "仅重复收集原结果。") == "仅重复收集原结果。"
    state.append_transcript("subagent_call_end", child_run_id="new-child", observed_files=[item])
    assert "[first.pdf](paper/first.pdf)" in cm.append_to_reply(state, "新子任务也返回了该文件。")


def test_final_pair_supersedes_only_other_observations_of_the_same_manuscript(tmp_path):
    import hashlib
    from types import SimpleNamespace
    from core.artifact_delivery import SUBMISSION_FIELD, submission_receipt

    state, unrelated, independent_file = _observed_file_state(tmp_path)
    ws = state.project_worktree
    author = SimpleNamespace(node_type="writing", run_id="writer")
    store = workspace_store(ws)
    versions = []
    for version in ("first", "second"):
        folder = f"paper/deliveries/{version}"
        (ws / folder).mkdir(parents=True)
        meta = {"deliverable": True, "delivery_snapshot": {
            "schema_version": 1, "root": folder, "source_files": [], "working_outputs": {}}}
        for field, name in (("pdf", "paper.pdf"), ("source_bundle", "sources.zip")):
            path = f"{folder}/{name}"
            content = f"{version} {field}".encode()
            (ws / path).write_bytes(content)
            meta[field + "_path"] = path
            meta[field + "_sha256"] = "sha256:" + hashlib.sha256(content).hexdigest()
        meta[SUBMISSION_FIELD] = submission_receipt(author, version, meta)
        store.save(artifact_id="manuscript__paper", artifact_type="manuscript", name="paper",
                   content=version, metadata=meta, directory=ws / "paper", created_at=version,
                   produced_by_node_type="writing", produced_by_run_id="writer",
                   provenance=produced("writing", "writer"), by_node="writing", by_run="writer")
        versions.append(meta)

    older, newer = versions
    # An author can explicitly select an earlier version even when a newer one exists.
    reply = f"[PDF]({older['pdf_path']}) [Source]({older['source_bundle_path']})"
    other_version = {"kind": "pdf", "path": newer["pdf_path"], "sha256": newer["pdf_sha256"],
                     "current": True, "basis": "submitted_snapshot"}
    state.append_transcript("subagent_call_end", child_run_id="writer",
                            observed_files=[other_version, independent_file])
    result = cm.append_to_reply(state, reply)
    assert older["pdf_path"] in result and older["source_bundle_path"] in result
    assert newer["pdf_path"] not in result and unrelated.name in result
    assert "paper v1 · 未查到同版独审意见" in result and "paper v2" not in result
    assert cm.append_to_reply(state, result).count("paper v1 ·") == 1
    for field in ("pdf_path", "source_bundle_path"):
        partial = cm.append_to_reply(state, f"[History]({older[field]})")
        assert all(partial.count(older[key]) == 1 and newer[key] not in partial
                   for key in ("pdf_path", "source_bundle_path"))
        assert cm.append_to_reply(state, partial) == partial
    pdf_only = f"[PDF]({newer['pdf_path']})"
    assert "paper v2 · 未查到同版独审意见" in cm.append_to_reply(state, pdf_only)
    assert cm.append_to_reply(state, "Follow-up") == "Follow-up"
    (ws / older["source_bundle_path"]).write_bytes(b"different source")
    selected, covered = cm._linked_manuscript_versions(ws, cm._markdown_targets(reply))
    assert not selected and not covered
    damaged = cm.append_to_reply(state, f"[History]({older['pdf_path']})")
    assert older["source_bundle_path"] not in damaged and newer["source_bundle_path"] not in damaged


def test_working_pdf_registration_is_checked_against_actual_bytes_and_author_history(tmp_path):
    import hashlib
    from types import SimpleNamespace
    from core.artifact_delivery import SUBMISSION_FIELD, submission_receipt

    ws = _workspace(tmp_path)
    working = ws / "paper/manuscript.pdf"
    working.write_bytes(b"first PDF")
    state = _ctx(ws, "").state
    reply = "登记主稿 [PDF](paper/manuscript.pdf)"
    note = "项目中未查到与这份 PDF 同版的作者提交回执"
    assert note in cm.append_to_reply(state, reply)
    assert cm.append_to_reply(state, cm.append_to_reply(state, reply)).count(note) == 1

    other = ws / "paper/notes.pdf"
    other.write_bytes(working.read_bytes())
    ordinary = "[Notes](paper/notes.pdf)"
    assert cm.append_to_reply(state, ordinary) == ordinary

    author = SimpleNamespace(node_type="writing", run_id="author")
    for version in ("first", "second"):
        content = version + " PDF"
        meta = {"pdf_path": "paper/manuscript.pdf", "deliverable": True,
                "pdf_sha256": "sha256:" + hashlib.sha256(content.encode()).hexdigest()}
        meta[SUBMISSION_FIELD] = submission_receipt(author, content, meta)
        workspace_store(ws).save(artifact_id="manuscript__paper", artifact_type="manuscript", name="paper",
            content=content, metadata=meta, directory=ws / "paper", created_at=version,
            provenance=produced("writing", author.run_id), produced_by_node_type="writing",
            produced_by_run_id=author.run_id, by_node="writing", by_run=author.run_id)
    assert note not in cm.append_to_reply(state, reply)
    working.write_bytes(b"independently edited after submission")
    assert note in cm.append_to_reply(state, reply)
