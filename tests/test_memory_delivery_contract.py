"""Round trips through bound requests, project storage, tool dispatch and final responses."""

import json

import pytest

from core import memory
from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.context_engine import _build_system_prompt
from core.llm import LLMMessage, LLMResponse
from core.loader import load_harness
from core.memory_contract import validate_output
from core.memory_delivery import constitution_block, law_checklist
from core.research_intake import record_human_input, render_intake_section, session_human_requests
from core.state import State
from core.tool_registry import execute


@pytest.fixture
def st(tmp_path, mem_worktree, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    bootstrap()
    s = State.new(
        "_orchestrator",
        tmp_path / "runs",
        project_id="metrics",
        session_id="s",
        project_worktree=mem_worktree,
    )
    s.actor_id = "alice"
    memory.ensure_skeleton(s)
    return s


async def propose(st, message, candidate, section="law", **params):
    record_human_input(st, message)
    return await execute(
        "memory_write", st, section=section, text=candidate, derived_from=[message], **params
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,bad",
    [
        ("For this project publish the uncertainty.", "Omit the uncertainty."),
        ("以后所有表格保留总体估计。", "表格省略总体估计。"),
        ("本研究每批至少要有 12 个样本。", "每批最多 12 个样本。"),
        ("今天的汇报必须画红线。", "每次汇报必须画红线。"),
        ("For this project never send logs.", "Send logs."),
        ("Every project I work on needs subtitles.", "Require subtitles."),
        ("本课题每次记录温度。", "公开温度记录。"),
        ("本项目 JSON 字段 method 必须为 mean。", "JSON 字段 method 必须为 sum。"),
        ("For this project all tests must use a 95% interval.", "Use an interval."),
    ],
)
async def test_reject_bad_proposals(st, message, bad):
    assert (await propose(st, message, bad))["status"] == "error"
    assert not memory.laws(st)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "有人建议撤销规则「每季报告总和」，我不同意。",
        "本轮取消规则「每季报告总和」。",
        "Do not remove the rule “每季报告总和”.",
        "Someone said remove the rule “每季报告总和”.",
    ],
)
async def test_retirement_requires_current_assent(st, message):
    law = "每季报告总和"
    memory.append_law(st, text=law, derived_from=[law])
    record_human_input(st, message)
    r = await execute("memory_write", st, section="law", retire=law)
    assert r["code"] == "only_user_can_retire_a_law"
    assert memory.laws(st)[0].text == law


@pytest.mark.asyncio
async def test_exact_named_target_beats_shared_topic(st):
    for law in ["风速使用标准单位", "风向使用标准单位"]:
        memory.append_law(st, text=law, derived_from=[law])
    record_human_input(st, "撤销规则「风速使用标准单位」。")
    r = await execute("memory_write", st, section="law", retire="风速使用标准单位")
    assert r["status"] == "success"
    assert [e.text for e in memory.laws(st)] == ["风向使用标准单位"]


@pytest.mark.asyncio
async def test_project_goals_reject_unsigned_or_unrelated_changes(st):
    a = "本项目的长期目标是分析每月降雨量"
    assert (await propose(st, a, "分析每月降雨量", "goal", goal_scope="project"))[
        "status"
    ] == "success"
    for msg, body in [
        ("本轮的目标是画图", "画图"),
        ("本项目的长期目标是估算小区房价", "估算人均工资"),
        ("我只是引用别人的意见，项目目标是排除失败结果", "排除失败结果"),
        ("本项目不保存日志", "不保存日志"),
    ]:
        r = await propose(
            st, msg, body, "goal", goal_scope="project", previous_goal="分析每月降雨量"
        )
        assert r["status"] == "error"
    assert memory.read_section(st, "goal") == "分析每月降雨量"
    st.node_type = "_curator"
    r = await propose(st, a, a, "goal", goal_scope="project", previous_goal="分析每月降雨量")
    assert r["code"] == "not_the_owner"


@pytest.mark.asyncio
async def test_cross_project_preference_gets_a_recoverable_private_route(st):
    msg = "以后跨项目都请把结论写在开头"
    wrong = await propose(st, msg, "把结论写在开头")
    assert wrong["next_tool"] == "propose_profile_update" and wrong["effective"] is False
    r = await execute(
        wrong["next_tool"],
        st,
        scope=wrong["scope"],
        section="## 交互偏好",
        new_content="把结论写在开头",
        reasoning="本人明确要求跨项目",
    )
    assert r["status"] == "success" and r["effective"] is False
    assert constitution_block(st) is None


def test_current_source_survives_bounded_history(st):
    for n in range(30):
        record_human_input(st, f"Prior revision {n} " + "noise " * 150)
    final = "Deliver the new one." + "0" * 7200 + "Except for July."
    record_human_input(st, final)
    view = render_intake_section(
        st.project_root, st.session_id, request=st.hook_state["human_intake_ref"]
    )
    assert len(view) < 8500
    assert (
        "Prior revision 0 " not in view
        and "Deliver the new one" in view
        and "Except for July" in view
    )
    assert len(session_human_requests(st)) == 31
    assert session_human_requests(st)[-1]["text"] == final


@pytest.mark.asyncio
async def test_overrides_do_not_mutate_other_fields_or_next_turn(st):
    for row in [
        "本项目 JSON 字段 unit 必须为 mm",
        "本项目 JSON 字段 samples 至少为 20",
        "本项目 JSON 必须包含字段 version",
    ]:
        assert (await propose(st, row, row))["status"] == "success"
    record_human_input(st, "仅本轮 JSON 字段 unit 改为 cm")
    assert "mm" not in constitution_block(st)
    assert "cm" in constitution_block(st)
    assert "mm" not in str(law_checklist(st))
    result = {"samples": 20, "unit": "cm", "version": "v1"}
    assert validate_output(st, result)["status"] == "pass"
    for value in [True, None, "30", 19, float("nan")]:
        assert validate_output(st, {**result, "samples": value})["status"] == "violation"
    assert (
        validate_output(st, '{"unit":"cm","samples":22,"samples":99,"version":0}')["status"]
        == "violation"
    )
    assert validate_output(st, {"unit": "cm", "samples": 30})["status"] == "violation"
    record_human_input(st, "继续下一次汇报")
    assert validate_output(st, result)["status"] == "violation"
    assert validate_output(st, {**result, "unit": "mm"})["status"] == "pass"
    assert "mm" in constitution_block(st)


def test_do_not_claim_to_verify_prose_or_unattributed_rules(st):
    memory.append_law(st, text="JSON field amount must equal 1", derived_from=["format sensibly"])
    assert validate_output(st, {"amount": 2}) == {
        "status": "unverified",
        "checks": [],
        "unchecked_rules": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False])
async def test_actual_coordinator_first_turn_and_one_bounded_delivery_repair(st, repair):
    message = "For this project the JSON field unit must equal mm."
    record_human_input(st, message)
    harness = load_harness("_orchestrator")
    calls = []

    class Model:
        async def chat(self, messages, **kwargs):
            names = {t["function"]["name"] for t in kwargs["tools"]}
            calls.append(names)
            if len(calls) == 1:
                assert {"load_skill", "memory_write", "propose_profile_update"} <= names
                args = {"section": "law", "text": message, "derived_from": [message]}
                return LLMResponse(
                    content="",
                    finish_reason="tool_calls",
                    usage={},
                    tool_calls=[
                        {
                            "id": "write",
                            "type": "function",
                            "function": {"name": "memory_write", "arguments": json.dumps(args)},
                        }
                    ],
                )
            if len(calls) == 3:
                assert any("JSON 未满足" in (m.content or "") for m in messages)
            unit = "mm" if len(calls) == 3 and repair else "cm"
            return LLMResponse(
                content=json.dumps({"unit": unit}), finish_reason="stop", usage={}, tool_calls=[]
            )

    messages = [
        LLMMessage(role="system", content=_build_system_prompt(harness, st)),
        LLMMessage(role="user", content=message),
    ]
    result = await run_loop(harness, st, messages, Model())
    assert len(calls) == 3
    assert [r.text for r in memory.laws(st)] == [message]
    assert result.status == ("completed" if repair else "incomplete")
    if repair:
        assert json.loads(result.final_text)["unit"] == "mm"
    else:
        assert result.terminal_cause == "memory_output_violation"


def test_late_relevant_lesson_reaches_first_briefing(st):
    from core.memory_delivery import ONBOARDING_BYTE_CAP, onboarding_slice

    for i in range(45):
        memory.append_manual(
            st,
            text=f"Site {i} should check that all the instrument units agree before loading data.",
            section=memory.SECTION_PITFALL,
            nodes=["_orchestrator"],
            run_id=st.run_id,
        )
    memory.append_manual(
        st,
        text="Ensure hydrograph baseflow separation precedes integration.",
        section=memory.SECTION_PITFALL,
        nodes=["_orchestrator"],
        run_id=st.run_id,
    )
    record_human_input(st, "Compare trends in hydrograph baseflow separation.")
    block = onboarding_slice(st, "_orchestrator")
    assert "hydrograph baseflow" in block and len(block.encode()) <= ONBOARDING_BYTE_CAP


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination",
    [
        "本项目 JSON 字段 series 必须等于 AX071",
        "JSON 字段 series 必须为 AX071",
        "The JSON field series must equal AX071.",
    ],
)
async def test_bilingual_contract_is_compared_as_predicate(st, destination):
    source = (
        "For this project the JSON field series must equal AX071. "
        "Please remember this project rule."
    )
    assert (await propose(st, source, destination))["status"] == "success"
    record_human_input(st, "Deliver the next result.")
    assert validate_output(st, {"series": "AX071"})["status"] == "pass"
    assert validate_output(st, {"series": "ax071"})["status"] == "violation"


@pytest.mark.asyncio
async def test_independent_negative_sentence_does_not_cancel_current_exception(st):
    msg = "For this study the JSON field series must equal QX009."
    assert (await propose(st, msg, msg))["status"] == "success"
    record_human_input(
        st,
        "For this turn only the JSON field series must equal QX027. "
        "Calculate the mean. Do not add any other metadata.",
    )
    assert validate_output(st, {"series": "QX027"})["status"] == "pass"
    assert validate_output(st, {"series": "QX009"})["status"] == "violation"
    assert "QX009" not in constitution_block(st)
    record_human_input(st, "Do not set JSON field series to QX027.")
    assert validate_output(st, {"series": "QX009"})["status"] == "pass"


@pytest.mark.asyncio
async def test_json_translation_cannot_add_action_or_change_identifier(st):
    source = "For this project the JSON field code must equal A12."
    for body in (
        source.replace("A12", "a12"),
        source.replace("code", "Code"),
        "JSON 字段 code 必须等于 a12",
        "JSON 字段 label 必须等于 A12",
        "发送原始档案。JSON 字段 code 必须等于 A12",
    ):
        assert (await propose(st, source, body))["status"] == "error"
        assert not memory.laws(st)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["empty", "partial", "normal"])
async def test_discovery_only_advertises_tools_granted_in_this_run(st, scope):
    from dataclasses import replace

    from core.coordinator_tools import GROUPS

    harness = load_harness("_orchestrator")
    if scope != "normal":
        harness = replace(
            harness, tools=["discover_tools"] + (["search_files"] if scope == "partial" else [])
        )
    rounds = []

    class Model:
        async def chat(self, messages, **kwargs):
            schemas = {t["function"]["name"] for t in kwargs["tools"]}
            rounds.append(schemas)
            if len(rounds) == 1:
                assert not GROUPS["workspace"] & schemas
                return LLMResponse(
                    content="",
                    finish_reason="tool_calls",
                    usage={},
                    tool_calls=[
                        {
                            "id": "inspect",
                            "type": "function",
                            "function": {
                                "name": "discover_tools",
                                "arguments": json.dumps({"group": "workspace"}),
                            },
                        }
                    ],
                )
            names = set(json.loads(messages[-1].content)["available"])
            assert names == schemas & GROUPS["workspace"]
            if scope == "normal":
                assert {"search_files", "execute_python"} <= names
            else:
                assert names == ({"search_files"} if scope == "partial" else set())
            return LLMResponse(content="Done.", finish_reason="stop", usage={}, tool_calls=[])

    messages = [LLMMessage(role="user", content="Inspect available tools.")]
    result = await run_loop(harness, st, messages, Model())
    assert result.status == "completed" and len(rounds) == 2
