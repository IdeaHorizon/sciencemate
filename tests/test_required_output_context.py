"""交付提醒必须对应本次契约和节点实际提供的工具。"""
from __future__ import annotations

import pytest

from core.context_engine import _build_user_prompt
from core.harness import NodeHarness
from core.state import State


def _prompt(tmp_path, *, tools, workspace=False, inputs=None, **contract):
    state = State.new("writing", tmp_path / "runs", project_id=None)
    if workspace:
        state.project_worktree = tmp_path / "project"
    harness = NodeHarness(
        node_type="writing", system_prompt="", kb_query="_disable",
        tools=tools, **contract,
    )
    return _build_user_prompt(harness, state, inputs or {}), state


@pytest.mark.parametrize("workspace", [False, True])
def test_a_node_is_not_told_to_call_an_unavailable_save_artifact(tmp_path, workspace):
    prompt, state = _prompt(
        tmp_path, tools=["submit_manuscript"], workspace=workspace,
        required_outputs=["manuscript"],
    )

    assert "manuscript" in prompt
    assert "save_artifact" not in prompt
    assert "required_outputs_reminder" in state.hook_state["_ctx_manifest_user"]
    if workspace:
        assert "工作目录" in prompt
        assert "工作区有改动不等于任务已经完成" in prompt


def test_legacy_artifact_delivery_still_explains_the_available_registration_tool(tmp_path):
    prompt, _ = _prompt(
        tmp_path, tools=["save_artifact"], required_outputs=["survey_report"],
    )

    assert "`save_artifact`" in prompt
    assert "`artifact_type`" in prompt
    assert "survey_report" in prompt
    assert "可选结构化形式" in prompt
    assert "只读查询或自然语言答复不必为结束制造artifact记录" in prompt
    assert "结束前用对应的" not in prompt


def test_workspace_delivery_does_not_redefine_all_files_as_artifact_records(tmp_path):
    prompt, _ = _prompt(
        tmp_path, tools=["save_artifact"], workspace=True,
        required_outputs=["manuscript"],
    )

    assert "工作目录" in prompt
    assert "需要登记结构化产物时可用 `save_artifact`" in prompt
    assert "结束前用对应的" not in prompt


def test_a_mode_without_required_artifacts_has_no_default_delivery_reminder(tmp_path):
    prompt, state = _prompt(
        tmp_path, tools=["save_artifact"], inputs={"mode": "lookup"},
        required_outputs=["survey_report"], required_outputs_by_mode={"lookup": []},
    )

    assert "survey_report" not in prompt
    assert "required_outputs_reminder" not in state.hook_state["_ctx_manifest_user"]


def test_mode_and_artifact_type_alias_use_the_same_contract_as_completion(tmp_path):
    prompt, _ = _prompt(
        tmp_path, tools=["save_artifact"], inputs={"mode": "check"},
        required_output_artifact_types=["manuscript"],
        required_outputs_by_mode={"check": ["review_critique"]},
    )

    assert "review_critique" in prompt
    assert "manuscript" not in prompt

    default, _ = _prompt(
        tmp_path / "default", tools=["save_artifact"],
        required_output_artifact_types=["manuscript"],
    )
    assert "manuscript" in default
