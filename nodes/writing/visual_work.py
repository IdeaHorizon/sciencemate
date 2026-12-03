"""One visible, durable final-document pixel operation for the actual author.

This runtime entry never fabricates provider tool calls, approves a manuscript,
compiles a PDF or repeats an uncertain paid request. A later layout revision is
separate actual work with a separate phase key.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from core import cancellation
from core.conversation_store import write_snapshot
from core.job_wait import check_cancelled
from core.runtime_phase import _pending_provider, current
from core.secrets import redact
from shared.lib import filelock
from shared.tools.library.visual_source import _remember

from .tools import w_visual

_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _owner(state):
    return {"run_id": state.run_id, "node_type": state.node_type,
            "project_id": state.project_id, "session_id": state.session_id}


def _observed(state, subject):
    # The document digest and the full-page pixels identify what the author saw
    # through either visual tool. Crops remain useful observations of a region.
    rows, errors = w_visual.verified_author_visuals(state, subject)
    pages = sorted({image["page"] for row in rows for image in row.get("images") or []
                    if image.get("crop") is None and isinstance(image.get("page"), int)
                    and 1 <= image["page"] <= subject["pages"]})
    return pages, rows, errors


def _unknown(phase_key, subject, reason):
    return {"status": "unknown", "completed": False, "do_not_resubmit": True,
            "continuation": "return_observation",
            "recorded_subject": subject, "pages_observed": [],
            "pages_unobserved": list(range(1, subject["pages"] + 1)) if subject else [],
            "whole_document_observed": False, "error": reason,
            "runtime_phase": {"origin": "runtime_phase", "phase_key": phase_key},
            "note": "No new visual request was issued. Keep the usable draft and this unverified scope."}


def _unconfirmed_document_requests(state, subject):
    """A new phase name is not evidence that old paid work never happened."""
    pending = []
    digest = subject["pdf_sha256"].removeprefix("sha256:")
    for path in sorted((Path(state.root) / "runtime_visual_phases").glob("*/phase.json")):
        try:
            phase = json.loads(path.read_text(encoding="utf-8"))
            intent = phase.get("intent") or {}
            if (phase.get("owner") != _owner(state)
                    or (intent.get("subject") or {}).get("pdf_sha256") != subject["pdf_sha256"]):
                continue
            result = phase.get("result")
            if (phase.get("intent_sha256") != _digest(intent) or result is None
                    or not isinstance(result, dict) or result.get("status") == "unknown"
                    or result.get("do_not_resubmit")):
                pending.append({"phase_path": str(path), "phase_key": intent.get("phase_key"),
                                "reason": "Original same-PDF phase has not confirmed its outcome"})
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    for path in sorted((Path(state.root) / "visual_inspections").glob("*/request.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
            invocation = request.get("invocation_identity") or {}
            if (invocation.get("origin") != "runtime_phase"
                    or invocation.get("owner_run_id") != state.run_id
                    or invocation.get("tool") != "inspect_manuscript"
                    or request.get("source_sha256") != digest):
                continue
            try:
                result = json.loads(path.with_name("result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = {}
            if (not isinstance(result, dict) or result.get("invocation_identity") != invocation
                    or not result.get("wire_request_sha256") or result.get("do_not_resubmit")
                    or result.get("status") == "unknown"):
                pending.append({"inspection_id": request.get("inspection_id"),
                                "request_path": str(path), "phase_key": invocation.get("phase_key")})
        except (OSError, ValueError, TypeError, AttributeError):
            # An unreadable request cannot identify a different current PDF.
            # Its owning phase still remains unknown through its own record.
            continue
    return pending


def _remaining_document_pages(count, observed):
    from itertools import chain
    seen = set(observed)
    selected = []
    for page in chain(range(1, min(count, 2) + 1), range(max(1, count - 1), count + 1), range(3, count + 1)):
        if page in seen:
            continue
        selected.append(page)
        seen.add(page)
        if len(selected) == 40:
            break
    return selected


async def inspect_final_document(state, phase_key):
    """Observe the actual current PDF once, or collect this operation's receipts.

    The Writing work adapter calls this explicit runtime entry after scientific
    revision, outside any provider exchange. No model-facing form is introduced.
    """
    check_cancelled(state)
    if state.node_type != "writing" or not isinstance(phase_key, str) or not phase_key.strip():
        raise ValueError("Final document work needs its actual Writing owner and explicit phase key")
    if _pending_provider(state) or current(state):
        return _unknown(phase_key, None, "An existing provider exchange or runtime phase retains execution ownership")
    try:
        subject = w_visual._subject(state)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"status": "unavailable", "completed": False, "whole_document_observed": False,
                "continuation": "return_observation",
                "pages_observed": [], "pages_unobserved": [],
                "runtime_phase": {"origin": "runtime_phase", "phase_key": phase_key},
                "error": f"No current actual PDF to inspect: {type(exc).__name__}: {exc}",
                "note": "No image or model request was made; actual source remains deliverable."}
    directory = Path(state.root) / "runtime_visual_phases" / _digest(phase_key)[:24]
    path = directory / "phase.json"
    key = (id(asyncio.get_running_loop()), str(Path(state.root).resolve()))
    lock = _LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        check_cancelled(state)
        try:
            with filelock.exclusive(directory.parent / "owner.lock", blocking=False):
                with cancellation.bind_run(state):
                    return await _inspect_owned(state, phase_key, subject, path)
        except filelock.LockHeld:
            return _unknown(phase_key, subject, "The original visual phase still has a live owner")


async def _inspect_owned(state, phase_key, subject, path):
    try:
        if w_visual._subject(state) != subject:
            return _unknown(phase_key, subject, "Actual PDF changed before this visual operation started")
    except (OSError, ValueError, TypeError, KeyError):
        return _unknown(phase_key, subject, "Actual PDF became unavailable before visual work started")
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = None
    except (OSError, ValueError) as exc:
        return _unknown(phase_key, subject, f"Original visual ownership record is unreadable: {type(exc).__name__}")
    if saved is not None:
        intent = saved.get("intent") if isinstance(saved, dict) else None
        if (not isinstance(intent, dict) or saved.get("schema_version") != 1
                or saved.get("owner") != _owner(state)
                or intent.get("phase_key") != phase_key or intent.get("subject") != subject
                or saved.get("intent_sha256") != _digest(intent)):
            return _unknown(phase_key, subject, "This visual phase cannot be rebound to different ownership or PDF bytes")
        result = saved.get("result")
        if result is not None:
            if not isinstance(result, dict) or saved.get("result_sha256") != _digest(result):
                return _unknown(phase_key, subject, "The original visual result cannot be authenticated")
            for batch in result.get("batches") or []:
                if batch.get("inspection_id"):
                    _remember(state, batch)
            observed, _, errors = _observed(state, subject)
            if not set(result.get("pages_observed") or []) <= set(observed):
                return _unknown(phase_key, subject, "The original sent pixels or provider receipt are no longer verifiable")
            _announce_finished(state, saved, path)
            return {**result, "reused_runtime_phase": True, "receipt_observations": errors}
    else:
        pending = _unconfirmed_document_requests(state, subject)
        if pending:
            result = _unknown(phase_key, subject,
                "The same actual PDF already has an unconfirmed runtime pixel request; a new phase key does not authorize automatic resubmission")
            observed, _, errors = _observed(state, subject)
            result.update(pages_observed=observed,
                pages_unobserved=sorted(set(range(1, subject["pages"] + 1)) - set(observed)),
                prior_unconfirmed_requests=pending, receipt_observations=errors)
            return result
        observed, rows, errors = _observed(state, subject)
        selected = _remaining_document_pages(subject["pages"], observed)
        intent = {"phase_key": phase_key, "origin": "runtime_phase", "subject": subject,
                  "arguments": w_visual._arguments(selected, "", 160, 12000), "batch_size": 2,
                  "prior_observed_pages": observed, "prior_receipts": rows,
                  "prior_receipt_observations": errors,
                  "limits": "At most 40 unseen pages per operation, including the opening and tail; uncovered pages remain explicit."}
        intent = redact(intent)
        saved = {"schema_version": 1, "owner": _owner(state), "intent": intent,
                 "intent_sha256": _digest(intent)}
        write_snapshot(path, saved)
        state.append_transcript("runtime_visual_phase_prepared", phase_key=phase_key,
            intent_sha256=saved["intent_sha256"], pdf_sha256=subject["pdf_sha256"],
            origin="runtime_phase", selected_pages=selected)
    for batch in intent["prior_receipts"]:
        _remember(state, batch)
    values = intent["arguments"]
    if values["pages"]:
        invocation = {"tool": "inspect_manuscript", "tool_call_id": None,
                      "origin": "runtime_phase", "owner_run_id": state.run_id,
                      "phase_key": phase_key, "intent_sha256": saved["intent_sha256"],
                      "arguments_sha256": _digest(values)}
        result = await w_visual._inspect_document_operation(state, invocation=invocation,
            call_id=None, **values, batch_size=intent["batch_size"])
    else:
        result = {"status": "success", "completed": True, "batches": [],
                  "observations": [], "reused_existing_observation": True}
    check_cancelled(state)
    observed, rows, errors = _observed(state, subject)
    try:
        unchanged = w_visual._subject(state) == subject
    except (OSError, ValueError, TypeError, KeyError):
        unchanged = False
    missing = sorted(set(range(1, subject["pages"] + 1)) - set(observed))
    complete = not missing and unchanged
    status = result.get("status") or "partial"
    if complete:
        status = "success"
    elif status == "success":
        status = "partial"
    report = {**result, "status": status,
              "completed": complete, "recorded_subject": subject,
              "recorded_subject_unchanged": unchanged, "pages_observed": observed,
              "render_binding_observation": w_visual._render_binding_observation(state),
              "pages_unobserved": missing, "whole_document_observed": complete,
              "batches": rows + [row for row in result.get("batches") or []
                                   if row.get("inspection_id") not in {r.get("inspection_id") for r in rows}],
              "receipt_observations": errors,
              "continuation": "return_observation",
              "runtime_phase": {"phase_key": phase_key, "origin": "runtime_phase",
                                "intent_sha256": saved["intent_sha256"]},
              "note": "Actual final-PDF pixel observations only. Unknown pages and concrete defects remain work for the same author; no scientific or export permission is granted."}
    if not complete and report["status"] == "success":
        report["status"] = "partial"
    saved["result"] = redact(report)
    saved["result_sha256"] = _digest(saved["result"])
    write_snapshot(path, saved)
    state.hook_state["writing_visual_inspection"] = saved["result"]
    _announce_finished(state, saved, path)
    return report


def _announce_finished(state, saved, path):
    if saved.get("finished_event_recorded"):
        return
    intent, report = saved["intent"], saved["result"]
    state.append_transcript("runtime_visual_phase_finished", phase_key=intent["phase_key"],
        intent_sha256=saved["intent_sha256"], pdf_sha256=intent["subject"]["pdf_sha256"],
        origin="runtime_phase", status=report["status"], pages_observed=report["pages_observed"],
        pages_unobserved=report["pages_unobserved"], subject_unchanged=report["recorded_subject_unchanged"])
    saved["finished_event_recorded"] = True
    write_snapshot(path, saved)
