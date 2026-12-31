"""Keep ownership of real unfinished effects; delivery quality is observation.

Missing protocol/finish records never request another model turn or suspend an
otherwise ended invocation. Core persists factual results normally.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from core.completion import CompletionContext, CompletionDecision
from core.task_outcome import OUTCOMES

try:
    from .tools import action_boundary, contract_audit, delivery_transaction, finish, finish_findings, ledger
    from .tools.finish_findings import declared_summary, sealed_findings_summary as _sealed_findings_summary
except ImportError:  # standalone node bootstrap
    from tools import action_boundary, contract_audit, delivery_transaction, finish, finish_findings, ledger
    from tools.finish_findings import declared_summary, sealed_findings_summary as _sealed_findings_summary


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def _file_identity(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            size = source.tell()
    except FileNotFoundError:
        return {"exists": False}
    except OSError as exc:
        return {"read_error": type(exc).__name__}
    return {"exists": True, "sha256": digest, "size": size}


def delivery_read_set(state: Any, audit: dict[str, Any]) -> dict[str, Any]:
    """Cover real persisted facts, excluding Core's own notices and counters."""
    root = ledger.ledger_dir(state)
    identities: dict[str, Any] = {}
    for kind in delivery_transaction.TRIO:
        items = []
        for item in state.list_artifacts(kind, own_only=True):
            artifact_id = item["id"]
            head = state.artifact_head(artifact_id)
            record = state.read_artifact(artifact_id)
            items.append(
                {
                    "artifact_id": artifact_id,
                    "head": {
                        key: getattr(head, key, None)
                        for key in (
                            "version",
                            "sha256",
                            "frozen",
                            "frozen_version",
                            "frozen_sha256",
                        )
                    },
                    "content_digest": _digest((record or {}).get("content")),
                    "metadata_digest": _digest((record or {}).get("metadata")),
                }
            )
        identities[kind] = sorted(items, key=lambda row: row["artifact_id"])
    return {
        "epoch": ledger.detect_epoch(state),
        "epoch_identity": _file_identity(root / ledger._META),
        "manifest": _file_identity(delivery_transaction.manifest_path(state)),
        "ledger": _file_identity(root / ledger._EVENTS),
        "artifacts": identities,
        "audit_code": audit.get("error_code") or audit.get("status"),
    }


def _effect_snapshot(state: Any) -> dict[str, Any]:
    """Read current physical operations, independently of protocol or old C."""
    led = ledger.open_ledger(state, write=False)
    records = action_boundary.reobserve_unsettled_actions(state, led, led.records())
    jobs = [{key: job.get(key) for key in
             ("nonce", "state", "scheduler", "external_id", "unknown_reason", "container_runtime_id", "runtime_identity_conflict")}
            for job in ledger.open_jobs(records)]
    # The synchronous file writer has no OS job to retain after its tool call.
    # Incomplete write provenance still limits claims about that particular file.
    started = {row.get("action_id") for row in records if row.get("kind") == "action_started"}
    actions = [{key: action.get(key) for key in ("action_id", "tool", "state", "work_root")}
               for action in ledger.project_actions(records)
               if action.get("state") == "started" and action.get("action_id") in started
               and action.get("tool") not in {"finish.check", "safe_write_file"}]
    owner = led.owner
    return {"jobs": jobs, "actions": actions,
            "ledger_owner": ({key: getattr(owner, key, None) for key in
                              ("session", "pid", "host")} if owner else None),
            "ledger_path": str(ledger.ledger_dir(state) / ledger._EVENTS)}



def _bounded_row(row: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    return {key: (row[key] if isinstance(row[key], (bool, int)) or row[key] is None
                  else str(row[key])[:500]) for key in keys if key in row}


def _store_observation(state: Any, observation: dict[str, Any]) -> dict[str, Any]:
    """Optional full observation; storage failure never holds completion."""
    temporary = None
    try:
        root = Path(state.root).resolve()
        directory = root / "observations"
        directory.mkdir(parents=True, exist_ok=True)
        if not directory.resolve().is_relative_to(root):
            raise ValueError("Observation directory escapes its run")
        payload = (json.dumps(observation, ensure_ascii=False, sort_keys=True, indent=2,
                              allow_nan=False) + "\n").encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        destination = directory / f"experiment_completion_{digest}.json"
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".completion-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
        os.replace(temporary, destination)
        return {"status": "stored", "path": str(destination),
                "sha256": digest, "bytes": len(payload)}
    except Exception as exc:
        return {"status": "unavailable", "error_type": type(exc).__name__}
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _bounded_effects(effects: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_count": len(effects["jobs"]), "action_count": len(effects["actions"]),
        "jobs": [_bounded_row(row, ("nonce", "state", "scheduler", "external_id", "unknown_reason", "container_runtime_id", "runtime_identity_conflict"))
                 for row in effects["jobs"][:5]],
        "actions": [_bounded_row(row, ("action_id", "tool", "state", "work_root"))
                    for row in effects["actions"][:5]],
        "ledger_owner": _bounded_row(effects.get("ledger_owner"), ("session", "pid", "host")),
        "ledger_path": effects["ledger_path"],
        "ledger_identity": _file_identity(Path(effects["ledger_path"])),
    }


def _open_effect_decision(state: Any, effects: dict[str, Any]) -> CompletionDecision:
    bounded = _bounded_effects(effects)
    facts = {"owner": "experiment_runtime", "effects": bounded, "quality_status": "unverified",
             "observation": _store_observation(state, {"effects": effects})}
    return CompletionDecision(
        "suspend", "experiment_live_or_unknown_effect", _digest(facts), facts,
        notice="原运行保留未结束的操作。平台按原作业身份核对状态，无需重发已提交的操作。")


async def observe_effect_change(state, decision) -> bool | None:
    """Read the original physical handles without submitting any payload."""
    from nodes.experiment.tools.resource_manager import observe_bound_job

    if decision.code not in {"experiment_live_or_unknown_effect", "experiment_effect_state_unavailable"}:
        return None
    effects = _effect_snapshot(state)
    for job in effects["jobs"]:
        await observe_bound_job(state, job)
    if effects["jobs"]:
        effects = _effect_snapshot(state)
    return not effects["jobs"] and not effects["actions"]


def return_sealed_finish(ctx):
    """The last acknowledged finish in this batch returns its actual delivery to the caller."""
    from core.conversation_store import tool_result_is_unconfirmed, unresolved_tool_calls
    from core.llm import is_framework_notice

    if ctx.state.node_type != "experiment" or not ctx.messages or ctx.state.hook_state.get("_loop_terminal"):
        return
    # Check only the current tool batch. A later message, including a new
    # request on this same physical run, owns a new opportunity to do work.
    # Turn hooks can append state notices immediately after tools, including on
    # a restored turn. Only actual conversation messages can supersede a finish.
    messages = [item for item in ctx.messages if not is_framework_notice(item)]
    if not messages:
        return
    last = messages[-1]
    if last.role != "tool" or last.name != "finish":
        return
    # A previously returned physical-unknown receipt stays with its executor.
    # It cannot require the model to repeat an already acknowledged hand-in.
    pending = unresolved_tool_calls(ctx.messages)
    for item in ctx.messages:
        if not pending:
            break
        if item.role != "tool" or item.tool_call_id not in pending:
            continue
        try:
            value = json.loads(item.content)
        except (TypeError, ValueError):
            continue
        if not tool_result_is_unconfirmed(value):
            continue
        receipt_owner = (value.get("process_tree_receipt") or {}).get("owner") or {}
        if (receipt_owner.get("run_id") == ctx.state.run_id
                and receipt_owner.get("tool_call_id") == item.tool_call_id
                and receipt_owner.get("tool") == pending[item.tool_call_id]):
            del pending[item.tool_call_id]
    if pending:
        return
    batch = []
    for message in reversed(messages):
        if message.role != "tool":
            break
        batch.append(message)
    else:
        return
    calls = message.tool_calls or []
    if (message.role != "assistant" or not calls or calls[-1]["id"] != last.tool_call_id
            or calls[-1]["function"]["name"] != "finish"
            or [m.tool_call_id for m in reversed(batch)] != [call["id"] for call in calls]):
        return
    try:
        values = [json.loads(m.content) for m in batch]
    except (TypeError, ValueError):
        return
    if any(tool_result_is_unconfirmed(v) or (isinstance(v, dict) and
           v.get("status") in {"pause", "deferred", "cancelled"}) for v in values):
        return
    receipt = values[0]
    if not isinstance(receipt, dict) or receipt.get("status") != "success":
        return
    manifest = delivery_transaction.read_manifest(ctx.state)
    if (not manifest or not manifest.get("commit")
            or any(manifest.get(k) != receipt.get(k) for k in ("closure_id", "revision", "delivery_digest"))):
        return
    delivery_transaction.validate_manifest(ctx.state, manifest)
    delivery = manifest["delivery"]
    parts = [f"实验节点报告的结果（{delivery['outcome']}）"]
    # The caller sees this terminal message rather than the tool's return value.
    # Forward a locator from the sealed revision, never a body from the live tree.
    evaluation = finish_findings.sealed_evaluation(manifest)
    counts = finish_findings.evidence_counts(evaluation)
    if counts:
        parts.append(finish_findings.evidence_notice(counts) + "。详见同版 clean_results.evaluation。")
    report = evaluation.get("report_copy")
    if report:
        log = manifest["artifacts"]["experiment_log"]["frozen"]
        if report.get("status") == "included":
            parts.append(
                f"报告正文在 `{log['id']}` 第 {log['version']} 版的字符范围 "
                f"[{report['start']}, {report['end']})。从 offset={report['start']} 按同一版本分段读取。"
                "原表和脚本另按材料位置核对，随附正文不表示已独立核验。")
        else:
            parts.append(f"正文未收录。{report.get('reason') or '请核查原件'}。材料位置见同版实验日志。")
    parts.append(delivery["summary"])
    if delivery.get("outcome") == "partial":
        parts.append(finish_findings.verification_followup(evaluation))
    if delivery.get("blocker"):
        parts.append(str(delivery["blocker"].get("summary") or ""))
    if delivery.get("limitations"):
        parts.append("限制\n" + "\n".join(delivery["limitations"]))
    if delivery.get("gaps") or delivery.get("contradictions"):
        parts.append(declared_summary(manifest, evaluation=evaluation))
        parts.extend(_sealed_findings_summary(delivery))
    if delivery.get("next_step"):
        parts.append(delivery["next_step"])
    checks = receipt.get("verification_observations") or {}
    if checks.get("not_passed") or checks.get("invalid_methods"):
        parts.append(f"可选核查中有 {checks.get('not_passed', 0)} 项未通过，"
                     f"{checks.get('invalid_methods', 0)} 项方法无效。详见整理结果。")
    parts.append("封存记录\n" + "\n".join(
        f"{spec['id']}  v{spec['frozen']['version']}"
        for spec in manifest["artifacts"].values()))
    ctx.state.hook_state["_loop_terminal"] = {
        "status": "completed", "requested_by": "experiment.finish",
        "reason": manifest["closure_id"], "final_text": "\n\n".join(filter(None, parts)),
    }


def experiment_completion_admission(
    ctx: CompletionContext,
    proposed_result: Any,
) -> CompletionDecision:
    # C is an optional persisted report, never permission to stop. Audit errors,
    # missing records and changes during observation remain explicit facts.
    content = None
    try:
        before = delivery_read_set(ctx.state, {})
        audit = contract_audit.audit_experiment_delivery(ctx.state)
        if before["manifest"].get("exists") is False:
            try:
                content = finish.direct_content_observations(ctx.state)
            except Exception as exc:
                content = {"error_type": type(exc).__name__}
        after = delivery_read_set(ctx.state, {})
        changed = before != after
    except Exception as exc:
        audit = {"passed": False, "status": "observation_unavailable",
                 "error_type": type(exc).__name__}
        after = {"epoch": ledger.detect_epoch(ctx.state), "audit": audit}
        changed = True
    # This is the release decision. Read the owner after all delivery observations.
    try:
        effects = _effect_snapshot(ctx.state)
    except Exception as exc:
        return CompletionDecision(
            "suspend", "experiment_effect_state_unavailable", type(exc).__name__,
            {"owner": "experiment_runtime", "error_type": type(exc).__name__},
            notice="动作状态读取失败；保留原运行拥有权，不以旧交付记录替代当前状态。")
    if effects["jobs"] or effects["actions"]:
        return _open_effect_decision(ctx.state, effects)

    source = audit.get("current_output_source") or {}
    sealed = (not changed and audit.get("applicable") is True and audit.get("passed") is True
              and source.get("status") not in {"unknown", "invalidated"}
              and audit.get("outcome") in OUTCOMES)
    # Execution ending, task outcome and scientific verification are separate.
    # Missing C cannot invent partial/failure, and having C cannot grant success.
    from core.task_outcome import task_outcome
    reported = task_outcome(ctx.state)
    independent = (reported if reported and not str(reported.get("reported_by") or "").startswith("completion:")
                   else None)
    outcome = independent.get("outcome") if independent else None
    if outcome not in OUTCOMES:
        outcome = None
    full = {"audit": audit, "read_set": after, "effects": effects,
            "changed_during_observation": changed, "reported_task_outcome": independent}
    notice = None if sealed else "本次调用已结束，实际文件和动作事实保留，封套与科学核验状态见观察记录。"
    if content:
        full["content"] = content
        # A contradictory read can limit a claim. A match cannot establish
        # the whole task, and a missing observation cannot invent a failure.
        observed = content.get("observed", [])
        mismatch = next((row for row in observed if row["status"] == "mismatch"), None)
        if not changed and mismatch and outcome in {None, "success"}:
            outcome = "partial"
            notice = (f"交付时产物与原任务的明确条件不符，已保留结果。请复核 {str(mismatch['path'])[-160:]}"
                      f" 的 {str(mismatch['fields'] or '字节内容')[:100]}。")
        elif changed or content.get("error_type") or content.get("not_read") or any(
                row["status"] == "unverified" for row in observed):
            notice = "部分内容条件未能核实，详见本轮观察记录。不能据此判断实际值不符或全部通过。"
        elif not independent and reported and reported.get("outcome") == "partial" and not mismatch:
            notice = "重新读取的字段已相符。先前的部分交付仍是历史结论，本次尚无新的整体完成声明。"
        condition = content.get("execution_condition")
        if condition and condition["status"] != "matched":
            if outcome == "success" or (outcome is None and condition["status"] == "mismatch" and not changed):
                outcome = "partial"
            notice = condition["detail"] + "。已保留结果，请核对原作业的执行记录。"
    source_findings = source.get("findings") or []
    audit_summary = _bounded_row(audit, ("passed", "applicable", "status", "error_code", "reason", "outcome", "error_type"))
    audit_summary["current_output_source"] = {
        "status": str(source.get("status") or "unknown")[:100],
        "finding_count": len(source_findings),
        "examples": [_bounded_row(row, ("code", "path", "producer_action_id", "producer_generation"))
                     for row in source_findings[:3]],
    }
    facts = {"audit": audit_summary,
             "read_set": {key: after.get(key) for key in ("epoch", "epoch_identity", "manifest", "ledger")},
             "artifact_counts": {kind: len(rows) for kind, rows in (after.get("artifacts") or {}).items()},
             "effects": _bounded_effects(effects), "observation": _store_observation(ctx.state, full),
             "changed_during_observation": changed, "quality_status": "unverified",
             "reported_task_outcome": _bounded_row(independent, ("outcome", "detail", "reported_by")),
             "delivery_status": "sealed" if sealed else "unsealed"}
    if content:
        counts = {key: sum(row["status"] == key for row in content.get("observed", []))
                  for key in ("matched", "mismatch", "unverified")}
        facts["content"] = {**counts, **_bounded_row(content, ("not_read", "error_type"))}
        if content.get("execution_condition"):
            facts["execution_condition"] = content["execution_condition"]
    return CompletionDecision(
        "allow", "experiment_delivery_sealed" if sealed else "experiment_completion_observed",
        _digest(facts), facts, task_outcome=outcome, notice=notice)
