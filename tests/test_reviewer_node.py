"""Explicit review, delivery without paperwork, and owned legacy decisions.

Ordinary research does not automatically acquire a review/approval chain.
Existing legacy decisions retain their original identity and human choice.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.artifact_provenance import forwarded, produced
from core.bootstrap import bootstrap

bootstrap()

from core.state import State                                      # noqa: E402
from core.harness import NodeHarness                              # noqa: E402
from core.loader import load_harness                              # noqa: E402
from core.tool_registry import get_tool                           # noqa: E402


def make_state(td: Path, node_type: str = "_orchestrator") -> State:
    os.environ["HARNESS_FRAMEWORK_HOME"] = str(td)
    return State.new(node_type=node_type, base_dir=td)


def _review_provenance(state: State) -> dict:
    return forwarded(
        produced("_reviewer", "review-run"),
        via_node_type=state.node_type,
        via_run_id=state.run_id,
    )


# ─────────────────────────────────────────────────────────────────────────────
# _reviewer harness
# ─────────────────────────────────────────────────────────────────────────────

# test_reviewer_harness_loads 已随 QC 层删除（2026-08-22）：改为下方新断言

def test_reviewer_checks_delivery_format_against_the_current_use(tmp_path):
    h = load_harness("_reviewer")
    # Exercise the actual delivery below; the review prompt can be rewritten
    # without retaining two particular Chinese phrases from its predecessor.
    assert "缺图 → critical" not in " ".join(h.rules)
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tools.w_common import paper_dir, write_json
    from nodes.writing.tools.w_deliver import _submit_manuscript
    author = _bound_author(tmp_path)
    render = _rendered(author)
    render.pop("hard_lines")
    write_json(author, paper_dir(author) / "render_report.json", render)
    for name in ("brief.yaml", "author_notes.md"):
        (paper_dir(author) / name).unlink(missing_ok=True)
    delivered = asyncio.run(_submit_manuscript(author))
    assert delivered["status"] == "success", delivered
    assert Path(delivered["pdf_path"]).is_file()
    assert Path(delivered["source_bundle_path"]).is_file()
    assert delivered["known_gaps"]  # no review is not scientific approval or a finish veto.


def test_reviewer_in_kb_heuristic_injection():
    """_reviewer 跟 _curator 一样：system_prompt 自动注入 KB 启发式 rule"""
    from core.context_engine import build_messages, _should_inject_kb_heuristic
    assert _should_inject_kb_heuristic("_reviewer")
    assert _should_inject_kb_heuristic("_curator")
    assert not _should_inject_kb_heuristic("_orchestrator")
    print("  ✓ _reviewer 在 KB heuristic injection 白名单内")


# ─────────────────────────────────────────────────────────────────────────────
# present_decision_package 工具
# ─────────────────────────────────────────────────────────────────────────────

def test_present_decision_package_tool_registered():
    t = get_tool("present_decision_package")
    assert t is not None
    print("  ✓ present_decision_package tool registered")


def test_decision_package_render_with_review():
    from shared.tools.library.decision_package import _render_decision_package
    text = _render_decision_package(
        source_node_type="hypothesis",
        producing_run_id="r_abc",
        producing_summary="12 turns",
        artifact_ids_produced=["pre_registration__test"],
        curator_summary="+3 claims",
        review_critique_json={
            "verdict": "approve_with_revisions",
            "confidence": 0.7,
            "strengths": ["criteria 量化"],
            "concerns": [{"severity": "major", "description": "N power 不够"}],
            "recommended_action": {"action": "revise", "feedback_to_next_run": "Add power justification"},
        },
        review_failed_reason=None,
        offer=_offer_for_test("revise"),
        recommended_feedback="Add power justification",
    )
    assert "approve_with_revisions" in text
    assert "← recommended" in text
    # v0.5 起 5 个 option
    for i in (1, 2, 3, 4, 5):
        assert f"[{i}]" in text, f"missing option [{i}]"
    assert "REDIRECT" in text     # v0.5 新增 [3]
    assert "N power 不够" in text
    print("  ✓ decision package 渲染 standard 路径 OK")


def test_decision_package_render_review_failed():
    from shared.tools.library.decision_package import _render_decision_package
    text = _render_decision_package(
        source_node_type="experiment",
        producing_run_id="r_exp",
        producing_summary="",
        artifact_ids_produced=["experiment_log__xx"],
        curator_summary="+1 claim",
        review_critique_json=None,
        review_failed_reason="LLM timeout after 3 retries",
        offer=_offer_for_test("proceed"),
        recommended_feedback="",
    )
    # 2026-07-09（架构修复 C）：review 失败改 fail-closed —— 不再 "proceeding
    # without review"（默认 PROCEED），而是默认推荐 REVISE，不在无质量信号时放行。
    assert "review 失败" in text
    assert "LLM timeout" in text
    assert "fail-closed" in text and "REVISE" in text
    assert "proceeding without review" not in text
    print("  ✓ decision package review-failed 现在 fail-closed（默认 REVISE）")


def test_decision_package_render_review_skipped():
    from shared.tools.library.decision_package import _render_decision_package
    text = _render_decision_package(
        source_node_type="data",
        producing_run_id="r_data",
        producing_summary="",
        artifact_ids_produced=["dataset__lj"],
        curator_summary="+0 KB changes",
        review_critique_json=None,
        review_failed_reason=None,
        offer=_offer_for_test("proceed"),
        recommended_feedback="",
    )
    assert "skipped" in text and "owner opted out" in text
    print("  ✓ decision package 渲染 owner-skip 路径 OK")


def test_decision_package_recommended_index_from_action():
    from shared.tools.library.decision_package import _recommended_index_from_action
    # v0.5：5 个 option（新增 redirect_upstream 在 index 2）
    assert _recommended_index_from_action("proceed") == 0
    assert _recommended_index_from_action("revise") == 1
    assert _recommended_index_from_action("redirect_upstream") == 2
    assert _recommended_index_from_action("abort") == 3
    assert _recommended_index_from_action("escalate_to_human") == 4
    assert _recommended_index_from_action("unknown") == 0     # fallback
    print("  ✓ recommended_action → option index 映射 OK (v0.5 5-option)")


# ─────────────────────────────────────────────────────────────────────────────
# v0.5: redirect_upstream
# ─────────────────────────────────────────────────────────────────────────────


def test_decision_package_render_with_redirect_upstream():
    """reviewer 推荐 redirect_upstream → option [3] 标 recommended + 显示
    具体上游节点名 + 显示 'Focused query for upstream' 而非 'Feedback for re-run'。
    """
    from shared.tools.library.decision_package import _render_decision_package
    text = _render_decision_package(
        source_node_type="hypothesis",
        producing_run_id="r_hyp",
        producing_summary="12 turns",
        artifact_ids_produced=["pre_registration__h1", "research_plan__h1"],
        curator_summary="+2 claims",
        review_critique_json={
            "verdict": "major_concerns",
            "confidence": 0.8,
            "strengths": ["criteria 量化"],
            "concerns": [{"severity": "critical",
                          "description": "baseline 选择反复闪烁，根因是 literature 没覆盖 X"}],
            "recommended_action": {
                "action": "redirect_upstream",
                "target_node": "literature",
                "feedback_to_next_run": "补充 X 这一组 baseline 在 Y 条件下的对比",
                "rationale": "hypothesis 已尽力；信息缺口在上游",
            },
        },
        review_failed_reason=None,
        offer=_offer_for_test("redirect_upstream", target="literature"),  # redirect_upstream → option [3]
        recommended_feedback="补充 X 这一组 baseline 在 Y 条件下的对比",
        recommended_target_node="literature",
    )
    # 5 个 option
    for i in (1, 2, 3, 4, 5):
        assert f"[{i}]" in text
    # [3] 推荐 marker + 具体目标节点名
    assert "[3] REDIRECT to upstream → 'literature'" in text
    assert "← recommended" in text
    # 文案区分 redirect vs revise
    assert "Focused query for upstream" in text
    assert "Feedback for re-run" not in text
    # 上游 target 出现在 "Recommended:" 行
    assert "Recommended: REDIRECT to upstream → 'literature'" in text
    print("  ✓ decision package 渲染 redirect_upstream 路径 OK")


@pytest.mark.asyncio
async def test_present_decision_package_redirect_upstream_metadata():
    """完整调 present_decision_package：reviewer 写 redirect_upstream → pause
    metadata 含 recommended_target_node + recommended_option_index=2。
    这是 orchestrator 决定如何 route 的关键数据。
    """
    import json as _json
    import pytest as _pytest
    import tempfile
    from pathlib import Path
    from core.state import State
    from core.tool_registry import execute as execute_tool
    from core.bootstrap import bootstrap as _bootstrap
    _bootstrap()
    with tempfile.TemporaryDirectory() as td:
        state = State.new(node_type="_orchestrator", base_dir=Path(td),
                            project_id="p_redirect")
        # 造一个 reviewer 输出 artifact
        critique = {
            "verdict": "major_concerns",
            "confidence": 0.8,
            "concerns": [],
            "strengths": [],
            "recommended_action": {
                "action": "redirect_upstream",
                "target_node": "literature",
                "feedback_to_next_run": "补 X 主题",
                "rationale": "信息缺口在上游",
            },
        }
        art = state.save_artifact(
            "review_critique", "test_critique",
            _json.dumps(critique),
            {"produced_by_node_type": "_reviewer"},
            provenance=_review_provenance(state),
        )
        state.hook_state["pending_post_node_flow"] = [{
            "producing_node": "hypothesis", "producing_run_id": "r_test",
            "review_state": "done", "review_critique_artifact_id": art["id"],
            "curator_state": "done", "decision_state": "pending"}]
        res = await execute_tool(
            "present_decision_package", state,
            source_node_type="hypothesis",
            producing_run_id="r_test",
            review_critique_artifact_id=art["id"],
            human_decision_reason="需要负责人确认本次研究取舍。",
        )
        assert res["status"] == "pause"
        pe = res["pause_event"]
        md = pe["metadata"]
        # An actual owned legacy choice preserves the reviewer's upstream
        # diagnosis. A service target is usable; no deleted flow qualification
        # silently converts the scientific recommendation into "revise".
        assert pe["recommended_choice_id"] == "redirect_upstream"
        assert md["recommended_action"] == "redirect_upstream"
        assert md["recommended_target_node"] == "literature"
        assert "补 X 主题" in md["recommended_feedback"]
        assert any("REDIRECT" in opt for opt in pe["options"])


# 2026-08-19：`test_run_node_hard_gates_producing_when_pending_decision` 随
# 「flow 没闭合不许起新 producing 节点」那道墙一起删除。它钉的是墙的拦截行为，
# 而墙防的窗口已经不存在（见 tests/test_orchestrator_never_holds_an_open_flow.py）。

@pytest.mark.asyncio
async def test_run_node_allows_reviewer_curator_with_pending_decision():
    """v0.5.1 hard gate 不卡 _reviewer / _curator —— 它们正是用来推进
    pending entry 的（review_state / curator_state 翻 done 靠它们）。"""
    import tempfile
    from pathlib import Path
    from core.state import State
    from core.tool_registry import execute as execute_tool
    from core.bootstrap import bootstrap as _bootstrap
    _bootstrap()
    with tempfile.TemporaryDirectory() as td:
        state = State.new(node_type="_orchestrator", base_dir=Path(td),
                            project_id="p_gate2")
        state.hook_state["_callable_nodes"] = ["*"]
        # 同样 pending decision，但调 _reviewer 应该 ok（只是会因为别的原因
        # 失败 —— 比如 _reviewer harness 不存在某依赖；我们只看不被 hard gate
        # 卡住，所以检查不是因为 hard gate 报错）
        state.hook_state["pending_post_node_flow"] = [{
            "producing_node": "literature",
            "producing_run_id": "r_lit_1",
            "artifact_ids": ["x"],
            "review_state": "pending",
            "curator_state": "pending",
            "decision_state": "pending",
        }]
        res = await execute_tool(
            "run_node", state,
            node_type="_reviewer", user_note="测试派发",
            node_inputs={"artifact_id": "x", "source_node_type": "literature",
                         "producer_run_id": "r_lit_1"},
        )
        # 不该是 hard gate error；可能是其它 error / 也可能 success
        if res.get("status") == "error":
            assert "present_decision_package" not in res.get("error", ""), (
                f"_reviewer 不该被 hard gate 卡：{res.get('error')}"
            )


@pytest.mark.asyncio
async def test_run_node_unblocked_after_decision_clears_entry():
    """decision_state=done 后 entry 应该出 pending list（其它 state 也都
    done），然后 hard gate 不再阻挡。"""
    import tempfile
    from pathlib import Path
    from core.state import State
    from core.tool_registry import execute as execute_tool
    from core.bootstrap import bootstrap as _bootstrap
    _bootstrap()
    with tempfile.TemporaryDirectory() as td:
        state = State.new(node_type="_orchestrator", base_dir=Path(td),
                            project_id="p_gate3")
        state.hook_state["_callable_nodes"] = ["*"]
        # 全 done → entry 应被 present_decision_package 清掉；模拟"已清"状态
        state.hook_state["pending_post_node_flow"] = []
        res = await execute_tool(
            "run_node", state,
            node_type="literature", user_note="测试派发",
            node_inputs={"research_question": "test"},
        )
        # 不该被 hard gate 卡；可能其它原因失败
        if res.get("status") == "error":
            assert "present_decision_package" not in res.get("error", ""), (
                f"pending 清空后 hard gate 不该卡：{res.get('error')}"
            )


@pytest.mark.asyncio
async def test_owned_redirect_infers_the_actual_unique_upstream_service():
    """A missing target uses the real unique dependency, preserving the diagnosis."""
    import json as _json
    import tempfile
    from pathlib import Path
    from core.state import State
    from core.tool_registry import execute as execute_tool
    from core.bootstrap import bootstrap as _bootstrap
    _bootstrap()
    with tempfile.TemporaryDirectory() as td:
        state = State.new(node_type="_orchestrator", base_dir=Path(td),
                            project_id="p_bad")
        critique = {
            "verdict": "major_concerns",
            "concerns": [], "strengths": [],
            "recommended_action": {
                "action": "redirect_upstream",
                # 故意漏 target_node
                "feedback_to_next_run": "fix it",
            },
        }
        art = state.save_artifact(
            "review_critique", "bad_critique", _json.dumps(critique),
            {"produced_by_node_type": "_reviewer"},
            provenance=_review_provenance(state),
        )
        state.hook_state["pending_post_node_flow"] = [{
            "producing_node": "hypothesis", "producing_run_id": "r_bad",
            "review_state": "done", "review_critique_artifact_id": art["id"],
            "curator_state": "done", "decision_state": "pending"}]
        res = await execute_tool(
            "present_decision_package", state,
            source_node_type="hypothesis",
            producing_run_id="r_bad",
            review_critique_artifact_id=art["id"],
            human_decision_reason="需要负责人确认本次研究取舍。",
        )
        md = res["pause_event"]["metadata"]
        # The current Analysis dependency graph has one upstream service.
        # Preserve the upstream diagnosis and the actual inferred destination.
        assert md["recommended_action"] == "redirect_upstream"
        assert md["recommended_target_node"] == "literature"


@pytest.mark.parametrize("review_state,decision_state", [
    (None, None), ("pending", "pending"), ("done", "pending"),
    ("done", "awaiting_human"), ("skipped", "pending"), ("failed", "pending"),
])
def test_current_turn_hooks_do_not_recreate_an_automatic_review_or_decision_chain(tmp_path, review_state, decision_state):
    import copy
    from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
    state = make_state(tmp_path)
    harness = load_harness("_orchestrator")
    if review_state is not None:
        state.hook_state["pending_post_node_flow"] = [{
            "producing_node": "writing", "producing_run_id": "old-writing-run",
            "artifact_ids": ["manuscript__draft"], "review_state": review_state,
            "review_critique_artifact_id": "review_critique__old" if review_state == "done" else None,
            "review_failed_reason": "Original reviewer timed out" if review_state == "failed" else None,
            "decision_state": decision_state,
        }]
    original = copy.deepcopy(state.hook_state.get("pending_post_node_flow"))
    ctx = HookContext(harness=harness, state=state, messages=[], turn=1)
    messages = asyncio.run(run_on_turn_start(list_hooks(harness.loop_hooks), ctx))
    text = "\n".join(message.content or "" for message in messages)
    assert "present_decision_package" not in text and "call _reviewer" not in text
    assert state.hook_state.get("pending_post_node_flow") == original


def test_an_unowned_legacy_decision_cannot_manufacture_a_new_approval_flow(tmp_path):
    from core.tool_registry import execute
    state = make_state(tmp_path)
    result = asyncio.run(execute("present_decision_package", state,
        source_node_type="writing", producing_run_id="unowned-run",
        human_decision_reason="An explanation does not establish actual decision ownership."))
    assert result["status"] == "error" and result["error_code"] == "legacy_decision_not_found"
    assert not state.hook_state.get("pending_post_node_flow")


def test_skip_post_node_review_default_false():
    for n in ("hypothesis", "experiment", "writing", "_curator", "_reviewer"):
        h = load_harness(n)
        assert h.skip_post_node_review is False, f"{n} 默认应为 False"
    print("  ✓ 所有节点默认 skip_post_node_review=False")


# ─────────────────────────────────────────────────────────────────────────────
# auto_approve toggle
# ─────────────────────────────────────────────────────────────────────────────

def test_auto_approve_toggle():
    from core import pause_driver
    pause_driver.set_auto_approve(False)
    assert pause_driver.AUTO_APPROVE_ENABLED is False
    pause_driver.set_auto_approve(True, countdown_sec=3)
    assert pause_driver.AUTO_APPROVE_ENABLED is True
    assert pause_driver.AUTO_APPROVE_COUNTDOWN_SEC == 3
    pause_driver.set_auto_approve(False)
    assert pause_driver.AUTO_APPROVE_ENABLED is False
    print("  ✓ auto_approve toggle 工作 (set_auto_approve + 全局变量)")




def _offer_for_test(action="proceed", *, review_failed=False, target=None):
    """渲染器的选项集来自 offer（一处声明），测试也走同一条路。"""
    from shared.tools.library.decision_package import (
        _NORMAL_ACTIONS, _REVIEW_FAILED_ACTIONS, build_decision_offer,
    )
    ids = list(_REVIEW_FAILED_ACTIONS if review_failed else _NORMAL_ACTIONS)
    return build_decision_offer(
        decision_id="r_test:ptest", source_node_type="hypothesis",
        action_ids=ids, recommended_action=action, redirect_target_node=target,
    )
