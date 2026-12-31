"""Bounded, request-scoped evidence of work for continuous research.

A new observation is a reason to inspect it. It never admits a scientific
claim, closes an obligation or removes a pending physical operation.
"""

from __future__ import annotations

import hashlib
import json

from core.coordinator_turn import identity
from core.research_observation import content_signal, material_signal, receipt_signals

KEY = "_research_no_delivery"
RECONSIDER = 6
BATCH_LIMIT = 12
_HISTORY = 64
_FAILURES = {
    "output_limit",
    "degenerate_repetition",
    "provider_protocol",
    "protocol_circuit_break",
    "provider_void",
    "memory_output_violation",
}
_TERMINALS = _FAILURES | {
    "model_finished",
    "hook_terminal_completed",
    "turn_cap",
    "research_unresolved",
    "unattended_blocker",
    "progress_circuit_break",
    "read_progress_exhausted",
}


def _watch(state, *, create=False):
    from core.continuous_research import enabled

    if not (
        state.hook_state.get("continuous_loop")
        and enabled(state)
        and getattr(state, "node_type", "_orchestrator") == "_orchestrator"
    ):
        return None
    watch = state.hook_state.get(KEY)
    if isinstance(watch, dict) and watch.get("owner") == identity(state):
        return watch
    if create:
        watch = {"owner": identity(state), "turns": 0}
        state.hook_state[KEY] = watch
        return watch


def _fingerprint(value):
    raw = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def _assessment_signal(state, report):
    """Observe changes in the underlying evidence, not reissued report IDs.

    A revision of a judgment can deserve attention even on the same samples.
    Ignore paths, order, report wording and dispatch IDs. This is a reminder
    to check the work, never a test of truth or statistical independence.
    """
    from shared.lib.scientific_assessments import pinned_assessment

    try:
        record = pinned_assessment(state, report)
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError):
        # Missing history cannot turn a report identifier into new evidence.
        record = None
    meta = (record or {}).get("metadata") or {}
    sources = set()
    for row in meta.get("evidence_observations") or ():
        if isinstance(row, dict) and row.get("status") == "available":
            if digest := material_signal(state, row):
                sources.add(digest)
    receipts = meta.get("study_comparison_results") or [meta.get("study_comparison_result")]
    for receipt in receipts:
        if isinstance(receipt, dict):
            sources.update(receipt_signals(state, receipt))
    choice = report.get("direction_choice") or {}
    premise = choice.get("decisive_premise") or {}
    source, pair = premise.get("source") or {}, premise.get("paired_measurement") or {}
    if source.get("status") == "located" and source.get("sha256"):
        if digest := material_signal(state, source):
            sources.add(digest)
    measurement = None
    if pair.get("status") == "counted":
        measurement = [
            material_signal(state, pair),
            pair.get("left"),
            pair.get("right"),
            pair.get("counts"),
        ]
    issues = {
        key: item.get("disposition") for key, item in (meta.get("issue_reviews") or {}).items()
    }
    return (
        "assessment",
        sorted(sources),
        measurement,
        issues,
        report.get("disposition"),
        report.get("study_action"),
        choice.get("action"),
    )


def _published(state, key, materials):
    for material in materials:
        field = "artifact_id" if key == "artifact_ids" else "path"
        pin = material if isinstance(material, dict) else {field: material}
        if signal := material_signal(state, pin):
            yield "material", signal
        elif not getattr(state, "project_worktree", None):
            # A legacy return may only have an opaque locator. Notice it
            # once; minting more names cannot keep resetting the watch.
            yield "unverified", key


def _delivery(state, result):
    report = result.get("returned_assessment") or {}
    if isinstance(report, dict) and report.get("article_hold"):
        # Reissuing the same unsupported writing opinion creates a fresh
        # report ID every time. It cannot keep a research loop alive by itself.
        return
    if isinstance(report, dict) and report.get("artifact_id"):
        # current_delivery can also contain the report's exported path and
        # aliases. Do not count that same opinion via a second channel.
        if not report.get("author_declared_provisional"):
            yield _assessment_signal(state, report)
        return
    receipt = result.get("study_comparison_result") or {}
    outputs = receipt.get("returned_artifacts") or ()
    if receipt.get("observations") or (
        outputs and all(isinstance(row, dict) and row.get("content_hash") for row in outputs)
    ):
        # Updated measurements often reuse an output name. Preserve material
        # differences across versions and ignore re-exported identical data.
        signals = sorted(set(receipt_signals(state, receipt)))
        if signals:
            yield "measurement", signals
        return
    delivery = result.get("current_delivery") or {}
    if isinstance(delivery, dict):
        for key in ("workspace_paths", "artifact_ids"):
            yield from _published(state, key, delivery.get(key) or ())


def _materials(state, records):
    for call in records:
        result = call.get("result")
        if (
            not isinstance(result, dict)
            or result.get("status") != "success"
            or (result.get("do_not_resubmit") or result.get("already_in_context"))
        ):
            continue
        args = call.get("args") or {}
        name = call.get("name")
        if name in {"write_file", "edit_file", "save_artifact"}:
            content = args.get("new_string" if name == "edit_file" else "content")
            if content:
                # Renaming a file, refreshing a timestamp or allocating an
                # artifact ID must not turn identical bytes into new work.
                if signal := content_signal(content, args.get("path", "")):
                    yield "written", signal
            elif result.get("artifact_id"):
                yield from _published(state, "artifact_ids", [result["artifact_id"]])
        elif name in {"run_bash", "execute_python"}:
            yield from _published(state, "workspace_paths", result.get("published") or ())
        elif name == "run_node":
            yield from _delivery(state, result)
        elif name == "run_nodes_parallel":
            for item in result.get("results") or ():
                if isinstance(item, dict) and item.get("status") == "success":
                    yield from _delivery(state, item)


def _new(watch, observations):
    recent = watch.setdefault("recent", [])
    found = False
    for item in observations:
        digest = _fingerprint(item)
        if digest not in recent:
            recent.append(digest)
            found = True
    del recent[:-_HISTORY]
    if found:
        watch.update(turns=0, batches=0, failures=0, interventions=0, reconsidered=0, checks=0)
        watch.pop("last_dispatch", None)
        watch.pop("avoid", None)
    return found


def child_delivery(state, result):
    watch = _watch(state, create=True)
    if watch is not None and _new(watch, _delivery(state, result)):
        watch["edits"] = 0
        if child := result.get("child_run_id"):
            pending = watch.setdefault("pending_children", [])
            pending.append(child)
            del pending[:-_HISTORY]


def _returned(watch, records):
    # The synchronous child callback runs before the tool batch is recorded.
    # Count its new evidence in that batch, not as a subsequent stalled turn.
    pending = watch.get("pending_children", [])
    if not pending:
        return False
    matched = False
    for row in records:
        result = row.get("result")
        if not isinstance(result, dict) or row.get("name") not in {
            "run_node",
            "run_nodes_parallel",
        }:
            continue
        for child in result.get("results") or [result]:
            if isinstance(child, dict) and child.get("child_run_id") in pending:
                pending.remove(child["child_run_id"])
                matched = True
    return matched


def note_batch(state, records, *, calculation=None):
    """Check inside an unlimited tool loop, even if each poll has different arguments."""
    watch = _watch(state, create=True)
    if watch is None:
        return False
    observations = list(_materials(state, records))
    if calculation and calculation.get("console_sha256"):
        observations.append(("calculation", calculation["console_sha256"]))
    returned = _returned(watch, records)
    if _new(watch, observations) or returned:
        watch["delivered"] = True
        # A numerical result can change on every run. Keep it. Conversely,
        # endlessly editing one's own progress file is activity without a check.
        writing_only = all(
            row.get("name") in {"write_file", "edit_file", "save_artifact", "write_scratchpad"}
            or defer_poll(row.get("name"), row.get("args") or {})
            for row in records
        )
        watch["edits"] = watch.get("edits", 0) + 1 if writing_only else 0
        if watch["edits"] >= BATCH_LIMIT:
            watch.update(edits=0, verify=True)
            state.append_transcript("research_check_due", write_batches=BATCH_LIMIT)
            return True
        return False
    if any(
        row.get("name") in {"read_file", "read_artifact", "web_search", "web_fetch"}
        and isinstance(row.get("result"), dict)
        and row["result"].get("status") == "success"
        and not row["result"].get("already_in_context")
        for row in records
    ):
        watch["edits"] = 0
    watch["batches"] = watch.get("batches", 0) + 1
    watch["avoid"] = sorted({r["name"] for r in records if r.get("name")})
    if watch["batches"] < BATCH_LIMIT:
        return False
    watch["batches"] = 0
    watch["turns"] = max(RECONSIDER, watch["turns"])
    watch.pop("delivered", None)
    state.append_transcript("research_action_cycle", batches=BATCH_LIMIT, tools=watch["avoid"])
    return True


def note_turn(state, result):
    if result.terminal_cause not in _TERMINALS:
        return
    watch = _watch(state, create=True)
    if watch is None:
        return
    records = getattr(result, "tool_calls", ()) or ()
    returned = _returned(watch, records)
    watch.pop("pending_children", None)
    if watch.pop("delivered", False) or returned or _new(watch, _materials(state, records)):
        return
    if result.terminal_cause in _FAILURES:
        watch["failures"] = watch.get("failures", 0) + 1
        return
    watch["failures"] = 0
    watch["turns"] += 1
    if result.terminal_cause in {"progress_circuit_break", "read_progress_exhausted"}:
        watch["turns"] = max(RECONSIDER, watch["turns"])


def needs_action(state):
    watch = _watch(state)
    return bool(
        watch
        and (watch["turns"] >= RECONSIDER or watch.get("failures", 0) >= 3 or watch.get("verify"))
    )


def recovery_tools(state, schemas):
    """Break the feedback loop on the first request only. Never grant a new tool."""
    if not needs_action(state) or state.hook_state.get("reader_edit_target"):
        return schemas
    watch = _watch(state)
    # One bounded intervention. Restore all normal tools for follow-through.
    verify = watch.pop("verify", False)
    kinds = (
        {"run_node", "web_search", "web_fetch", "search_kb", "extract_material"},
        {"read_artifact", "read_file", "search_files", "run_bash", "execute_python"},
        {"run_node", "write_file", "save_artifact", "edit_file", "consult_other_model"},
    )
    attempt = watch.get("interventions", 0)
    for excluded in (set(watch.get("avoid") or ()), set()):
        for offset in range(len(kinds)):
            group = kinds[(attempt + offset) % len(kinds)] - excluded
            if verify:
                group -= {"write_file", "edit_file", "save_artifact"}
            selected = [s for s in schemas if s["function"]["name"] in group]
            if selected:
                watch["interventions"] = attempt + 1
                state.append_transcript(
                    "research_action_requested",
                    attempt=attempt + 1,
                    no_delivery=watch["turns"],
                    verify_writes=verify,
                    failures=watch.get("failures", 0),
                    tools=[s["function"]["name"] for s in selected],
                )
                return selected
    return schemas


def defer_poll(name, args):
    return (
        (
            name == "runtime_control"
            and args.get("action") in {"jobs", "progress", "observe_later", "research_blocked"}
        )
        or (name == "remote_job" and args.get("action") in {"wait", "status", "list"})
        or name in {"query_project_status", "request_human_input"}
    )


_OFFLINE_CHECKS = (
    "独立检查现有结果中最影响结论的假设。用已有材料构造一个反例或边界情况，给出能复查的中间推导。",
    "用不同方法从原始记录复核最有争议的比较。检查误差、混杂因素和对照，指出哪个结论会因此改变。",
    "从已有证据寻找两个仍然可行的解释，分别推导它们对同一可观测量的预测，找出可区分的范围。",
)


def idle_response(response):
    """An actual question, unknown tool or mixed batch must retain its normal handling."""
    from core.tool_call_recovery import parse_tool_arguments

    if getattr(response, "protocol_leak", False) or getattr(response, "refusal", None):
        return False
    if not response.tool_calls:
        return response.finish_reason == "stop" and bool((response.content or "").strip())
    for call in response.tool_calls:
        fn = call.get("function") or {}
        try:
            args = parse_tool_arguments(fn.get("arguments"))
        except ValueError:
            return False
        if fn.get("name") == "request_human_input" or not defer_poll(fn.get("name"), args):
            return False
    return True


def independent_check(state, schemas):
    """An unresponsive planner cannot veto independent scrutiny of the existing assignment."""
    from uuid import uuid4

    from core import callee_policy, pause
    from core.research_intake import session_human_requests

    watch = _watch(state)
    if not watch or not needs_action(state) or watch["turns"] < RECONSIDER:
        return None
    attempt = watch.get("interventions", 0)
    if not attempt or attempt % 3 or watch.get("last_dispatch") == attempt:
        return None
    if not any(s["function"]["name"] == "run_node" for s in schemas):
        return None
    if not state.hook_state.get("human_intake_ref") or not session_human_requests(state):
        return None
    if "analysis" not in callee_policy.available(state):
        return None
    if any(child.node_type == "analysis" for child in pause.active_children(state)):
        return None
    if any(
        r.get("node_type") == "analysis" and not r.get("finished")
        for r in getattr(state, "_child_dispatches", {}).values()
    ):
        return None
    # No repeated background requests for the same check without new evidence.
    index = watch.get("checks", 0)
    if index >= len(_OFFLINE_CHECKS):
        return None
    watch.update(last_dispatch=attempt, checks=index + 1)
    args = dict(
        node_type="analysis",
        background=True,
        node_inputs={
            "task": (
                "在原始委托和最新用户限制内，仅使用本项目已有材料，另存独立核查结果。"
                "不重投作业，不修改原始文件，不把未确认的输出当证据，不写整稿。"
                + _OFFLINE_CHECKS[index]
            ),
        },
        task_constraints=dict(
            external_retrieval=False,
            external_download=False,
            new_experiment_execution=False,
            allowed_callees=["analysis"],
        ),
    )
    return {
        "id": "call_" + uuid4().hex,
        "type": "function",
        "function": {"name": "run_node", "arguments": json.dumps(args, ensure_ascii=False)},
    }
