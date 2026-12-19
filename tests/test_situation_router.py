"""局面路由：调度器该由框架告诉它"现在处于哪种局面"，而不是自己翻大 prompt。

## 现场（2026-08-17，英国饮食文化开题）

新项目第一条消息，orchestrator 按训练先验规划了 literature → hypothesis →
writing 老管线并直接起了 literature。v2.1 的"开题入口是 hypothesis(Analysis)"
写在 prompt 第 200 行上下 —— 没竞争过第 89 行的老示例和 run_node 描述里的
过期节点名单。同一局面下模型每次都要重新从十几个段落里推断"我现在该干什么"。

## 机制

局面（fresh / flow_debt / in_research）是**机械可判**的：盘上有没有
research_state、hook_state 里有没有收尾欠账、有没有后台子节点在跑。
situation_router 在每条用户消息前判一次，**覆盖式**注入一条局面消息：

  - 覆盖不追加：旧局面消息先移除，防注入在长 session 里堆积；
  - 局面没变且旧消息还在 → 整体 no-op，保 byte-identity（驻定重放 / cache）；
  - 只在 turn 1 注入 —— 工具轮之间不动 messages，不打扰 prompt 前缀缓存。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.bootstrap import bootstrap

bootstrap()

from core.harness import NodeHarness                            # noqa: E402
from core.ledger import write_record                            # noqa: E402
from core.llm import LLMMessage                                 # noqa: E402
from core.loop_hooks import HookContext                         # noqa: E402
from core.loop_hooks_builtin import (                           # noqa: E402
    _SITUATION_MARKER,
    _situation_router_on_turn_start,
)
from core.state import State                                    # noqa: E402


def make_state(td: Path, node_type: str = "_orchestrator") -> State:
    os.environ["HARNESS_FRAMEWORK_HOME"] = str(td)
    return State.new(node_type=node_type, base_dir=td)


def make_ctx(state: State, messages: list | None = None, turn: int = 1) -> HookContext:
    return HookContext(
        harness=NodeHarness(node_type=state.node_type),
        state=state, messages=messages if messages is not None else [], turn=turn,
    )


def test_only_the_orchestrator_gets_routed() -> None:
    """局面路由是主入口的机制 —— producing 节点有自己的定向层，别重复注入。"""
    with tempfile.TemporaryDirectory() as td:
        state = make_state(Path(td), node_type="experiment")
        assert _situation_router_on_turn_start(make_ctx(state)) is None


def test_tool_rounds_do_not_reshuffle_messages() -> None:
    """turn>1 不注入 —— 工具轮之间动 messages 会打掉本轮的 prompt 前缀缓存。"""
    with tempfile.TemporaryDirectory() as td:
        state = make_state(Path(td))
        assert _situation_router_on_turn_start(make_ctx(state, turn=2)) is None


def test_mode_change_refreshes_approval_guidance_but_preserves_task_scope(tmp_path):
    state = make_state(tmp_path)
    messages = []
    for turn, (mode, label) in enumerate([
        ("assisted", "协作"), ("autonomous", "自主"), ("unattended", "无人值守"),
    ], 1):
        state.hook_state["autonomy_mode"] = mode
        fresh = _situation_router_on_turn_start(make_ctx(state, messages, turn=turn))
        assert len(fresh) == 1 and label in fresh[0].content
        assert "完成即止" in fresh[0].content and not messages
        messages.extend(fresh)
        assert _situation_router_on_turn_start(make_ctx(state, messages, turn=turn + 1)) is None


def test_missing_registered_state_does_not_choose_a_research_stage() -> None:
    """A new App container may hold an existing complete research project."""
    with tempfile.TemporaryDirectory() as td:
        state = make_state(Path(td))
        result = _situation_router_on_turn_start(make_ctx(state))
        assert result is not None and len(result) == 1
        body = result[0].content
        assert body.startswith(_SITUATION_MARKER)
        assert "fresh" in body
        assert "尚无已登记的 research_state" in body
        assert "→" not in body
        assert "run_node" not in body


def test_historical_flow_feedback_cannot_seize_current_work() -> None:
    """Retired post-node annotations are not an active research stage."""
    with tempfile.TemporaryDirectory() as td:
        state = make_state(Path(td))
        state.hook_state["pending_post_node_flow"] = [{
            "producing_node": "experiment",
            "producing_run_id": "run_abc",
            "review_state": "pending",
            "curator_state": "pending",
            "decision_state": "pending",
            "artifact_ids": ["experiment_log__x"],
        }]
        result = _situation_router_on_turn_start(make_ctx(state))
        assert result is not None
        body = result[0].content
        assert "fresh" in body
        assert "flow_debt" not in body
        assert "run_abc" not in body


def test_a_project_with_research_state_routes_by_verdict() -> None:
    """research_state 在盘上 → 局面 = in_research，给绝对路径 + verdict。"""
    with tempfile.TemporaryDirectory() as td:
        state = make_state(Path(td))
        worktree = Path(td) / "wt"
        worktree.mkdir()
        # research_state 是 Analysis 的原生文件 + 工作区账本一行
        record = write_record(worktree, artifact_type="research_state",
                              name="research_state", content="# research state",
                              directory="plan", metadata={"verdict": "continue"},
                              produced_by_node_type="analysis",
                              produced_by_run_id="r-hyp")
        state.project_worktree = worktree

        result = _situation_router_on_turn_start(make_ctx(state))
        assert result is not None
        body = result[0].content
        assert "in_research" in body
        assert "verdict=continue" in body
        # 地图必须给能直接粘进工具的坐标（E2E v22 教训）：绝对路径，指向 head 文件
        assert record["id"] == "research_state__research_state"
        assert str((worktree / "plan" / "research_state__research_state.md").resolve()) in body


def test_reinjection_replaces_instead_of_appending() -> None:
    """局面变了 → 旧局面消息被移除再注入新的；长 session 里不堆积。"""
    with tempfile.TemporaryDirectory() as td:
        state = make_state(Path(td))
        messages: list[LLMMessage] = []
        first = _situation_router_on_turn_start(make_ctx(state, messages))
        assert first is not None
        messages.extend(first)          # run_loop 会 append 注入结果
        messages.append(LLMMessage(role="user", content="开始研究"))

        # A real registered state changes the observed facts.
        worktree = Path(td) / "wt"
        worktree.mkdir()
        write_record(worktree, artifact_type="research_state", name="research_state",
                     content="Actual existing state", directory="plan", metadata={"verdict": "continue"},
                     produced_by_node_type="analysis", produced_by_run_id="actual-analysis")
        state.project_worktree = worktree
        second = _situation_router_on_turn_start(make_ctx(state, messages))
        assert second is not None
        markers = [m for m in messages
                   if m.role == "system"
                   and (m.content or "").startswith(_SITUATION_MARKER)]
        assert markers == []            # 旧的已被移除（新的由 run_loop append）
        assert "in_research" in second[0].content


def test_an_unchanged_situation_is_a_byte_identical_noop() -> None:
    """局面没变且旧消息还在 → 返回 None、不动 messages —— 驻定重放靠这条。"""
    with tempfile.TemporaryDirectory() as td:
        state = make_state(Path(td))
        messages: list[LLMMessage] = []
        first = _situation_router_on_turn_start(make_ctx(state, messages))
        assert first is not None
        messages.extend(first)
        before = [(m.role, m.content) for m in messages]

        assert _situation_router_on_turn_start(make_ctx(state, messages)) is None
        assert [(m.role, m.content) for m in messages] == before


def test_orchestrator_harness_enables_the_router() -> None:
    from core.loader import load_harness

    assert "situation_router" in load_harness("_orchestrator").loop_hooks


def test_active_nodes_belong_to_current_project_session_and_execution(tmp_path, monkeypatch):
    from core import pause
    from core.loop_hooks_builtin import _situation_overlays

    parent = State.new("_orchestrator", tmp_path, project_id="ours", session_id="session")
    def live(node, project, session, attached):
        child = State.new(node, tmp_path, project_id=project, session_id=session)
        if attached:
            child.execution.attach(parent.execution)
        return pause.ActiveRunInfo(child.run_id, node, child)
    runs = [live("analysis", "ours", "session", True), live("experiment", "other", "session", True),
            live("writing", "ours", "other", True), live("data", "ours", "session", False)]
    monkeypatch.setattr(pause, "list_active_runs", lambda: runs)
    rendered = "\n".join(_situation_overlays(parent))
    assert "1 个子节点" in rendered and "analysis" in rendered
    assert all(node not in rendered for node in ("experiment", "writing", "data"))


def test_cold_start_and_compaction_restore_evidence_and_exact_review_version(tmp_path, mem_worktree):
    from core.context_lifecycle import research_state_snapshot
    from core.loop_hooks_builtin import current_situation_notice
    from core.loader import load_harness

    workspace = mem_worktree
    writer = State.new("writing", tmp_path / "runs", project_id="same-project", session_id="paper", project_worktree=workspace)
    reader = State.new("_reviewer", writer.root.parent, project_id=writer.project_id, session_id="paper", project_worktree=workspace)
    def reopen():
        return State.new("_orchestrator", writer.root.parent, project_id=writer.project_id,
                         session_id="resume", project_worktree=workspace)
    write_record(workspace, artifact_type="research_state", name="research_state", directory="plan",
                 content="The old estimate was revised.", metadata={"version": 2,
                 "gaps": ["Fig 3 needs the corrected fit"], "hypotheses": [{"id": "H1", "status": "inconclusive",
                 "note": "Predictive skill revised from 0.717 to 0.145"}]},
                 produced_by_node_type="analysis", produced_by_run_id="assessment")
    paper = writer.save_artifact("manuscript", "main", "Revised comparison", {})
    paper_id = paper["id"]
    record = writer.read_artifact(paper_id)
    subject = {"artifact_id": paper_id, "version": record["version"], "content_hash": record["content_hash"]}
    import json
    def record_opinion(tag, name):
        from core.artifact_capabilities import save_typed_artifact
        save_typed_artifact(reader, artifact_type="review_critique", name=name,
                            content=json.dumps({"_composed_by": tag, "review_subject": subject}),
                            metadata={"review_subject": subject})
    def preview(figures):
        (writer.root / "writing_compiled_preview.json").write_text(json.dumps({
            "run_id": writer.run_id, "source_revision": "now", "previous_revision": "before",
            "changed_figure_files": figures}))
    preview([])
    first = current_situation_notice(reopen())[1]
    assert "0.145" in first and "图文件改动 0 项" in first and "未查到同版" in first
    preview(["fig3.png"])
    second = research_state_snapshot(load_harness("_orchestrator"), reopen())
    assert "fig3.png" in second.content and second.context_slot == "research_situation"
    record_opinion("reviewer_critique_lands_hook", "observed")
    assert "尚未提交" in current_situation_notice(reopen())[1]
    record_opinion("compose_review_critique", "submitted")
    assert "已有同版独审意见" in current_situation_notice(reopen())[1]
    writer.save_artifact("manuscript", "main", "Another version", {})
    latest = research_state_snapshot(load_harness("_orchestrator"), reopen()).content
    assert "未查到同版" in latest and "旧稿：v1" in latest
    assert "已有同版独审意见" not in latest


def test_continuation_keeps_original_brief_separate_from_current_request(tmp_path, monkeypatch):
    from core.context_lifecycle import research_state_snapshot
    from core.loader import load_harness
    from core.research_intake import record_human_input, record_intake

    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    state = State.new("_orchestrator", tmp_path / "runs", project_id="study", session_id="mine")
    record_intake(state.project_root, "另一会话的委托", session_id="other")
    brief = "先调查已发表的比较，在本地实验，写一篇英文论文。"
    record_human_input(state, brief)
    record_human_input(state, "继续吧")
    record_intake(state.project_root, "尚未收到的修订", session_id="mine")
    snapshot = research_state_snapshot(load_harness("_orchestrator"), state).content
    assert brief in snapshot and "不新增授权" in snapshot
    assert "本轮用户委托：继续吧" in snapshot
    assert "另一会话的委托" not in snapshot and "尚未收到的修订" not in snapshot
    record_human_input(state, "先暂停，只说进度")
    latest = research_state_snapshot(load_harness("_orchestrator"), state).content
    assert "本轮用户委托：先暂停，只说进度" in latest
    assert "本轮用户委托：继续吧" not in latest
