"""A handoff preserves prior work and its limits, without granting new authority."""

from __future__ import annotations

import io
import json
import shutil

import pytest

from core import materials, memory
from core.context_engine import _build_system_prompt
from core.context_lifecycle import _current_snapshots, _refresh_derived_state
from core.conversation_store import restore_snapshot, state_snapshot
from core.ledger import workspace_store, write_record
from core.llm import LLMMessage, framework_notice, framework_notice_body, is_framework_notice
from core.loader import load_harness
from core.loop_hooks import HookContext, get_loop_hook, run_on_turn_start
from core.loop_hooks_builtin import ORIENTATION_PREFIX, current_situation_notice
from core.research_intake import record_human_input, session_human_requests
from core.state import State
from core.workspace_runtime import refresh_context


def _chat(tmp_path, root, session="one"):
    return State.new(
        "_orchestrator",
        tmp_path / "runs",
        project_id="p",
        session_id=session,
        project_worktree=root,
    )


def _upload(root, name="sample.csv", data=b"a,b\n1,2\n"):
    return materials.place(root, name, io.BytesIO(data), uploaded_by="researcher")[0]


async def _turn(state, messages, *names, turn=1):
    harness = load_harness("_orchestrator")
    hooks = [get_loop_hook(name) for name in harness.loop_hooks if name in names]
    assert len(hooks) == len(names)
    notices = await run_on_turn_start(hooks, HookContext(harness, state, messages, turn))
    assert all(is_framework_notice(m) for m in notices)
    messages.extend(notices)
    return "\n".join(framework_notice_body(m) for m in notices)


@pytest.mark.asyncio
async def test_material_history_is_scoped_and_is_not_a_read_receipt(tmp_path, mem_worktree):
    root = mem_worktree
    original = _upload(root)
    state = _chat(tmp_path, root)
    messages = [LLMMessage(role="user", content="继续，只读核对")]
    first = await _turn(state, messages, "user_files")
    assert "新增" not in first and "还没有上次清单" in first
    assert str(original.absolute_path) in first and "未核对文件内容" in first
    assert not await _turn(state, messages, "user_files", turn=2)
    saved = json.loads(json.dumps(state_snapshot(state)))

    # Simulate a different Git revision at the same path, without mutating
    # an uploaded pool object. Normal uploads reject such in-place replacement.
    original.absolute_path.unlink()
    (root / original.ref_path).unlink()
    changed = _upload(root, data=b"a,b\n1,3\n")
    _upload(root, "second.csv")
    resumed = _chat(tmp_path, root)
    restore_snapshot(resumed, saved)
    delta = await _turn(resumed, messages, "user_files")
    assert (
        "同路径登记摘要变化" in delta
        and original.sha256[:12] in delta
        and changed.sha256[:12] in delta
    )
    assert "新增路径" in delta and "second.csv" in delta
    assert len(messages) == 2 and "material_change" in _current_snapshots(messages)
    assert not await _turn(resumed, messages, "user_files", turn=2)
    assert not await _turn(resumed, messages, "user_files")
    assert not _current_snapshots(messages)  # no stale delta in the next request

    shutil.copytree(root, tmp_path / "other")
    for other in (_chat(tmp_path, root, "two"), _chat(tmp_path, tmp_path / "other")):
        restore_snapshot(other, saved)
        cold = await _turn(other, [], "user_files")
        assert "还没有上次清单" in cold and "新增" not in cold and "原摘要" not in cold


@pytest.mark.asyncio
async def test_plain_progress_question_after_reopening_preserves_scope(tmp_path, mem_worktree):
    original = _chat(tmp_path, mem_worktree)
    original.project_root = tmp_path / "project"
    record_human_input(original, "按共同实测日比较，先算晴天")
    _upload(mem_worktree, "sun.csv")
    messages = []
    await _turn(original, messages, "user_files")
    write_record(
        mem_worktree,
        artifact_type="research_state",
        name="research_state",
        directory="plan",
        produced_by_node_type="analysis",
        produced_by_run_id="sun-only",
        content="晴天配对结果",
        metadata={
            "change_reason": "sun.csv 六个配对日均差为 2 ℃",
            "gaps": ["尚不能外推到阴天"],
            "next_steps": ["补齐数据后重算"],
        },
    )
    saved = json.loads(json.dumps(state_snapshot(original)))
    _upload(mem_worktree, "cloud.csv", b"a,b\n3,4\n")
    resumed = _chat(tmp_path, mem_worktree)
    resumed.project_root = original.project_root
    restore_snapshot(resumed, saved)

    async def ask(question):
        record_human_input(resumed, question)
        messages.append(LLMMessage(role="user", content=question))
        refresh_context(resumed, messages)
        await _turn(resumed, messages, "user_files", "situation_router")
        notices = _current_snapshots(messages)
        situation = framework_notice_body(notices["research_situation"])
        assert question in situation and "尚不能外推到阴天" in situation
        assert "sun.csv 六个配对日均差为 2 ℃" in situation
        assert "补齐数据后重算" in situation and "非授权" in situation
        assert session_human_requests(resumed)[-1]["text"] == question
        return notices

    status = await ask("现在做到哪了？先别重算")
    change = framework_notice_body(status["material_change"])
    assert "新增路径" in change and "cloud.csv" in change and "sun.csv" not in change
    assert "未核对文件内容" in change
    assert "material_change" not in await ask("刚才说的限制是什么意思？")


@pytest.mark.asyncio
async def test_known_empty_legacy_and_missing_bytes_are_distinct(tmp_path, mem_worktree):
    state = _chat(tmp_path, mem_worktree)
    messages = []
    assert not await _turn(state, messages, "user_files")
    sample = _upload(mem_worktree)
    assert "新增路径" in await _turn(state, messages, "user_files")
    state.hook_state["_user_files_fingerprint"] = [[sample.name, sample.sha256]]
    assert not await _turn(state, messages, "user_files")
    sample.absolute_path.unlink()
    missing = await _turn(state, messages, "user_files")
    assert "字节不在本工作区" in missing and "新增" not in missing and "池里找不到" not in missing
    assert "1 份原件在本工作区不可见" in current_situation_notice(state)[1]
    _upload(mem_worktree)
    assert "恢复可见" in await _turn(state, messages, "user_files")
    (mem_worktree / sample.ref_path).unlink()
    removed = await _turn(state, messages, "user_files")
    assert "清单未见" in removed and sample.path in removed and sample.absolute_path.exists()


@pytest.mark.asyncio
async def test_midturn_changes_refresh_counts_and_incomplete_list_does_not_advance_baseline(
    tmp_path, mem_worktree
):
    state = _chat(tmp_path, mem_worktree)
    messages = []
    refresh_context(state, messages)
    names = ("user_files", "situation_router")
    sample = _upload(mem_worktree)
    assert "用户交来 1 份" in await _turn(state, messages, *names)
    pointer = mem_worktree / sample.ref_path
    receipt = pointer.read_bytes()
    pointer.write_text("incomplete")
    unknown = await _turn(state, messages, *names, turn=2)
    assert "登记情况未知" in unknown and "清单未见" not in unknown
    assert "material_observation" not in _current_snapshots(messages)
    pointer.write_bytes(receipt)
    restored = await _turn(state, messages, *names, turn=3)
    assert "上次有效观察一致" in restored and "新增" not in restored
    _upload(mem_worktree, "paired.csv")
    changed = await _turn(state, messages, *names, turn=4)
    assert "用户交来 2 份" in changed and "新增路径" in changed and "paired.csv" in changed
    assert not await _turn(state, messages, *names, turn=5)
    assert len([m for m in messages if m.context_slot == "research_situation"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placeholder",
    [
        "- 确定这个项目可以衡量的研究目标。",
        "- Set the project's measurable research goals.",
        "- Establish the Project's measurable research goals.",
    ],
)
async def test_real_sections_once_and_legacy_notes_survive_old_snapshot(
    tmp_path, mem_worktree, placeholder
):
    state = _chat(tmp_path, mem_worktree)
    path = mem_worktree / "MEMORY.md"
    path.write_text(
        f"# Project memory\n## Goals\n{placeholder}\n<!-- bogus -->\n- D01 earlier sample\n"
    )
    memory.write_section(state, "goal", "Estimate the city effect")
    memory.write_section(state, "narrative", "Only paired stations were used")
    memory.append_law(state, text="Always retain the denominator", derived_from=["denominator"])
    before = path.read_bytes()
    harness = load_harness("_orchestrator")
    messages = [
        LLMMessage(role="system", content=_build_system_prompt(harness, state)),
        framework_notice(ORIENTATION_PREFIX + " MEMORY.md 头部 " + placeholder),
    ]
    state.hook_state["_project_orientation_shown"] = True
    refresh_context(state, messages)
    await _turn(state, messages, "project_orientation")
    assert not await _turn(state, messages, "project_orientation")
    for view in (messages, _refresh_derived_state(state, messages, 2, harness=harness)):
        text = "\n".join(m.content for m in view)
        assert placeholder not in text and "bogus" not in text
        for phrase in (
            "D01 earlier sample",
            "Estimate the city effect",
            "Only paired stations were used",
            "Always retain the denominator",
        ):
            assert text.count(phrase) == 1
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_resume_without_analysis_keeps_commitments_and_original_inputs_after_compaction(
    tmp_path, mem_worktree
):
    state = _chat(tmp_path, mem_worktree)
    state.project_root = tmp_path / "project"
    record_human_input(state, "继续，只检查新增观测，不要改稿")
    _upload(mem_worktree)
    plan = write_record(
        mem_worktree,
        artifact_type="pre_registration",
        name="p",
        directory="plan",
        produced_by_node_type="analysis",
        produced_by_run_id="prior-plan",
        metadata={},
        content="""## Research Questions
### Q1: Compare paired stations
```yaml
- metric: divergence
  comparison: "<"
  threshold: 0.10
- id: PAIRS
  statement: "report paired sample size"
```
""",
    )
    workspace_store(mem_worktree).freeze(
        plan["id"], metadata_patch={}, by_node="analysis", by_run="prior-plan"
    )
    write_record(
        mem_worktree,
        artifact_type="experiment_log",
        name="early",
        directory="experiment",
        produced_by_node_type="experiment",
        produced_by_run_id="prior-measurement",
        content="Estimated from comparable pairs",
        metadata={
            "measured_metrics": {
                "divergence": {
                    "status": "estimated",
                    "basis": "matched towns",
                    "degraded_reason": "missing rows",
                }
            }
        },
    )
    messages = []
    refresh_context(state, messages)
    opening = await _turn(state, messages, "situation_router", "user_files")
    compacted = _refresh_derived_state(state, messages, 3, harness=load_harness("_orchestrator"))
    snapshots = _current_snapshots(compacted)
    for text in (opening, framework_notice_body(snapshots["research_situation"])):
        assert "尚无已登记的 research_state" in text and "不要改稿" in text
        assert "用户交来 1 份文件" in text and "experiment_log × 1" in text
        assert "1/2" in text and "定性降级" in text and "report paired sample size" in text
    assert "sample.csv" in snapshots["material_observation"].content
    assert "prior-measurement" in snapshots["current_research_state"].content


@pytest.mark.asyncio
async def test_large_analysis_keeps_pinned_reason_and_bounded_next_step(tmp_path, mem_worktree):
    state = _chat(tmp_path, mem_worktree, "new-chat")
    write_record(
        mem_worktree,
        artifact_type="survey_report",
        name="sources",
        directory="literature",
        produced_by_node_type="literature",
        produced_by_run_id="search",
        metadata={},
        content="Paper index",
    )
    write_record(
        mem_worktree,
        artifact_type="research_state",
        name="research_state",
        directory="plan",
        produced_by_node_type="analysis",
        produced_by_run_id="old-analysis",
        content="Appendix" * 2000,
        metadata={
            "verdict": "continue",
            "change_reason": "Exposure window corrected",
            "gaps": ["Missing denominators"],
            "next_steps": ["Check cohort B"],
            "scientific_assessment_refs": [{"artifact_id": "analysis_report__fit", "version": 7}],
            "hypotheses": [
                {"id": "H1", "status": "inconclusive", "evidence": ["survey_report__sources"]}
            ],
        },
    )
    messages = []
    refresh_context(state, messages)
    assert "survey_report__sources" in messages[0].content and "Appendix" not in messages[0].content
    assert "content_sha256" in messages[0].content
    opening = await _turn(state, messages, "situation_router")
    compacted = _refresh_derived_state(state, messages, 4, harness=load_harness("_orchestrator"))
    for text in (opening, _current_snapshots(compacted)["research_situation"].content):
        assert "Exposure window corrected" in text and "Missing denominators" in text
        assert "Check cohort B" in text and "非授权" in text
        assert "old-analysis" in text and "survey_report__sources" in text
        assert "analysis_report__fit" in text and '"version": 7' in text
