"""Exercise natural input boundaries, corrections and actual prompt delivery."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core import memory as M
from core.bootstrap import bootstrap
from core.directives_loader import load_directives_for_node
from core.memory_delivery import constitution_block
from core.research_intake import record_human_input
from core.state import State
from core.tool_registry import execute
from shared.tools.library.profile_tools import personal_inbox
from shared.tools.library.proposals import _kb_proposals_path


@pytest.fixture
def st(tmp_path, mem_worktree, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    bootstrap()
    s = State.new(
        "_orchestrator",
        tmp_path / "runs",
        project_id="project",
        session_id="s",
        project_worktree=mem_worktree,
    )
    s.actor_id = "alice"
    M.ensure_skeleton(s)
    return s


def say(st, message, **args):
    st.hook_state.setdefault("_user_utterances", []).append(message)
    if "retire" not in args:
        args.setdefault("derived_from", [message])
    return asyncio.run(execute("memory_write", st, section="law", **args))


@pytest.mark.parametrize(
    "utterance,quote,rule",
    [
        ("这次请用英文写标题", "用英文写标题", "此项目以后始终用英文"),
        ("请暂时先用英文写标题", "用英文写标题", "标题用英文"),
        ("本项目以后用英文写标题", "用英文写标题", "所有交付用英文"),
        ("Use English for the title this time only.", "Use English", "Always use English"),
        ("以后所有项目都在汇报前写结论", "汇报前写结论", "汇报前写结论"),
        ("本项目要求样本数写在均值旁", "要求样本数", "均值的样本数必须大于 500"),
        ("本项目标题用中文", "标题用中文", "标题必须用英文"),
        ("测量到样本均值为 9", "样本均值", "样本均值必须为 9"),
    ],
)
def test_restrict_scope_of_source_not_just_quote(st, utterance, quote, rule):
    res = say(st, utterance, derived_from=[quote], text=rule)
    assert res["status"] == "error"
    assert M.laws(st) == []


def test_real_intake_correction_replaces_one_current_rule(st):
    first = "本项目以后每次报告均值时，后面都要写有效样本数，固定标成「有效窗」。"
    old = "均值后报告有效样本数，标为「有效窗」"
    record_human_input(st, first)
    assert say(st, first, text=old)["created"]
    other = "本项目每张图都附图号"
    record_human_input(st, other)
    say(st, other, text=other)
    revision = M.law_digest(M.laws(st))
    change = "这个项目改一下，以后均值后面改用「纳入数」标注样本数。请更新原先的约定。"
    new = "均值后报告样本数，标为「纳入数」"
    record_human_input(st, change)
    assert say(st, change, text=new)["code"] == "replacement_target_required"
    assert say(st, change, text=new, replaces=other)["code"] == "ambiguous_law_target"
    res = say(st, change, text=new, replaces=old)
    assert res["replaced"]
    assert old not in constitution_block(st)
    assert {x.text for x in M.laws(st)} == {other, new}
    assert M.retire_law(st, other, expected=revision)["code"] == "stale_law"
    assert say(st, change, text=new, replaces=old)["code"] == "stale_law"
    later = "现在按约定报告均值"
    record_human_input(st, later)
    assert say(st, later, derived_from=[first], text=old)["code"] == "stale_user_source"
    assert {x.text for x in M.laws(st)} == {other, new}


def test_retire_targets_only_latest_explicit_request(st):
    first, second = "以后标题使用英文", "以后图表注明单位"
    say(st, first, text=first)
    say(st, second, text=second)
    for unrelated in [
        "保留原始数据，不要删除任何文件",
        "别撤销标题规则",
        "删除英文文件",
        "撤销图表单位规则",
        "照旧",
        "本轮取消标题规则",
    ]:
        assert say(st, unrelated, retire=first)["code"] == "only_user_can_retire_a_law"
    assert say(st, "撤销标题使用英文的规则", retire=first)["retired"] == 1
    assert [e.text for e in M.laws(st)] == [second]


def propose(st, scope, body, **kwargs):
    return asyncio.run(
        execute(
            "propose_profile_update",
            st,
            scope=scope,
            section="## 汇报方式",
            new_content=body,
            reasoning="proposal",
            **kwargs,
        )
    )


def approve(st, prop):
    return asyncio.run(
        execute(
            "resolve_proposal",
            st,
            proposal_id=prop["proposal_id"],
            decision="accepted",
            reasoning="owner",
        )
    )


def test_no_shared_draft_for_personal_preference(st):
    st.hook_state["_user_utterances"] = ["以后所有项目先写判断摘要"]
    item = propose(st, "user", "判断摘要")
    assert item["effective"] is False
    assert propose(st, "user", "判断摘要")["proposal_id"] == item["proposal_id"]
    assert propose(st, "project", "判断摘要")["error"] == "personal_review_required"
    assert approve(st, item)["error"] == "personal_review_required"
    assert not _kb_proposals_path(st).exists()
    previous = personal_inbox(st)
    assert len(previous.pending()) == 1
    replacement = propose(st, "user", "判断摘要第二版", supersedes=item["proposal_id"])
    assert [p["id"] for p in previous.pending()] == [replacement["proposal_id"]]
    st.actor_id = "bob"
    assert not personal_inbox(st).pending()
    listed = asyncio.run(execute("list_proposals", st, detail="full"))
    assert "判断摘要" not in json.dumps(listed, ensure_ascii=False)
    assert "判断摘要" not in (constitution_block(st) or "")


def test_project_directives_update_branch_with_exact_owner_approval(st):
    st.hook_state["_user_utterances"] = ["请记住本项目报告温度的单位"]
    prop = propose(st, "project", "温度以开尔文表示")
    assert approve(st, prop)["error"] == "explicit_owner_decision_required"
    st.hook_state["_user_utterances"].append("不要通过 " + prop["proposal_id"])
    assert approve(st, prop)["status"] == "error"
    st.hook_state["_user_utterances"].append("批准 " + prop["proposal_id"])
    assert approve(st, prop)["status"] == "success"
    assert "开尔文" in load_directives_for_node(st, "writing")["project"]
    read = asyncio.run(execute("read_profile", st, scope="project"))
    assert Path(read["project_root"]) == st.project_worktree
    assert "开尔文" in read["project_md"]
    assert not (st.project_root / "PROJECT.md").exists()


def test_new_law_invalidates_unreviewed_project_draft(st):
    prop = propose(st, "project", "均值后附有效窗")
    say(st, "本项目以后标注纳入数", text="标注纳入数")
    st.hook_state["_user_utterances"].append("接受 " + prop["proposal_id"])
    assert "stale_project_instructions" in approve(st, prop)["error"]
    assert not (st.project_worktree / "PROJECT.md").exists()
    replacement = propose(st, "project", "均值后附纳入数")
    listed = asyncio.run(execute("list_proposals", st, type_filter="project_update"))
    assert [p["id"] for p in listed["proposals"]] == [replacement["proposal_id"]]


def test_skill_write_examples_follow_the_current_contract(st):
    from core.memory_preferences import edit

    md = Path("shared/skills/persistent_directive_promotion/SKILL.md").read_text()
    assert "applies_to_node" not in md and "directives.md" not in md
    assert say(st, "本项目以后图题注明测量单位", text="图题注明测量单位")["created"]
    assert say(
        st, "本项目图题改为注明单位和量程", text="图题注明单位和量程", replaces="图题注明测量单位"
    )["replaced"]
    assert say(st, "撤销图题的单位和量程要求", retire="图题注明单位和量程")["retired"]
    edited = edit(
        "",
        dict(
            scope="project",
            operation="append",
            section="## 节点级指令",
            target_node="literature",
            new_content="Only literature sees this",
        ),
    )
    from core.directives_loader import extract_relevant_project_directives

    assert "Only literature" in extract_relevant_project_directives(edited, "literature")
    assert "Only literature" not in (extract_relevant_project_directives(edited, "analysis") or "")
