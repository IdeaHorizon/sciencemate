"""compose_review_critique —— review_critique 的增量拼装落盘（#184/#202 建议 5）。

## 为什么需要它（实测背景，qinp 2026-07-26/28 两轮 E2E）

review_critique 此前只有一条落盘路径：把整份 critique JSON（实测 6-8KB）塞进
save_artifact 的单个 `content` 参数。弱端点（glm-5.1 网关实测）的 tool-call
参数序列化随长度劣化：

    args 长度   结果
    ~2400      成功
    5959       截断 @char 5959（Expecting ',' delimiter）
    6457       截断
    7710       截断

四次失败三次都是**审稿工作已全部完成、只在最后落盘一步崩掉** —— run 判
incomplete、review 门卡死，触发了后面 orchestrator 自产 critique 的事故（#202）。
#184 的有界重发能把解析错误喂回去，但模型拿到"column 5959"级别的提示后往往
直接放弃（实测 turn 10 空 stop）。结构性解法只有一个：**别让任何单次调用携带
大参数**。

## 设计

单工具 + action enum（与 task / curator_scan 同 pattern）：

    set_verdict(verdict, confidence, summary)          # 一次，几百字节
    add_concern(severity, title, description, ...)     # 一条一调
    add_strength(text)
    set_scores(scores)                                 # per_dimension_scores
    set_project_synthesis(project_verdict, mode, ...)  # project-level gate fields
    add_actionable_next_step(...)                      # one project step per call
    set_recommended_action(action, target_node, feedback_to_next_run)
    status                                             # 看草稿现状
    finalize(name, artifact_under_review, source_node_type)
    reset

草稿存 state.hook_state（run 内跨 turn 持久）。finalize 由**框架**拼 JSON 并
经 typed persistence boundary 落盘 —— 因此：
  - content 永远是合法 JSON（#202 现象 2 "Markdown critique 判 completed 但
    下游不可用" 在此路径上**由构造保证**不会发生）；
  - metadata 的 verdict / recommended_action / n_concerns 等契约字段自动填写、
    与 content 恒一致（决策包直读，#202 D 的 metadata 回退也永远有料）；
  - provenance 章由 typed boundary 收口自动盖（node_type=_reviewer）；
  - 被审 artifact 的 content hash、version 与 manuscript PDF hash 由框架读取并绑定。

`review_critique` 已是 typed-only 凭证，不存在通用 save_artifact 直写旁路。
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from core.review_revision import COMPARISON_FIELDS, MEASUREMENT_FIELDS
from core.state import State
from core.tool_registry import ToolDefinition, register_tool

_DRAFT_KEY = "_critique_draft"

_ACTIONS = (
    "set_verdict",
    "add_concern",
    "add_strength",
    "record_question",
    "record_revision_assessment",
    "record_revision_assessments",
    "record_claim_check",
    "record_claim_checks",
    "set_scores",
    "set_project_synthesis",
    "add_actionable_next_step",
    "set_recommended_action",
    "status",
    "finalize",
    "reset",
)
_VERDICTS = ("approve", "approve_with_revisions", "major_concerns", "block")
_REC_ACTIONS = ("proceed", "revise", "redirect_upstream", "abort",
                "escalate_to_human")
_SEVERITIES = ("critical", "major", "minor")
_PROJECT_VERDICTS = ("ready_to_write", "iterate", "pivot", "abort")
_PROJECT_MODES = ("research", "material")
_PROJECT_STEP_ACTIONS = (
    "redo_experiment",
    "new_hypothesis",
    "deeper_literature",
    "fix_evidence_gap",
    "rescope",
    "flag_duplicate_work",
)


_REFERENCES = {"type": "array", "items": {
    "type": "object", "additionalProperties": False,
    "description": "Cite a file path and its observed sha256, or an artifact_id with observed version and content_hash. Omit unknown pins. Use a separate reference for each comparison.",
    "properties": {
        "path": {"type": "string"}, "sha256": {"type": "string"},
        "artifact_id": {"type": "string"}, "version": {"type": "integer", "minimum": 1},
        "content_hash": {"type": "string"}, "location": {"type": "string"},
        "comparison": {
            "type": "object", "additionalProperties": False,
            "description": "Reviewer observation at this page/table location. Preserve adjacent groups separately. Record original values including precision and put derived results with their denominator and arithmetic in calculation.",
            "properties": {key: {"type": "string", "minLength": 1}
                           for key in COMPARISON_FIELDS},
            "required": list(MEASUREMENT_FIELDS)},
    }}}
_TARGET_HASH = {"type": "string", "description": "Optional observed sha256 from the selected final_claim_targets entry."}


_PRINTED_EVIDENCE = {"type": "object", "properties": {
    "inspection_id": {"type": "string"}, "page": {"type": "integer", "minimum": 1}},
    "required": ["inspection_id", "page"], "additionalProperties": False,
    "description": "For a claim about what the final PDF shows, cite the actual visual inspection and printed PDF page. State what the pixels show in rationale. Empirical interpretations need their scientific sources as well."}


def _review_subject_snapshot(state: State, artifact_id: str) -> dict[str, Any]:
    """Resolve and hash the exact review subject; names are never sufficient."""
    artifact_id = state.resolve_artifact_id(artifact_id) or artifact_id
    record = state.read_artifact(artifact_id)
    if record is None:
        raise ValueError(f"artifact_under_review not found: {artifact_id}")
    from core.ledger import sha256_text

    content_hash = sha256_text(str(record.get("content") or ""))
    if record.get("content_hash") != content_hash:
        raise ValueError(
            f"artifact_under_review {artifact_id} has a stale record content_hash"
        )
    inputs = state.hook_state.get("node_inputs") or {}
    if inputs.get("source_node_type") == "writing" and inputs.get("subject_version") is not None:
        reference = inputs.get("artifact_id")
        if (not reference or artifact_id != (state.resolve_artifact_id(reference) or reference)
                or inputs["subject_version"] != record.get("version")):
            raise ValueError("Review the assigned manuscript and its exact version.")
    assigned = inputs.get("project_review_assignment")
    if inputs.get("review_subject") is not None:
        from core.project_review_scope import verify_review_subject
        verify_review_subject(state, artifact_id, record, inputs["review_subject"])
    if assigned and inputs.get("source_node_type") == "_project" and assigned != {
        "artifact_id": artifact_id, "version": record.get("version"), "content_hash": content_hash
    }:
        raise ValueError("Review the dispatched project subject and its exact revision. A changed project subject requires a fresh assignment.")

    pdf_hashes: dict[str, str] = {}
    metadata = record.get("metadata") or {}
    variants = metadata.get("pdf_variants") or {}
    # Current submit_manuscript records one pdf_path rather than legacy variants.
    if not variants and metadata.get("pdf_path"):
        variants = {"primary": {"pdf_path": metadata["pdf_path"]}}
    if isinstance(variants, dict):
        for name in ("review", "clean", "primary"):
            variant = variants.get(name)
            raw = variant.get("pdf_path") if isinstance(variant, dict) else None
            if not isinstance(raw, str) or not raw.strip():
                continue
            path = Path(raw).expanduser()
            if not path.is_absolute():
                worktree = getattr(state, "project_worktree", None)
                candidate = Path(worktree) / path if worktree is not None else None
                if candidate is not None and candidate.is_file():
                    path = candidate
                else:
                    from core.project_workspace import resolve_tool_path

                    path = resolve_tool_path(state, raw)
            if not path.is_file():
                raise ValueError(f"review subject PDF is missing: {path}")
            pdf_hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    # 「manuscript 评审必须同时有 review+clean 两个 PDF」已删（判决拆除批 3w，
    # critique_builder.py:123 档一：重复抄件+让同行评审做不成——变体齐不齐由
    # writing 侧披露，评审绑的是**实际存在**的那些字节）。
    subject = {
        "artifact_id": artifact_id,
        "artifact_type": record.get("type"),
        "version": record.get("version"),
        "content_hash": content_hash,
        "pdf_variant_sha256": pdf_hashes,
    }
    if metadata.get("evidence_revision"):
        subject["evidence_revision"] = metadata["evidence_revision"]
    return subject


def _draft(state: State) -> dict:
    d = state.hook_state.get(_DRAFT_KEY)
    if not isinstance(d, dict):
        d = {"concerns": [], "strengths": [], "actionable_next_steps": []}
        state.hook_state[_DRAFT_KEY] = d
    else:
        d.setdefault("actionable_next_steps", [])
    return d


def _summarize(d: dict) -> dict:
    """Describe saved findings; missing opinions are not finalize prerequisites."""
    missing = []
    if not d.get("verdict"):
        missing.append("verdict（set_verdict）")
    if not (d.get("recommended_action") or {}).get("action"):
        missing.append("recommended_action（set_recommended_action）")
    return {
        "verdict": d.get("verdict"),
        "confidence": d.get("confidence"),
        "n_concerns": len(d.get("concerns") or []),
        "n_critical_concerns": sum(
            1 for c in (d.get("concerns") or [])
            if c.get("severity") == "critical"),
        "n_strengths": len(d.get("strengths") or []),
        "n_question_findings": len(d.get("question_findings") or []),
        "n_revision_assessments": len(d.get("revision_assessments") or []),
        "n_final_claim_checks": len(d.get("final_claim_checks") or []),
        "recommended_action": (d.get("recommended_action") or {}).get("action"),
        "project_verdict": d.get("project_verdict"),
        "project_mode": d.get("project_mode"),
        "n_actionable_next_steps": len(d.get("actionable_next_steps") or []),
        "unrecorded_optional_fields": missing,
    }


def _apply_bound_findings(d: dict, checked: list[dict], context: dict, *, is_revision: bool) -> None:
    """Apply already validated findings; shared by complete and legacy input."""
    key, identity = ("revision_assessments", "prior_concern_id") if is_revision else ("final_claim_checks", "target_id")
    rows = d.setdefault(key, [])
    for finding in checked:
        rows[:] = [row for row in rows if row[identity] != finding[identity]]
        rows.append(finding)
        if is_revision:
            identifier = finding["prior_concern_id"]
            d["concerns"][:] = [row for row in d["concerns"]
                                if (row.get("revision_origin") or {}).get("prior_concern_id") != identifier]
            if finding["disposition"] in {"maintained", "unverified"}:
                old = next(row for row in context["prior_concerns"] if row["concern_id"] == identifier)
                concern = {key: value for key, value in old.items()
                           if key not in {"concern_id", "concern_hash", "prior_index"}}
                concern.update(concern_id=_concern_id(d), description=finding["rationale"],
                               revision_disposition=finding["disposition"], unassessed_in_current_review=False,
                               references=finding["references"],
                               revision_origin={"prior_critique": context["prior_critique"],
                                                "prior_concern_id": identifier,
                                                "prior_concern_hash": finding["prior_concern_hash"]})
                d["concerns"].append(concern)


def _concern_id(d: dict) -> str:
    """Stable within this immutable critique, even when a draft finding changes."""
    sequence = max(int(d.get("_concern_sequence") or 0), len(d.get("concerns") or [])) + 1
    d["_concern_sequence"] = sequence
    return f"C{sequence}"


async def _compose_review_critique(
    state: State,
    action: str,
    # set_verdict
    verdict: str | None = None,
    confidence: float | None = None,
    summary: str = "",
    review_scope: str = "",
    unverified_checks: list[str] | None = None,
    # add_concern
    severity: str | None = None,
    issue_type: str = "",
    title: str = "",
    description: str = "",
    suggestion: str = "",
    basis: str = "",
    evidence: str = "",
    impact: str = "",
    affected_use: str = "",
    # add_strength
    text: str = "",
    # record_question (exact evidence bindings, never an automatic verdict)
    question_id: str = "",
    question_status: str = "",
    question_finding: str = "",
    question_dependencies: list[dict] | None = None,
    dependency_completeness: str = "",
    dependency_limitations: str = "",
    intended_use: str = "",
    question_reason: str = "",
    previous_review_id: str = "",
    previous_review_version: int | None = None,
    # evidence-bound revision dialogue and final manuscript targets
    prior_concern_id: str = "",
    disposition: str = "",
    rationale: str = "",
    printed_evidence: dict | None = None,
    references: list[dict] | None = None,
    revision_assessments: list[dict] | None = None,
    target_id: str = "",
    target_sha256: str | None = None,
    claim_status: str = "",
    claim_checks: list[dict] | None = None,
    # set_scores
    scores: dict | None = None,
    # set_project_synthesis
    project_verdict: str | None = None,
    mode: str | None = None,
    user_requirement_summary: str = "",
    current_state_summary: str = "",
    # add_actionable_next_step
    step_action: str | None = None,
    step_target_node: str | None = None,
    step_target_artifact: str | None = None,
    step_why: str = "",
    step_how: str = "",
    blocks_writing: bool | None = None,
    # set_recommended_action
    recommended_action: str | None = None,
    target_node: str | None = None,
    feedback_to_next_run: str = "",
    # finalize
    name: str = "",
    artifact_under_review: str = "",
    source_node_type: str = "",
    **_: Any,
) -> dict:
    if artifact_under_review and hasattr(state, 'resolve_artifact_id'):
        artifact_under_review = state.resolve_artifact_id(artifact_under_review) or artifact_under_review
    # 取值契约归 schema（判决拆除三波）：action / verdict / severity /
    # project_verdict / mode / step_action / recommended_action 的 enum 与
    # confidence 的 [0,1] 区间都声明在 parameters_schema 里，`execute()` 派发口
    # 核一次并把合法值列给模型；工具体内不再手写第二份。
    d = _draft(state)

    if action == "reset":
        state.hook_state[_DRAFT_KEY] = {
            "concerns": [],
            "strengths": [],
            "actionable_next_steps": [],
        }
        return {"status": "success", "hint": "草稿已清空"}

    if action == "status":
        return {"status": "success", "draft": _summarize(d)}

    if action in {"record_revision_assessment", "record_revision_assessments", "record_claim_check", "record_claim_checks"}:
        from core.review_revision import claim_check, revision_assessment, subject_context

        if not artifact_under_review.strip():
            return {"status": "error", "error": "Evidence-bound findings need the current artifact_under_review"}
        if d.get("_revision_subject_id") not in {None, artifact_under_review}:
            return {"status": "error", "error": "Cannot mix findings for different review subjects; finalize or reset this draft"}
        is_revision = action.startswith("record_revision")
        batch = (revision_assessments if action == "record_revision_assessments" else
                 claim_checks if action == "record_claim_checks" else
                 [{"prior_concern_id": prior_concern_id, "disposition": disposition,
                   "rationale": rationale, "references": references, "printed_evidence": printed_evidence}] if is_revision else
                 [{"target_id": target_id, "status": claim_status,
                   **({"target_sha256": target_sha256} if target_sha256 is not None else {}),
                   "rationale": rationale, "references": references, "printed_evidence": printed_evidence}])
        if not isinstance(batch, list) or not batch:
            return {"status": "error", "error": "Provide a nonempty findings list; small batches avoid long tool-call arguments"}
        try:
            # Validate the complete batch before changing the draft.
            checked = [(revision_assessment if is_revision else claim_check)(state, artifact_under_review, row)
                       for row in batch]
            _, context = subject_context(state, artifact_under_review)
        except (OSError, ValueError, TypeError) as exc:
            return {"status": "error", "error": str(exc)}
        d["_revision_subject_id"] = artifact_under_review
        _apply_bound_findings(d, checked, context, is_revision=is_revision)
        return {"status": "success", "recorded": checked, "draft": _summarize(d),
                "note": "These are current independent reviewer judgments with actual source bindings, not automatic scientific validation."}

    if action == "record_question":
        from core.review_reuse import record_question

        try:
            finding = record_question(
                state, artifact_under_review=artifact_under_review,
                question_id=question_id, question_status=question_status,
                question_finding=question_finding,
                question_dependencies=question_dependencies or [],
                dependency_completeness=dependency_completeness,
                dependency_limitations=dependency_limitations, intended_use=intended_use,
                question_reason=question_reason, previous_review_id=previous_review_id,
                previous_review_version=previous_review_version,
            )
        except (ValueError, OSError, RuntimeError) as exc:
            return {"status": "error", "error": str(exc)}
        findings = d.setdefault("question_findings", [])
        findings[:] = [old for old in findings if old["question_id"] != question_id]
        findings.append(finding)
        return {"status": "success", "question_finding": finding, "draft": _summarize(d)}

    if action == "set_verdict":
        if verdict in ("approve", "approve_with_revisions"):
            # 副作用检查（#973）：用户要求不修改文件，被审 run 却改了用户源文件 ——
            # 这是框架算出来的事实（core.side_effect_contract），不是审稿的判断。
            # 2026-09-12 那次审稿正是在这种局面下写了「全程只读」并以 0.92 approve。
            from core.side_effect_contract import producer_side_effect_check

            _check = producer_side_effect_check(state)
            if _check and _check.get("contradiction"):
                return {"status": "error", "error": (
                    "这份审查不能 approve：用户要求不修改文件，被审 run 却改动了用户源文件"
                    f"（{'、'.join(_check.get('user_source') or [])}）。"
                    f"实际改动：{_check.get('counts_text')}。"
                    "verdict 改用 major_concerns 或 block，并把这条记成 critical concern。")}
        if verdict is not None:
            d["verdict"] = verdict
        if confidence is not None:
            # 非数字在这里崩成 TypeError/ValueError，派发口回头按 schema 的
            # type=number 报「参数形状不对」；区间由 schema minimum/maximum 核。
            d["confidence"] = float(confidence)
        if summary.strip():
            d["summary"] = summary.strip()
        if review_scope.strip():
            d["review_scope"] = review_scope.strip()
        if unverified_checks is not None:
            d["unverified_checks"] = list(unverified_checks)
        return {"status": "success", "draft": _summarize(d)}

    if action == "add_concern":
        sev = str(severity or "").lower()
        if not description.strip() and not title.strip():
            return {"status": "error",
                    "error": "concern 至少要有 title 或 description（不接受空喊）"}
        concern = {
            "concern_id": _concern_id(d),
            "severity": sev,
            "title": title.strip(),
            "description": description.strip(),
            # summary 与 description 同值：红线判定读 description
            # （decision_package._red_line_reason），metadata 回退读 summary ——
            # 两个消费方历史字段名不一致，双写保证都可读。
            "summary": (title or description).strip(),
        }
        if issue_type:
            concern["issue_type"] = issue_type
        if suggestion.strip():
            concern["suggestion"] = suggestion.strip()
        for key, value in (("basis", basis), ("evidence", evidence),
                           ("impact", impact), ("affected_use", affected_use)):
            if value.strip():
                concern[key] = value.strip()
        if references is not None:
            from core.review_revision import capture_references
            concern["references"] = []
            for index, reference in enumerate(references):
                try:
                    concern["references"].extend(capture_references(state, [reference]))
                except (OSError, ValueError, TypeError) as exc:
                    d.setdefault("_unbound_observations", []).append({
                        "field": "concern_references", "concern_id": concern["concern_id"],
                        "path": f"review.concerns[{len(d['concerns'])}].references[{index}]",
                        "status": "unverified", "reason": str(exc), "requested_observation": reference})
        d["concerns"].append(concern)
        return {"status": "success", "draft": _summarize(d)}

    if action == "add_strength":
        if not text.strip():
            return {"status": "error", "error": "add_strength 需要 text"}
        d["strengths"].append(text.strip())
        return {"status": "success", "draft": _summarize(d)}

    if action == "set_scores":
        # 空 dict 照收：per_dimension_scores 为空在 finalize 时如实记
        # advisory「缺 scores」，不在这里拒绝。
        clean: dict[str, float] = {}
        for k, v in (scores or {}).items():
            try:
                clean[str(k)] = float(v)
            except (TypeError, ValueError):
                return {"status": "error", "error": f"维度 {k!r} 的分值不是数字：{v!r}"}
        d["per_dimension_scores"] = clean
        return {"status": "success", "draft": _summarize(d)}

    if action == "set_project_synthesis":
        # 两个 summary 非空闸降格（判决拆除批 3w，critique_builder.py:294/296
        # → R-OB1 评审完整性）：空着照收，缺项在 finalize 时如实记进 payload
        # 的 advisories，referee/下游可见。
        d["scope"] = "project_synthesis"
        d["project_verdict"] = project_verdict
        d["project_mode"] = mode
        d["user_requirement_summary"] = user_requirement_summary.strip()
        d["current_state_summary"] = current_state_summary.strip()
        return {"status": "success", "draft": _summarize(d)}

    if action == "add_actionable_next_step":
        # why/how 非空闸降格（判决拆除批 3w，critique_builder.py:314 → R-OB1）：
        # 空着照收，finalize 时如实记 advisories。blocks_writing 未按 boolean
        # 声明同样照收、finalize 记 advisory（schema type 派发口不查）。
        d["actionable_next_steps"].append(
            {
                "action": step_action,
                "target_node": (
                    str(step_target_node).strip() or None
                    if step_target_node is not None
                    else None
                ),
                "target_artifact": (
                    str(step_target_artifact).strip() or None
                    if step_target_artifact is not None
                    else None
                ),
                "why": step_why.strip(),
                "how": step_how.strip(),
                "blocks_writing": blocks_writing,
            }
        )
        return {"status": "success", "draft": _summarize(d)}

    if action == "set_recommended_action":
        if recommended_action == "redirect_upstream":
            from core.loader import node_is_runnable
            target = str(target_node or "").strip()
            if not target or not node_is_runnable(target):
                return {"status": "error", "error": "redirect_upstream 需指明实际存在的修复节点；服务也可作为目标。"}
        d["recommended_action"] = {
            "action": recommended_action,
            "target_node": (str(target_node).strip() or None) if target_node else None,
            "feedback_to_next_run": feedback_to_next_run.strip(),
        }
        return {"status": "success", "draft": _summarize(d)}

    # ── finalize ────────────────────────────────────────────────────────────
    # 判决拆除批 3w（_reviewer 节 → R-OB1 评审完整性）：
    #   357（verdict/recommended_action 必须已设）、370（必须 _project）、
    #   381（synthesis/scores 必须已设）、389（ready_to_write 不得有 blocking
    #   step）→ 降格：缺项/矛盾**如实记录随 payload 返回**，referee 终审；
    #   395（iterate 至少一条 blocking step）→ 删（强迫 referee 凭空造阻塞项
    #   ＝墙制造它要防的东西；与 389 一起是开火榜第一 writing-gate 的上游
    #   供给端）。name / artifact_under_review 仍必填（身份，C）。
    if not name.strip():
        return {"status": "error",
                "error": "finalize 需要 name（如 '<source_node_type>_critique_<short_id>'）"}
    if not artifact_under_review.strip():
        return {"status": "error", "error": "finalize requires artifact_under_review"}

    advisories: list[str] = []
    single_submission = d.get("_composition_mode") == "single_submission"
    if not d.get("verdict"):
        advisories.append("未提供总体 verdict；记录的是实际审读意见，不代表全文通过。" if single_submission
                          else "verdict 未设（set_verdict）——本评审不完整")
    if not single_submission and not (d.get("recommended_action") or {}).get("action"):
        advisories.append("recommended_action 未设（set_recommended_action）——本评审不完整")
    for index, step in enumerate(d.get("actionable_next_steps") or []):
        if not str(step.get("why") or "").strip() or not str(step.get("how") or "").strip():
            advisories.append(
                f"actionable_next_steps[{index}]（{step.get('action')}）缺 why/how"
            )
        if not isinstance(step.get("blocks_writing"), bool):
            advisories.append(
                f"actionable_next_steps[{index}]（{step.get('action')}）"
                f"blocks_writing 未按 boolean 声明（收到 {step.get('blocks_writing')!r}）"
                "——是否阻塞写作未定"
            )

    is_project_synthesis = source_node_type == "_project" or bool(d.get("project_verdict"))
    if is_project_synthesis:
        if source_node_type != "_project":
            advisories.append(
                "带 project_verdict 的 critique 未使用 source_node_type='_project'"
                f"（实际：{source_node_type or '空'}）——下游按 source_node_type 检索"
                "项目综合评审时可能看不到本份"
            )
        if d.get("scope") != "project_synthesis" or not d.get("project_verdict"):
            advisories.append("缺 project_synthesis（set_project_synthesis）")
        if not d.get("per_dimension_scores") and d.get("_composition_mode") != "single_submission":
            advisories.append("缺 scores（set_scores）")
        if not str(d.get("user_requirement_summary") or "").strip():
            advisories.append("user_requirement_summary 为空")
        if not str(d.get("current_state_summary") or "").strip():
            advisories.append("current_state_summary 为空")
        steps = d.get("actionable_next_steps") or []
        blocking_steps = [step for step in steps if step.get("blocks_writing") is True]
        if d.get("project_verdict") == "ready_to_write" and blocking_steps:
            advisories.append(
                "意见矛盾：project_verdict='ready_to_write' 同时存在 "
                f"{len(blocking_steps)} 条 blocks_writing=true step——矛盾如实入账，"
                "referee 终审裁决"
            )
    try:
        review_subject = _review_subject_snapshot(state, artifact_under_review.strip())
        from core.review_reuse import validate_at_finalize

        validate_at_finalize(state, artifact_under_review.strip(), d.get("question_findings") or [])
    except (OSError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}

    if d.get("_revision_subject_id") not in {None, artifact_under_review.strip()}:
        return {"status": "error", "error": "Findings were recorded for a different review subject"}
    from core.review_revision import assessment_summary, subject_context, carry_unassessed_concerns

    try:
        revision_review, claim_coverage = assessment_summary(
            state, artifact_under_review.strip(), d.get("revision_assessments") or [],
            d.get("final_claim_checks") or [])
        subject_record, revision_context = subject_context(state, artifact_under_review.strip())
        from core.review_dialogue import initial_opinion
        if revision_context and (opening := initial_opinion(state, subject_record)):
            revision_review["initial_assessment"] = opening
        current_concerns = carry_unassessed_concerns(
            revision_context, d["concerns"], d.get("revision_assessments") or [])
    except (OSError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    # Keep the effective list and its IDs for historical, authenticated
    # rebuttals, but make this opinion's contribution separately observable.
    revision_review["current_finding_ids"] = [c["concern_id"] for c in current_concerns
        if c.get("concern_id") and not c.get("revision_origin")]
    revision_review["reassessed_outstanding_ids"] = [c["concern_id"] for c in current_concerns
        if c.get("revision_origin") and not c.get("unassessed_in_current_review")]
    revision_review["unassessed_outstanding_ids"] = [c["concern_id"] for c in current_concerns
        if c.get("unassessed_in_current_review")]
    if revision_review["missing_required"]:
        advisories.append("Previous critical/major concerns not reassessed: " + ", ".join(revision_review["missing_required"]))
    unbound = d.get("_unbound_observations") or []
    if unbound:
        # Preserve requested wording/dispositions as unbound data, never in
        # the canonical assessments that can resolve an authenticated concern.
        if any(row["field"] == "revision_assessments" for row in unbound):
            revision_review["incomplete"] = True
        advisories.append("Optional observations could not be bound and remain unverified; "
                          "their requested judgments do not resolve concerns or verify claims.")
    subject_metadata = (state.read_artifact(artifact_under_review.strip()) or {}).get("metadata") or {}
    intake_coverage = None
    from core.project_review_scope import SCOPE_TYPE, material_review_coverage
    if review_subject.get("artifact_type") == SCOPE_TYPE:
        try:
            intake_coverage = material_review_coverage(state, state.read_artifact(review_subject["artifact_id"]))
        except (ValueError, OSError) as exc:
            return {"status": "error", "error": str(exc)}
    if claim_coverage["unchecked"]:
        if (subject_metadata.get("review_request") or {}).get("kind") == "focused":
            advisories.append("Focused review: other manuscript passages remain unchecked. The full coverage record is retained; additional records are not required to save these findings or end.")
        else:
            advisories.append("Current final-claim targets not assessed: " + ", ".join(claim_coverage["unchecked"]))

    # rubric_source 机械盖章：spec 是否送达是框架事实（context engine 注入时
    # 记在 hook_state），不由模型申报。实测：让模型手写这个块，它把 JSON 写坏
    # —— 自报字段成了废纸，下游（决策包的"未按 owner spec"警示）就瞎了。
    _delivery = state.hook_state.get("_owner_review_spec_delivery") or {}
    rubric_source = {
        "owner_spec_loaded": bool(_delivery.get("owner_spec_loaded")),
        "owner_spec_path": _delivery.get("owner_spec_path"),
        "owner_spec_sha256": _delivery.get("owner_spec_sha256"),
        "owner_spec_truncated": bool(_delivery.get("owner_spec_truncated")),
        "stamped_by": "framework",
    }
    from core.review_policy import REVIEW_POLICY_SHA256

    rubric_source["review_policy_sha256"] = REVIEW_POLICY_SHA256
    recommended = d.get("recommended_action") or {}
    review_incomplete = (not d.get("verdict") or not recommended.get("action")
                         or revision_review["incomplete"] or claim_coverage["incomplete"] or bool(unbound))
    # 副作用检查盖章（#973）：用户的副作用约束 + 被审 run 实际改了什么，框架算、
    # 框架盖，与 rubric_source 同一条理由 —— 让模型手写的字段会成为废纸。
    from core.side_effect_contract import producer_side_effect_check

    side_effect_check = producer_side_effect_check(state)
    content_obj = {
        "verdict": d.get("verdict"),
        "confidence": d.get("confidence"),
        "summary": d.get("summary", ""),
        "concerns": current_concerns,
        "strengths": d["strengths"],
        "recommended_action": recommended,
        "rubric_source": rubric_source,
        "review_subject": review_subject,
        "review_scope": d.get("review_scope", ""),
        "unverified_checks": d.get("unverified_checks", []),
        "question_findings": d.get("question_findings", []),
        # R-OB1：缺项与意见矛盾如实随 payload 走（判决拆除批 3w）。
        "advisories": advisories,
        "_composed_by": "compose_review_critique",   # 审计：框架拼装，非模型单发
    }
    if review_subject.get("artifact_type") == "manuscript":
        from core.review_findings import receive

        # A coordinator can forward this saved critique without having been the
        # author of the paper. Preserve this reviewer's same-revision observations
        # even when the closing narrative omits one or reaches a different view.
        published = receive(state, state.run_id, artifact_under_review.strip())
        if published:
            content_obj["published_findings"] = published
            advisories.append("This review includes the reviewer's earlier observations on the same paper revision "
                              "in published_findings. Compare them with the closing judgment when revising the paper.")
    if intake_coverage:
        content_obj["material_review_coverage"] = intake_coverage
        if any(not row["observed_read_path_count"] for row in intake_coverage["sources"]):
            advisories.append("Some bound materials lack observed file reads. The scoped opinion is saved; coverage remains unverified.")
            if d.get("project_verdict") == "ready_to_write" or d.get("verdict") == "approve":
                review_incomplete = True
    if subject_metadata.get("revision_context") or unbound:
        content_obj["revision_review"] = revision_review
    if unbound:
        content_obj["unbound_observations"] = unbound
    if d.get("_prior_staged_decisions"):
        content_obj["prior_staged_decisions"] = copy.deepcopy(d["_prior_staged_decisions"])
    if isinstance(subject_metadata.get("final_claim_targets"), list):
        content_obj["final_claim_checks"] = d.get("final_claim_checks") or []
        content_obj["final_claim_coverage"] = claim_coverage
    if subject_metadata.get("manuscript_scope"):
        content_obj["manuscript_scope"] = subject_metadata["manuscript_scope"]
    if isinstance(subject_metadata.get("review_request"), dict):
        # This is the actual request bound to the immutable subject, not the
        # reviewer's self-reported scope or inherited scientific approval.
        content_obj["review_request"] = subject_metadata["review_request"]
    visual_inspections = state.hook_state.get("visual_source_inspections") or []
    if visual_inspections:
        # These receipts are produced by the actual visual tool/LLM request,
        # never by a model's assertion that it looked at an image path.
        content_obj["visual_inspections"] = json.loads(json.dumps(visual_inspections))
    if side_effect_check is not None:
        content_obj["side_effect_check"] = side_effect_check
    if d.get("per_dimension_scores"):
        content_obj["per_dimension_scores"] = d["per_dimension_scores"]

    project_metadata: dict[str, Any] = {}
    if is_project_synthesis:
        project_metadata = {
            "scope": "project_synthesis",
            "mode": d.get("project_mode"),
            "project_verdict": d.get("project_verdict"),
            "user_requirement_summary": d.get("user_requirement_summary", ""),
            "current_state_summary": d.get("current_state_summary", ""),
            "actionable_next_steps": d.get("actionable_next_steps") or [],
            "scores": d.get("per_dimension_scores") or {},
        }
        if request := state.hook_state.get("human_intake_ref"):
            project_metadata["human_intake_ref"] = dict(request)
        content_obj.update(project_metadata)

    n_critical = sum(1 for c in current_concerns if c.get("severity") == "critical")
    metadata = {
        "artifact_under_review": artifact_under_review or None,
        "source_node_type": source_node_type or None,
        "verdict": d.get("verdict"),
        "confidence": d.get("confidence"),
        "n_concerns": len(current_concerns),
        "n_current_findings": len(revision_review["current_finding_ids"]),
        "n_reassessed_outstanding": len(revision_review["reassessed_outstanding_ids"]),
        "n_unassessed_outstanding": len(revision_review["unassessed_outstanding_ids"]),
        "n_critical_concerns": n_critical,
        "recommended_action": recommended.get("action"),
        "recommended_target_node": recommended.get("target_node"),
        "owner_spec_loaded": rubric_source["owner_spec_loaded"],  # 机械读取者用
        "rubric_source": rubric_source,
        "review_scope": d.get("review_scope", ""),
        "unverified_checks": d.get("unverified_checks", []),
        "review_subject": review_subject,
        "advisories": advisories,
    }
    if d.get("_composition_mode"):
        metadata["composition_mode"] = d["_composition_mode"]
        metadata["composition_tool_call_id"] = d.get("_composition_tool_call_id")
        metadata["composition_request_identity"] = d.get("_composition_request_identity")
    for key in ("revision_review", "final_claim_checks", "final_claim_coverage", "manuscript_scope", "visual_inspections", "review_request", "unbound_observations"):
        if key in content_obj:
            metadata[key] = content_obj[key]
    if d.get("question_findings"):
        metadata["question_review_scope"] = d["question_findings"][0]["scope"]
    if side_effect_check is not None:
        metadata["side_effect_check"] = {
            "promised_read_only": side_effect_check.get("promised_read_only"),
            "counts": side_effect_check.get("counts"),
            "contradiction": side_effect_check.get("contradiction"),
        }
    if review_incomplete:
        # 账真：不完整的评审如实盖章——冻结门读这个字段区分「审过」与
        # 「审了一半」，缺 verdict 的 critique 不冒充完整评审。
        metadata["review_incomplete"] = True
    metadata.update(project_metadata)
    if intake_coverage:
        metadata["material_review_coverage"] = intake_coverage
    from core.artifact_capabilities import save_typed_artifact

    saved = save_typed_artifact(
        state,
        artifact_type="review_critique",
        name=name.strip(),
        content=json.dumps(content_obj, ensure_ascii=False, indent=2),
        metadata=metadata,
    )
    state.append_transcript(
        "review_critique_composed",
        artifact_id=saved["id"],
        n_concerns=len(current_concerns),
        n_critical_concerns=n_critical,
        verdict=d.get("verdict"),
        project_verdict=d.get("project_verdict"),
        advisories=advisories,
    )
    state.hook_state[_DRAFT_KEY] = {
        "concerns": [],
        "strengths": [],
        "actionable_next_steps": [],
    }
    result = {"status": "success", "artifact_id": saved["id"],
              "hint": "review_critique 已落盘（框架拼装，JSON 结构保证合法），草稿已清空"}
    if advisories:
        result["advisories"] = advisories
        result["hint"] += (
            "；注意：本份评审带 " + str(len(advisories)) + " 条缺项/矛盾记录"
            "（advisories 已随 payload 落盘，referee 可见）"
        )
    return result


register_tool(
    ToolDefinition(
        name="compose_review_critique",
        internal_only=True,  # Old checkpoints/internal builder API; new model schema uses one complete submission.
        description=(
            "**增量拼装并落盘 review_critique**（推荐路径）。`action` 决定操作：\n"
            "  - `set_verdict`：verdict（approve/approve_with_revisions/major_concerns/block）"
            "+ confidence + summary；可选 review_scope / unverified_checks\n"
            "  - `add_concern`：一条 concern 一次调用（severity=critical/major/minor + "
            "title + description；可选 suggestion / basis / evidence / impact / affected_use）\n"
            "  - `add_strength`：一条 strength\n"
            "  - `record_question`：绑定research_state中精确question_id、当前intended_use、"
            "proof/data/definitions/criteria/use依赖；完整声明后可verified；"
            "carried_forward须previous_review_id及version且本轮字节/用途/判据均适用；"
            "新疑点或独立抽查用reopened并给question_reason；缺绑定用unverified并披露局限。"
            "逐问题沿用不改变整份verdict或recommended_action。\n"
            "  - `record_revision_assessments`：小批量重审旧critical/major意见，"
            "artifact_under_review + revision_assessments=[{prior_concern_id,disposition,"
            "rationale,references:[{path或artifact_id,location}]}]。disposition为"
            "maintained/resolved/withdrawn/unverified；关闭或撤回须引用真实来源/计算。"
            "单条兼容record_revision_assessment。缺少旧重大问题的实质重审会记录review_incomplete。\n"
            "  - `record_claim_checks`：小批量核查当前subject.metadata.final_claim_targets，"
            "claim_checks=[{target_id,status,rationale,references}]；status为"
            "supported/contradicted/unverified/out_of_scope。给出来源、运算、比较范围和反例，"
            "不是自评分；未记录的有限target会记录review_incomplete。单条兼容record_claim_check(target_id,claim_status,rationale,references)。\n"
            "  - `set_scores`：per_dimension_scores（维度 → 1-5）\n"
            "  - `set_project_synthesis`：project_synthesis 专用，写入 project_verdict、"
            "mode、user_requirement_summary、current_state_summary\n"
            "  - `add_actionable_next_step`：project_synthesis 专用，一次添加一条"
            " actionable_next_steps（避免长参数）\n"
            "  - `set_recommended_action`：proceed/revise/redirect_upstream/abort/"
            "escalate_to_human（redirect 必须带 target_node，且目标必须是实际存在的节点，包括文献、数据与制图服务）\n"
            "  - `status`：看草稿还缺什么\n"
            "  - `finalize`：框架拼 JSON 落盘（name、artifact_under_review 必填；"
            "会绑定该版本正文及 PDF SHA-256）\n"
            "  - `reset`：清空草稿重来\n\n"
            "**为什么用它而不是 save_artifact 整份 JSON**：整份 critique 6-8KB 塞单个"
            "参数，弱端点 tool-call 序列化实测会在 ~6KB 截断 —— 审稿全做完、最后落盘"
            "一步崩掉，run 白跑。本工具每次调用只有几百字节，finalize 由框架拼装，"
            "JSON 结构、metadata 契约字段和审查对象哈希保证合法一致。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "verdict": {"type": "string", "enum": list(_VERDICTS)},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "summary": {"type": "string"},
                "review_scope": {
                    "type": "string",
                    "description": (
                        "Claims, intended use and delivery stage actually assessed; "
                        "not permission to execute."
                    ),
                },
                "unverified_checks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relevant checks not completed; absence is not a passing check.",
                },
                "severity": {"type": "string", "enum": list(_SEVERITIES)},
                "issue_type": {"type": "string", "enum": ["scientific", "citation_support", "exposition", "presentation", "metadata"],
                    "description": "Optional nature of the actual issue. Pure exposition/presentation/metadata corrections normally stay with the author; scientific inference and citation support may need research judgment. Unknown classification may be omitted."},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "suggestion": {"type": "string"},
                "basis": {
                    "type": "string",
                    "description": (
                        "Requirement, domain validity, scientific risk or optional "
                        "improvement; explain applicability."
                    ),
                },
                "evidence": {
                    "type": "string",
                    "description": (
                        "Concrete observation and source/file location, "
                        "not just a severity label."
                    ),
                },
                "impact": {
                    "type": "string",
                    "description": "Why the finding matters to the current claim/use.",
                },
                "affected_use": {
                    "type": "string",
                    "description": "Specific claim or use affected; avoid a blanket project veto.",
                },
                "text": {"type": "string"},
                "question_id": {"type": "string"},
                "question_status": {
                    "type": "string",
                    "enum": ["verified", "carried_forward", "reopened", "unverified"],
                },
                "question_finding": {"type": "string", "maxLength": 1200},
                "question_dependencies": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {
                                "type": "string",
                                "enum": ["proof", "data", "definitions", "criteria", "use"],
                            },
                            "artifact_id": {"type": "string"},
                            "path": {
                                "type": "string",
                                "description": "Existing file, within the ordinary read boundary.",
                            },
                            "question_id": {
                                "type": "string",
                                "description": ("Select an exact research_state row by id before "
                                                "applying pointer; safe after reorder."),
                            },
                            "pointer": {
                                "type": "string",
                                "description": ("RFC6901 pointer into {content,metadata}, or into "
                                                "the selected question row; empty selects all."),
                            },
                        },
                        "required": ["role"],
                        "additionalProperties": False,
                    },
                },
                "dependency_completeness": {"type": "string", "enum": ["complete", "limited"]},
                "dependency_limitations": {"type": "string"},
                "intended_use": {
                    "type": "string",
                    "description": "Current use checked; changing use invalidates carry-forward.",
                },
                "question_reason": {"type": "string"},
                "previous_review_id": {"type": "string"},
                "previous_review_version": {"type": "integer", "minimum": 1},
                "prior_concern_id": {"type": "string"},
                "disposition": {"type": "string", "enum": ["maintained", "resolved", "withdrawn", "unverified"]},
                "rationale": {"type": "string"},
                "printed_evidence": _PRINTED_EVIDENCE,
                "references": _REFERENCES,
                "revision_assessments": {"type": "array", "minItems": 1, "items": {
                    "type": "object", "properties": {
                        "prior_concern_id": {"type": "string"},
                        "printed_evidence": _PRINTED_EVIDENCE,
                        "disposition": {"type": "string", "enum": ["maintained", "resolved", "withdrawn", "unverified"]},
                        "rationale": {"type": "string"},
                        "references": _REFERENCES},
                    "required": ["prior_concern_id", "disposition", "rationale"], "additionalProperties": False}},
                "target_id": {"type": "string"}, "target_sha256": _TARGET_HASH,
                "claim_status": {"type": "string", "enum": ["supported", "contradicted", "unverified", "out_of_scope"]},
                "claim_checks": {"type": "array", "minItems": 1, "items": {
                    "type": "object", "properties": {
                        "target_id": {"type": "string"}, "target_sha256": _TARGET_HASH,
                        "printed_evidence": _PRINTED_EVIDENCE,
                        "status": {"type": "string", "enum": ["supported", "contradicted", "unverified", "out_of_scope"]},
                        "rationale": {"type": "string"},
                        "references": _REFERENCES},
                    "required": ["target_id", "status", "rationale"], "additionalProperties": False}},
                "scores": {"type": "object"},
                "project_verdict": {"type": "string", "enum": list(_PROJECT_VERDICTS)},
                "mode": {"type": "string", "enum": list(_PROJECT_MODES)},
                "user_requirement_summary": {"type": "string"},
                "current_state_summary": {"type": "string"},
                "step_action": {"type": "string", "enum": list(_PROJECT_STEP_ACTIONS)},
                "step_target_node": {"type": "string"},
                "step_target_artifact": {"type": "string"},
                "step_why": {"type": "string"},
                "step_how": {"type": "string"},
                "blocks_writing": {"type": "boolean"},
                "recommended_action": {"type": "string", "enum": list(_REC_ACTIONS)},
                "target_node": {"type": "string"},
                "feedback_to_next_run": {"type": "string"},
                "name": {"type": "string"},
                "artifact_under_review": {"type": "string"},
                "source_node_type": {"type": "string"},
            },
            "required": ["action"],
        },
        allowed_node_types=["_reviewer"],
    ),
    _compose_review_critique,
)
