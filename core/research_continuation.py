"""Scientific ownership policy for the common native session driver.

Scheduling, permissions, child waits, retries and Stop remain in the common
driver. A research owner does not inherit the old departmental approval DAG.
Observed output/check facts are returned to that same owner before accepting a
previously uninformed completion declaration. They are not a scientific veto.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4


def is_direct_research_owner(state) -> bool:
    return (getattr(state, "node_type", None) == "research"
            and bool(getattr(state, "is_conversational_owner", False)))


def begin_user_request(state, text):
    """Bind one opportunity to act to a real request on a populated project."""
    if not is_direct_research_owner(state):
        return
    state.hook_state.pop("research_intake_retry", None)
    if not text.strip() or not getattr(state, "project_worktree", None):
        return
    root = Path(state.project_worktree).resolve()
    for folder in ("sources", "data", "paper/manuscript"):
        directory = root / folder
        if not directory.resolve().is_relative_to(root):
            continue
        if any(not p.name.startswith(".") and p.is_file() and p.resolve().is_relative_to(root)
               for p in directory.rglob("*")):
            state.hook_state["research_intake_retry"] = {
                "owner": state.run_id, "token": uuid4().hex,
                "request_sha256": hashlib.sha256(text.encode()).hexdigest()}
            break


def pending_intake_retry(state):
    intake = state.hook_state.get("research_intake_retry") or {}
    if not is_direct_research_owner(state) or intake.get("owner") != state.run_id or intake.get("consumed"):
        return ""
    return (f"[research_intake_retry:{intake['token']}]\n"
            "This is the same user's request. There is project material, but no actual research "
            "operation has been observed yet. If your last answer only announced an action the "
            "user requested, take that action now using the original material. If you already "
            "answered, are awaiting clarification, or were given no research question, finish "
            "with the appropriate status. Do not choose a topic or expand the user's scope.")


def observe_calculation(state, author_source, executed_source, cwd, stdout, stderr):
    """A real local execution starts work even when it only returns stdout."""
    from shared.lib.private_files import write_private_bytes
    raw = executed_source.encode()
    script_hash = hashlib.sha256(raw).hexdigest()
    identity = {"owner_run_id": state.run_id, "cwd": str(cwd),
                "author_source_sha256": hashlib.sha256(author_source.encode()).hexdigest(),
                "executed_source_sha256": script_hash,
                "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
                "stderr_sha256": hashlib.sha256(stderr).hexdigest()}
    identity["execution_digest"] = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    path = Path(state.root) / "calculation_sources" / (script_hash + ".py")
    try:
        if not path.exists():
            write_private_bytes(path, raw, overwrite=False)
        if hashlib.sha256(path.read_bytes()).hexdigest() == script_hash:
            identity["executed_source"] = str(path)
    except OSError:
        pass  # Failure to retain a private source does not undo an observed execution.
    state.hook_state["last_local_calculation"] = identity
    state.append_transcript("research_calculation_observed", **identity)
    return identity


def has_actual_owner_work(state) -> bool:
    if not is_direct_research_owner(state):
        return False
    calculation = state.hook_state.get("last_local_calculation") or {}
    if calculation.get("owner_run_id") == state.run_id and calculation.get("execution_digest"):
        return True
    if state.hook_state.get("workspace_activity_fingerprint"):
        return True
    # A failed file-change observer is unknown, not proof of no research.
    # End observations can still identify the actual source/draft independently.
    facts = state.hook_state.get("research_completion_observation") or {}
    return (facts.get("owner_run_id") == state.run_id
            and bool((facts.get("delivery") or {}).get("available_files")))


def completion_feedback(state) -> str:
    """Offer each distinct native end observation once, never invent a verdict.

    Only the end hook's in-memory observation is consumed. A project file that
    happens to be named research_completion_observation.json is not a credential.
    No manuscript/check observations means no extra turn for an analysis-only task.
    """
    facts = state.hook_state.get("research_completion_observation")
    if not isinstance(facts, dict) or facts.get("owner_run_id") != state.run_id:
        return ""
    delivery = facts.get("delivery") or {}
    if not (delivery.get("available_files") or facts.get("issue_states")
            or facts.get("needs_reassessment") or facts.get("uninterpreted_work")):
        return ""
    serialized = json.dumps(facts, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    if state.hook_state.get("research_completion_feedback_consumed") == digest:
        return ""
    if state.hook_state.get("research_completion_feedback_pending") != digest:
        state.hook_state["research_completion_feedback_pending"] = digest
        state.append_transcript("research_completion_feedback_offered", observation_sha256=digest,
                                scientific_approval_implied=False)
    return (f"\n[research_completion_observation:{digest}]\n"
            "刚结束的一轮产生了以下原生观测；这些事实在你的上一条完成声明之后汇总。"
            "请核对它们与用户的实际任务是否一致，推进仍有价值且获授权的未尽工作。"
            "缺少检查是未核验，审读意见是可反驳的判断；都不自动要求实验或重复审读。"
            "可以完成的检查请完成；预算或服务不允许时交付真实稿件并明确剩余工作。"
            "若原始目标确已完成，可直接再次声明 complete，即使仍有已披露的限制。"
            "相同观测只反馈一次，不要求填表、同意 reviewer 或获得批准。\n" + serialized)


def consume_feedback(state, messages) -> None:
    """Only an actual native model response can consume an observation.

    next_action may run repeatedly before any prompt reaches the model (an
    interjection can wake a pending delay). Merely scheduling it is not delivery.
    The response hook acknowledges before later tool work or compaction can
    remove the original continuation prompt. Scheduling alone is not delivery.
    """
    intake = state.hook_state.get("research_intake_retry") or {}
    if intake.get("owner") == state.run_id and not intake.get("consumed"):
        marker = f"[research_intake_retry:{intake['token']}]"
        if any(marker in (getattr(m, "content", None) or "") for m in messages):
            intake["consumed"] = True
            state.append_transcript("research_intake_retry_consumed", request_sha256=intake["request_sha256"])
    digest = state.hook_state.get("research_completion_feedback_pending")
    if not digest:
        return
    marker = f"[research_completion_observation:{digest}]"
    if any(marker in (getattr(m, "content", None) or "") for m in messages):
        state.hook_state["research_completion_feedback_consumed"] = digest


def status_instruction() -> str:
    return ("按用户指定的交付形式判断这项请求是否完成。若只要求在聊天中答复，给出答复即可。"
            "每轮最终回复末尾单列 CONTINUOUS_STATUS: complete、continue 或 blocked。"
            "只有原始请求仍有可执行工作才选 continue；等待子任务可附 check_in=秒。")


def instructions(*, missing_status=False) -> str:
    if missing_status:
        return ("上一条答复缺少持续运行状态。对照用户的原始请求和已经给出的答复，"
                "保留有用的答复并标明状态。已完成时直接结束；若仍有明确承诺的工作，继续履行。"
                + status_instruction())
    return ("""继续当前用户请求。选择能解决重要不确定性的阅读、分析、推导、计算或专家复核。
批评可凭现有证据修正或反驳，补充研究应回答尚待解决的问题并符合用户授权。
用户要求稿件时，按证据更新全文和图表，核对实际 PDF，交付同版源码与成稿，并披露未完成的核查。
没有固定的部门顺序或 reviewer→curator→decision 审批链。沿用当前风险类别、资源和外部操作授权。
""" + status_instruction())
