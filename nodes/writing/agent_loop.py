"""One actual complete-paper owner over ordinary Core author work segments."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os

from core.agent_loop import LoopResult, run_loop as author_loop, _persist_messages_checkpoint
from core.conversation_store import render_context_change, write_snapshot, UnconfirmedToolOutcome
from core.llm import LLMMessage, framework_notice, is_framework_notice
from core.turn_budget import resolve_cap
from nodes.writing import project_replan, publication, work_owner


def _path(state):
    return state.root / "writing_execution.json"


def _load(state, owner, harness):
    try:
        work = json.loads(_path(state).read_text(encoding="utf-8"))
    except FileNotFoundError:
        used = next((r.get("turn", 0) for r in owner["scope_revisions"] if r.get("source") == "author"), 0)
        work = {"owner_digest": owner["accepted_digest"], "run_id": state.run_id,
            "stage": "author_draft", "used_turns": used,
            "original_cap": resolve_cap(mode_turns=harness.max_turns_for(state.hook_state.get("_request_mode")),
                                        env_default=os.environ.get("HARNESS_DEFAULT_MAX_TURNS"))}
        _save(state, work)
    if (not isinstance(work, dict) or work.get("owner_digest") != owner["accepted_digest"]
            or work.get("run_id") != state.run_id or type(work.get("used_turns")) is not int
            or work["used_turns"] < 0 or type(work.get("original_cap")) is not int):
        raise ValueError("Writing execution does not match its original task/turn allowance")
    calls = (work.get("candidate") or {}).get("tool_calls", [])
    for result in (work.get("stage_results") or {}).values():
        if "candidate_tool_calls_prefix" in result:
            length = result.pop("candidate_tool_calls_prefix")
            if type(length) is not int or not isinstance(calls, list) or not 0 <= length <= len(calls) or "tool_calls" in result:
                raise ValueError("Invalid Writing stage tool history in execution checkpoint")
            result["tool_calls"] = calls[:length]
    return work


def _save(state, work):
    # Stage receipts carry cumulative tool histories. Store an identical prefix
    # once, in this same atomic snapshot. Interrupted/divergent histories stay
    # inline and old snapshots can be read without migration.
    calls = (work.get("candidate") or {}).get("tool_calls")
    if isinstance(calls, list) and calls and work.get("stage_results"):
        stages = {}
        for stage, result in work["stage_results"].items():
            history = result.get("tool_calls")
            if isinstance(history, list) and history and len(history) <= len(calls) and history == calls[:len(history)]:
                result = {k: v for k, v in result.items() if k != "tool_calls"}
                result["candidate_tool_calls_prefix"] = len(history)
            stages[stage] = result
        work = {**work, "stage_results": stages}
    write_snapshot(_path(state), work)


def _finish_work(state, work, delta):
    work["stage"] = "done"
    if work.get("project_replan_decisions") and (work.get("delivery") or {}).get("status") == "success":
        for req in state.hook_state.get("upstream_rework_requests") or []:
            response = next((d for d in work["project_replan_decisions"] if d["source"] == req.get("scientific_source")), None)
            if response:
                req["author_returned_decision"] = {**response, "delivery_revision": work["delivery"].get("content_revision"),
                                                  "scientific_approval_implied": False}
    if delta and "action_start" in work:
        basis = work_owner.revision_action_stamp(state, delta)
        actions = work.setdefault("completed_actions", [])
        for stamp in (work.pop("action_start"), basis):
            if stamp and stamp not in actions:
                actions.append(stamp)
    _save(state, work)


def _candidate(result):
    return {key: getattr(result, key) for key in
        ("final_text", "turns", "tool_calls", "max_turns", "status", "terminal_cause", "terminal_kind", "cancel_meta")}


def _restore_candidate(work, messages):
    return LoopResult(**work["candidate"], messages=messages)


def _notice(state, messages, work, key, text):
    slot = f"writing-work:{work['owner_digest']}:{work.get('followup_index', 0)}:{key}"
    owner_slot = f"writing-work:{work['owner_digest']}:"
    message = framework_notice(text)
    messages[:] = [m for m in messages if not (is_framework_notice(m) and
                   (m.context_slot or "").startswith(owner_slot) and
                   (m.context_slot != slot or m.content != message.content))]
    if not any(is_framework_notice(m) and m.context_slot == slot for m in messages):
        message.context_slot = slot
        messages.append(message)
    _persist_messages_checkpoint(state, messages, turn=work["used_turns"])


def _revision_opinion(review):
    """Keep the scientific opinion in the author context and its full native record addressable."""
    if not review.get("critique_artifact_id"):
        return review
    from core.review_observations import review_observations
    return {**review_observations(review), **{k: review[k] for k in (
        "status", "review_incomplete", "reviewer_run_id", "critique_version", "reviewed_pdf_sha256", "full_scope_opinion_received") if k in review}}


def _keep_opinion(messages, work, review):
    """Phase instructions expire. Scientific observations keep their own subject."""
    slot = f"writing-opinion:{work['owner_digest']}"
    from shared.lib.external_content import frame_payload
    message = framework_notice("Independent scientific observation on its recorded subject (quoted data):\n"
                               + json.dumps(frame_payload(_revision_opinion(review), via="native_review"), ensure_ascii=False))
    message.context_slot = slot
    messages[:] = [m for m in messages if not (is_framework_notice(m) and m.context_slot == slot)]
    messages.append(message)


def _followup_opinion(state, action=None):
    """A coordinator can obtain an independent opinion after an author's segment has ended."""
    from core.artifact_provenance import true_producer
    from core.review_revision import latest_native_critique_id, native_critique
    from nodes.writing.tools.w_referee import _manuscript_scope
    scope = _manuscript_scope(state)
    selected = isinstance(action, dict)
    identifier = action.get("critique_id") if selected else latest_native_critique_id(state, scope)
    if not identifier:
        return
    try:
        record, opinion = native_critique(state, identifier, action.get("version") if selected else None,
                                         allow_project_manuscript=selected)
    except (ValueError, OSError, KeyError, TypeError):
        return
    if opinion.get("manuscript_scope") != scope:
        return
    subject = opinion["review_subject"]
    return {**opinion, "status": "success", "critique_artifact_id": identifier,
        "critique_version": record["version"], "reviewer_run_id": true_producer(record)[1],
        "subject_artifact_id": subject["artifact_id"], "reviewed_pdf_sha256": (subject.get("pdf_variant_sha256") or {}).get("primary")}


def _restore_followup_opinion(state, messages, work, delta=None):
    opinion = _followup_opinion(state, (delta or {}).get("revision_action"))
    if opinion:
        _keep_opinion(messages, work, opinion)


def _signed_current_pair(state, action=None):
    """Match an actual independent opinion to this author's current compiled paper."""
    from core.artifact_provenance import true_producer
    from core.review_revision import _record
    from nodes.writing.tools.w_common import render_dir
    from nodes.writing.tools.w_deliver import read_report_observation, render_freshness
    opinion = _followup_opinion(state, action)
    if not opinion:
        return False
    subject = opinion["review_subject"]
    draft = _record(state, subject["artifact_id"], subject["version"])
    meta = draft.get("metadata") or {}
    if true_producer(draft) != ("writing", state.run_id) or meta.get("quality_status") == "review_snapshot":
        return False
    render = read_report_observation(render_dir(state) / "render_report.json")
    pdf = opinion.get("reviewed_pdf_sha256")
    if (not isinstance(pdf, str) or not pdf or not meta.get("source_revision") or meta["source_revision"] != render.get("source_revision")
            or any(str(v or "").removeprefix("sha256:") != pdf.removeprefix("sha256:")
                   for v in (meta.get("pdf_sha256"), render.get("pdf_sha256"))) or render_freshness(state, render)):
        return False
    return opinion


def _reviewed_draft_needs_author(state, work):
    """A revision assignment can arrive after the previous external read."""
    from core.runtime_phase import load
    from nodes.writing.tools.w_referee import _settle_previous_review
    if work["stage"] != "final_argument":
        return False
    phase = f"final_argument:{work.get('followup_index', 0)}:read:{work.get('repair_index', 0)}"
    if phase in load(state)["phases"]:
        return False
    opinion = _signed_current_pair(state)
    if not opinion or (opinion.get("recommended_action") or {}).get("action") != "revise":
        return False
    active = state.hook_state.get("writing_active_review")
    if active and not _settle_previous_review(state, active):
        return False
    return opinion


def _interrupted_argument_review(state, work):
    if work["stage"] != "final_argument":
        return False
    from core.runtime_phase import load
    key = f"final_argument:{work.get('followup_index', 0)}:read:{work.get('repair_index', 0)}"
    phase = load(state)["phases"].get(key) or {}
    return (phase.get("result") or {}).get("status") == "cancelled"


def _unchanged_followup_opinion(state, work, delta):
    """Only suppress an automatic reread when the author, sources and prior PDF still match."""
    if not delta or not work.get("action_start") or delta.get("review_timing") == "current_subject":
        return None
    if delta.get("review_request") or not (delta.get("revision_action") or work_owner.scientific_handback(state, delta)):
        return None
    if work["action_start"] != work_owner.revision_action_stamp(state, delta):
        return None
    return _signed_current_pair(state, delta.get("revision_action"))


def _layout_observations(report):
    """Give the author the actual findings and their scope. Keep transport receipts on disk."""
    summary = {key: report[key] for key in (
        "status", "pages_observed", "pages_unobserved", "recorded_subject", "observations",
        "render_binding_observation", "receipt_observations", "inspection_path",
        "do_not_resubmit", "error", "note") if key in report}
    summary["batches"] = []
    for batch in report.get("batches") or []:
        entry = {key: batch[key] for key in (
            "completed", "inspection_path", "observations", "error", "data_note") if key in batch}
        entry["images"] = [{key: image[key] for key in ("page", "crop") if key in image}
                           for image in batch.get("images") or []]
        summary["batches"].append(entry)
    if len(json.dumps(summary, ensure_ascii=False)) > 9000:
        from nodes.writing.hooks import _bounded_navigation
        # Keep both ends of the paper. Each observation links to its actual
        # inspection, including observations not quoted in this small window.
        batches = summary["batches"]
        summary["batch_count"] = len(batches)
        summary["batches"] = [_bounded_navigation(b, string_limit=420) for b in
                              (batches if len(batches) <= 6 else [*batches[:3], *batches[-3:]])]
        for key in ("observations", "render_binding_observation", "receipt_observations"):
            if key in summary:
                summary[key] = _bounded_navigation(summary[key], string_limit=320)
    return summary


def _defer_project_change(state, work, assessment):
    proposal = assessment.get("project_replan")
    if not proposal:
        return False
    source = project_replan.source_ref(assessment)
    handled = next((d for d in work.get("project_replan_decisions", []) if d["source"] == source), None)
    if handled:
        assessment["coordinator_decision"] = handled
        return False
    work["project_replan"] = {**proposal, "source": source, "resume_stage": work["stage"]}
    if assessment.get("author_declared_provisional"):
        work["project_replan"]["author_declared_provisional"] = True
    if assessment.get("direction_choice"):
        work["project_replan"]["direction_choice"] = assessment["direction_choice"]
    work["stage"] = "awaiting_project_decision"
    _save(state, work)
    return True


def _assessment_view(assessment, *, state=None):
    if not assessment:
        return assessment
    view = assessment
    if len(json.dumps(assessment, ensure_ascii=False)) > 5000:
        from nodes.writing.hooks import _bounded_navigation
        view = {key: _bounded_navigation(assessment[key], string_limit=1000) for key in (
            "status", "child_run_id", "child_status", "final_text_preview", "summary", "all_child_artifacts",
            "assessment_status", "assessment_record", "author_declared_provisional", "coordinator_decision",
            "child_execution_status", "review_status", "failure_human", "reason", "error", "note") if key in assessment}
    if state is not None and assessment.get("assessment_status") == "recorded":
        from shared.lib.scientific_assessments import pinned_assessment
        from core.artifact_provenance import true_producer
        record = pinned_assessment(state, assessment.get("assessment_record"))
        if (record and (record.get("metadata") or {}).get("parent_run_id") == state.run_id
                and true_producer(record) == ("analysis", assessment.get("child_run_id"))):
            from shared.lib.external_content import frame_payload
            body = record["content"]
            view = {k: v for k, v in view.items() if k not in ("summary", "final_text_preview")}
            # The registry pins the entire report for paged reads. Include the
            # actual decision, instead of substituting the child's final chat.
            view["analysis_opinion"] = frame_payload({
                "text": body[:12000], "truncated": len(body) > 12000,
                "read": {"artifact_id": record["id"], "version": record["version"]},
            }, via="analysis_report")
    return view


async def _prior_full_scope_opinion(state):
    """Recover the work actually reported on a previous full-scope request."""
    from core.artifact_provenance import true_producer
    from nodes.writing.tools.w_deliver import read_native_critique
    for row in reversed(state.list_artifacts("review_critique")):
        record = state.read_artifact(row["id"]) or {}
        subject_id = ((record.get("metadata") or {}).get("review_subject") or {}).get("artifact_id")
        subject = state.read_artifact(subject_id) if subject_id else None
        metadata = (subject or {}).get("metadata") or {}
        if (metadata.get("snapshot_for_run_id") != state.run_id
                or (metadata.get("review_request") or {}).get("kind") != "full"
                or true_producer(subject) != (state.node_type, state.run_id)):
            continue
        producer, child_id = true_producer(record)
        if producer != "_reviewer":
            continue
        from nodes.writing.tools.w_referee import _subject_freshness
        from nodes.writing.tools.w_deliver import review_evidence_manifest
        binding = metadata.get("source_binding") or metadata.get("render_binding")
        evidence = metadata.get("evidence_manifest")
        if (not binding or _subject_freshness(state, binding) or not evidence
                or review_evidence_manifest(state, baseline=evidence)["revision"] != evidence.get("revision")):
            continue
        result = await read_native_critique(state, child_id, row["id"], subject_id)
        if result.get("status") == "success":
            native = result["native"]
            feedback = {key: native[key] for key in ("summary", "verdict", "concerns", "unverified_checks",
                "review_scope", "review_request", "recommended_action", "revision_review", "final_claim_checks",
                "final_claim_coverage", "visual_inspections", "unbound_observations", "published_findings") if key in native}
            return {**feedback, "status": "success", "critique_artifact_id": row["id"], "subject_artifact_id": subject_id,
                "review_incomplete": (record.get("metadata") or {}).get("review_incomplete"),
                "reviewer_run_id": child_id,
                "full_scope_opinion_received": True,
                "note": "Previously submitted opinion on a full-scope request. Its findings describe the recorded version and the scope the reviewer actually assessed."}
    return None


async def _export_actual(state, work):
    from nodes.writing.tools.w_deliver import _submit_manuscript
    final_export = work["stage"] == "export"
    attempt = work.get("followup_index", 0)
    previous = work.get("delivery") or {}
    if final_export and previous.get("attempt") == attempt:
        if previous["status"] == "started":
            return {"status": "unknown", "do_not_resubmit": True,
                    "error": "The original manuscript export has no settled receipt."}
        return previous
    if final_export:
        work["delivery"] = {"attempt": attempt, "status": "started"}
        _save(state, work)
    verify = final_export and state.hook_state.get("_node_work_owner", {}).get("requested_pair", False)
    result = await _submit_manuscript(state, verified_pdf=verify,
        reason="Actual complete-writing owner output; scientific and visual observations remain separate.")
    if (result.get("status") in {"error", "timeout"} and result.get("outcome") != "unknown"
            and not result.get("do_not_resubmit")):
        # Changed source is usable; never attach the previous PDF to new text.
        failure = result.get("error") or "PDF build or independent rebuild timed out."
        result = await _submit_manuscript(state, source_only=True,
            reason="Current source retained; no current paired PDF is claimed.")
        if verify:
            result["pdf_verification_error"] = failure
    work["delivery"] = {key: result[key] for key in
        ("status", "delivery_format", "pdf_path", "source_path", "source_bundle_path", "known_gaps",
         "quality_status", "quality_status_basis", "author_stage_reference", "author_stage_applies_to_export",
         "review_status", "review_summary", "content_revision", "build_id", "revision_observation",
         "rebuild_verified", "pdf_verification_error", "error", "outcome", "do_not_resubmit",
         "staging_path", "process_tree_receipt") if key in result}
    if final_export:
        work["delivery"]["attempt"] = attempt
    if result.get("delivery_format") == "source_only":
        # Make the last actual paired bytes recoverable at cutoff, alongside
        # (and explicitly distinct from) the current uncompiled source.
        from pathlib import Path
        from .tools.w_common import paper_dir, worktree_root
        from .tools.w_deliver import file_sha
        try:
            preview = json.loads((state.root / "writing_compiled_preview.json").read_text(encoding="utf-8"))
            root = (worktree_root(state) or paper_dir(state).parent).resolve()
            if (preview.get("run_id") == state.run_id and all(
                    Path(preview[k]).resolve().is_relative_to(root) and preview.get(h)
                    and file_sha(preview[k]) == preview[h]
                    for k, h in (("pdf_path", "pdf_sha256"), ("source_bundle_path", "source_bundle_sha256")))):
                work["delivery"]["previous_compiled_preview"] = preview
        except (ValueError, OSError, KeyError, TypeError):
            pass
    _save(state, work)
    return result


async def export_at_research_deadline(state, harness):
    """Use remaining delivery time for the requested PDF, preserving source on timeout."""
    from core.research_deadline import ResearchTimeExpired, remaining, wall_window

    try:
        owner = work_owner.load_owner(state)
        if not owner or not _path(state).is_file():
            return
        work = _load(state, owner, harness)
        left = remaining(state, until="deadline_at")
        if left is not None and left > 0 and state.hook_state.get("_node_work_owner", {}).get("requested_pdf"):
            try:
                # Build the saved files using the normal cancellable compiler. Keep time
                # to register the actual pair or the source-only fallback after any failure.
                async with wall_window(state, until="deadline_at", reserve_seconds=min(5.0, left / 4)):
                    await _render_requested_pdf(state, work)
            except (ResearchTimeExpired, OSError, ValueError, KeyError, RuntimeError) as exc:
                state.append_transcript("writing_closeout_render_unavailable", error_type=type(exc).__name__)
        result = await _export_actual(state, work)
        state.append_transcript("writing_deadline_export", status=result.get("status"),
                                delivery_format=result.get("delivery_format"),
                                review_status=result.get("review_status"), error=result.get("error"))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        state.append_transcript("writing_deadline_export", status="unavailable", error=str(exc))


async def _render_requested_pdf(state, work):
    """Compile the author's saved source before inspecting or retaining a requested PDF."""
    if not state.hook_state.get("_node_work_owner", {}).get("requested_pdf"):
        return
    from core.tool_registry import execute
    from nodes.writing.tools.w_common import render_dir
    from nodes.writing.tools.w_deliver import read_report_observation, render_freshness
    from nodes.writing.tools.w_project import review_source_manifest
    from nodes.writing.tools.w_structure import structure_observation

    try:
        render = read_report_observation(render_dir(state) / "render_report.json")
        if not render_freshness(state, render):
            return
        structure = structure_observation(state)
        if not structure["body_characters_approx"] or structure["missing_sources"]:
            return
        revision = review_source_manifest(state)["revision"]
    except (OSError, ValueError, KeyError, UnicodeError) as exc:
        state.append_transcript("writing_delivery_render_unavailable", error=str(exc)[:400])
        return
    attempt = work.get("delivery_render_attempt") or {}
    if attempt.get("revision") == revision and attempt.get("status") != "success":
        return
    # Mark before dispatch. Recovery keeps an uncertain attempt observable
    # without issuing a duplicate compile for the identical working source.
    attempt = {"revision": revision, "status": "started"}
    work["delivery_render_attempt"] = attempt
    _save(state, work)
    outcome = await execute("render_manuscript", state)
    attempt.update({key: outcome.get(key) for key in ("status", "error", "pdf_sha256", "pages")})
    _save(state, work)
    state.append_transcript("writing_delivery_render", **attempt)


async def _retain_peer_candidate(state, work, reason):
    """Publish the actual paired draft at author handoff before a slow independent read."""
    from nodes.writing.tools.w_common import render_dir
    from nodes.writing.tools.w_deliver import (
        _submit_manuscript, read_report_observation, registered_render, render_freshness,
    )
    try:
        await _render_requested_pdf(state, work)
        report = read_report_observation(render_dir(state) / "render_report.json")
        if render_freshness(state, report):
            return {"status": "unavailable", "error": report.get("error") or "No current paired PDF"}
        previous = registered_render(state, report)
        return previous or await _submit_manuscript(state, reason=reason)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"}


async def _stop_failed_owner(state, work, result):
    """A real Core failure is terminal, not a new segment's allowance."""
    work["candidate"] = _candidate(result)
    work["stage"] = "stopped"
    work["stopped_cause"] = result.terminal_cause
    _save(state, work)
    try:
        if result.terminal_cause == "provider_void":
            await _render_requested_pdf(state, work)
        await _export_actual(state, work)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        work["delivery"] = {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"}
        _save(state, work)
    state.append_transcript("writing_work_stopped", owner_digest=work["owner_digest"],
        terminal_cause=result.terminal_cause, used_author_turns=work["used_turns"],
        ordinary_core_failure_preserved=True, new_model_work_scheduled=False,
        delivery=work.get("delivery"))
    return result


async def _visual(state, key):
    # The integrated production candidate must include this real observation
    # service. Its absence is disclosed; no imaginary page or approval is made.
    try:
        from nodes.writing.visual_work import inspect_final_document
    except ImportError as exc:
        return {"status": "unavailable", "visual_status": "unverified", "error": str(exc)}
    return await inspect_final_document(state, phase_key=key)


async def _last_visual(state, work):
    first = work.get("final_visual") or {}
    if first.get("status") == "unknown" or first.get("do_not_resubmit"):
        from nodes.writing.tools.w_visual import _subject
        try:
            current = _subject(state)
        except (OSError, ValueError, TypeError, KeyError):
            current = None
        if current == first.get("recorded_subject"):
            return {**first, "reused_unconfirmed_observation": True,
                "note": "Same final PDF still has an unconfirmed read-only visual request; no automatic repeat was sent."}
    return await _visual(state, f"final_document_after_layout:{work.get('followup_index', 0)}")


_SCIENCE_STAGES = {"final_argument", "verify_repair", "verify_layout", "final_assessment", "final_repair"}


async def _consult_review(harness, state, messages, llm, work):
    """Initial and final reads share routing and recovery, keeping their original phase keys."""
    from nodes.writing.scientific_consultation import assess_reported_science

    final = work["stage"] == "final_assessment"
    key = (f"final_assessment:{work.get('followup_index', 0)}:{work['repair_index']}"
           if final else "scientific_consultation")
    assessment = await assess_reported_science(state, owner_digest=work["owner_digest"],
        review=work["final_scientific_read" if final else "scientific_read"], phase_key=key)
    if assessment.get("status") == "pause":
        from core.node_continuation import pause_parent
        return pause_parent(harness, state, messages, llm, assessment, turn=work["used_turns"])
    if assessment.get("status") == "unknown" or assessment.get("do_not_resubmit"):
        raise UnconfirmedToolOutcome("The original scientific consultation is still outstanding")
    work["final_assessment" if final else "scientific_assessment"] = assessment
    work["stage"] = "final_repair" if final else "author_revision"
    _save(state, work)


async def _final_science(harness, state, messages, llm, work):
    while work["stage"] in _SCIENCE_STAGES:
        if work["stage"] in {"final_argument", "verify_repair", "verify_layout"}:
            from nodes.writing.tools.w_referee import _runtime_referee_review
            from nodes.writing.scientific_consultation import (
                analysis_question, disputed_evidence, local_revision_findings, revision_questions,
            )
            verifying = work["stage"] != "final_argument"
            cycle = work.get("followup_index", 0)
            phase = f"final_argument:{cycle}:{'verify' if verifying else 'read'}:{work.get('repair_index', 0)}"
            if work["stage"] == "verify_layout":
                phase += ":layout"
            prior_full = any(
                opinion and opinion.get("full_scope_opinion_received") and opinion.get("review_incomplete") is False
                for opinion in (work.get("scientific_read"), work.get("final_scientific_read"))
            )
            review = await _runtime_referee_review(
                state, owner_digest=work["owner_digest"], phase_key=phase, prior_full_opinion=prior_full,
            )
            if review.get("status") == "pause":
                from core.node_continuation import pause_parent
                return pause_parent(harness, state, messages, llm, review, turn=work["used_turns"])
            if review.get("status") == "unknown" or review.get("do_not_resubmit"):
                raise UnconfirmedToolOutcome("Final scientific read has an outstanding native reviewer")
            work["final_scientific_read"] = review
            _keep_opinion(messages, work, review)
            from nodes.writing.tools.w_deliver import read_native_critique
            identifier = review.get("critique_artifact_id")
            observed = (await read_native_critique(state, review["reviewer_run_id"], identifier,
                        review["subject_artifact_id"]) if identifier and review.get("status") == "success" else {})
            native = observed["native"] if observed.get("status") == "success" else {}
            issues = (revision_questions(native, {**observed["artifact"], "id": identifier},
                                         include_unassessed_previous=True) if native else [])
            grounds = disputed_evidence(native)
            prior_grounds = set(work.get("addressed_evidence") or [])
            # The first read already went to Analysis and this author. A second
            # observation of those identical bytes is not another work order.
            reviewed_before = identifier and identifier == (work.get("scientific_read") or {}).get("critique_artifact_id")
            work["final_reported_questions"] = issues
            raised = [r for r in issues if not r.get("unassessed_in_current_review")]
            # Layout edits can introduce a new scientific dispute. Only another
            # verification of an already handled repair needs new evidence.
            after_repair = work["stage"] == "verify_repair"
            question = analysis_question(native)
            work["stage"] = work.get("after_final_science", "export")
            if ((raised or question) and not reviewed_before
                    and (not after_repair or grounds - prior_grounds)
                    and not work.get("author_allowance_exhausted")):
                work["stage"] = "final_assessment" if question else "final_repair"
                work.pop("final_assessment", None)
                work["addressed_evidence"] = sorted(prior_grounds | grounds)
                work["repair_index"] = work.get("repair_index", 0) + 1
            elif (not after_repair and not reviewed_before and not raised
                  and not work.get("author_allowance_exhausted")
                  and work.get("editorial_repair_cycle") != cycle):
                findings = local_revision_findings(native)
                if findings:
                    work["editorial_repair_cycle"] = cycle
                    work["repair_index"] = work.get("repair_index", 0) + 1
                    work["stage"] = "final_repair"
                    work["final_assessment"] = {"status": "author_local", "critique_artifact_id": identifier,
                                                "findings": findings}
            _save(state, work)
        if work["stage"] == "final_assessment":
            paused = await _consult_review(harness, state, messages, llm, work)
            if paused is not None:
                return paused
        if work["stage"] == "final_repair":
            assessment = work.get("final_assessment") or {}
            if _defer_project_change(state, work, assessment):
                return project_replan.pending_result(state, work, messages)
            if assessment.get("status") == "author_local":
                _notice(state, messages, work, f"editorial_repair:{work['repair_index']}",
                    "Address the following current independent findings together. Edit all affected passages or give a specific evidence-based rebuttal. Leave any remaining disagreement visible.\n"
                    + json.dumps({"critique_artifact_id": work["final_assessment"]["critique_artifact_id"],
                                  "current_concern_ids": [r.get("concern_id") for r in work["final_assessment"]["findings"]]},
                                 ensure_ascii=False))
            else:
                _notice(state, messages, work, f"final_repair:{work['repair_index']}",
                "Read the independent final opinion, Analysis response and any linked coordinator decision and reassessment. Correct each supported objection "
                "through the actual manuscript, or retain a claim with its specific evidence. Disclose remaining "
                "limitations. Reuse the calculations already verified by Analysis. Save the revised pair. Actual Analysis response:\n" + json.dumps(_assessment_view(assessment, state=state), ensure_ascii=False))
            result = await _segment(harness, state, messages, llm, work)
            if work["stage"] == "awaiting_project_decision":
                return result
            if result is not None and result.status in {"paused", "cancelled"}:
                return result
            if result is not None and result.terminal_kind == "failure":
                return await _stop_failed_owner(state, work, result)
            await _render_requested_pdf(state, work)
            if work.get("after_final_science", "export") == "export":
                # An older checkpoint may already have inspected the pre-repair PDF.
                work["after_final_science"] = "final_observation"
            work["stage"] = "verify_repair"
            _save(state, work)
    return None


async def _segment(harness, state, messages, llm, work):
    stage = f"{work['stage']}:{work.get('followup_index', 0)}"
    if work["stage"] == "final_repair":
        stage += ":" + str(work.get("repair_index", 0))
    if work["stage"] == "author_draft" and work.get("draft_attempt"):
        stage += f":continue:{work['draft_attempt']}"
    if work.get("manual_replan_epoch"):
        stage += ":project_decision:" + str(work["manual_replan_epoch"])
    saved_result = (work.get("stage_results") or {}).get(stage)
    # A stop belongs to the interrupted execution. The Core still owns live
    # cancellation and side-effect reconciliation when a later user request
    # resumes this same author. An interrupted phase never finished its work.
    incomplete = {"paused", "cancelled"}
    if saved_result and saved_result.get("status") not in incomplete:
        return LoopResult(**saved_result, messages=messages)
    identity = {"request_identity": work["owner_digest"], "stage": stage}
    receipt = state.hook_state.get("_core_segment_receipt") or {}
    recovered = (receipt.get("segment") == identity and (receipt.get("result") or {}).get("status") not in incomplete
                 and (receipt.get("result") or {}).get("turns", -1) >= work["used_turns"])
    cap = work["original_cap"]
    if not recovered and cap > 0 and work["used_turns"] >= cap:
        if not work.get("author_allowance_exhausted"):
            observation = "Original finite author allowance exhausted; unfinished requested work remains disclosed and no new segment allowance was granted."
            work.setdefault("work_observations", []).append(observation)
            previous = work.get("candidate") or {}
            work["candidate"] = _candidate(LoopResult(
                final_text=(previous.get("final_text") or "Existing draft retained.") + "\n" + observation,
                turns=work["used_turns"], max_turns=cap, tool_calls=previous.get("tool_calls") or [],
                messages=messages, terminal_cause="turn_cap"))
            work["author_allowance_exhausted"] = True
        _save(state, work)
        return None
    actual = replace(harness, max_turns=cap, max_turns_by_mode={})
    from core.child_dispatch import checkpoint
    saved_segment = ((checkpoint(state) or {}).get("hook_state") or {}).get("_node_work_segment")
    state.hook_state["_node_work_segment"] = identity
    from core.agent_loop import recover_native_terminal
    from core.conversation_store import unresolved_tool_calls
    terminal = (recover_native_terminal(state, messages, since_turn=work["used_turns"])
                if saved_segment == identity and not recovered and not unresolved_tool_calls(messages) else None)
    yield_tools, result_flag = ("submit_manuscript",), "writing_segment_complete"
    if work["stage"] == "author_draft":
        yield_tools, result_flag = ("submit_manuscript", "render_manuscript"), ""
    elif work["stage"] == "delegated_author":
        yield_tools, result_flag = ("referee_review",), "full_scope_opinion_received"
        if saved_segment == identity and not recovered and not terminal:
            # Previous releases acknowledged the same dispatch with this older
            # key. Consume its existing batch once, without re-reading a paper.
            from core.agent_loop import _acknowledged_work_yield
            terminal = _acknowledged_work_yield(state, messages, yield_tools,
                start_turn=work["used_turns"], result_flag="whole_paper_read")
    yield_flags = {name: result_flag for name in yield_tools}
    if work["stage"] == "author_revision":
        # A changed, paired reader copy can enter the ordinary final review while
        # the shared clock still has the time this project's first reader used.
        yield_flags["render_manuscript"] = "timed_review_handoff"
    yield_flags["run_node"] = "project_decision_needed"
    yield_flags["consult_scientific_evidence"] = "project_decision_needed"
    if not recovered and not terminal and saved_segment != identity and not unresolved_tool_calls(messages):
        from yaml import YAMLError
        from .article_edit import offer
        try:
            offer(state, messages, stage, window=actual.max_context_tokens)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, YAMLError) as exc:
            # An unreadable draft or unavailable brief must never hide the files
            # or prevent a repair through the normal source tools.
            state.append_transcript("writing_editorial_context_unavailable", stage=stage,
                                    reason=type(exc).__name__)
    result = (LoopResult(**receipt["result"], messages=messages) if recovered else terminal or
              await author_loop(actual, state, messages, llm, start_turn=work["used_turns"],
                yield_after_tools=tuple(yield_flags),
                recover_tool_yield=saved_segment == identity,
                yield_result_flag=yield_flags))
    work["used_turns"] = max(work["used_turns"], result.turns)
    if result.status != "paused":
        previous = (work.get("candidate") or {}).get("tool_calls") or []
        result = replace(result, tool_calls=previous + result.tool_calls)
        work["candidate"] = _candidate(result)
    work.setdefault("stage_results", {})[stage] = _candidate(result)
    _save(state, work)
    _persist_messages_checkpoint(state, messages, turn=work["used_turns"])
    if result.terminal_cause == "node_work_yield":
        for call in reversed(result.tool_calls):
            value = call.get("result") or {}
            if (call.get("name") in {"run_node", "consult_scientific_evidence"}
                    and isinstance(value, dict) and value.get("project_decision_needed") is True):
                if _defer_project_change(state, work, value["scientific_replan_proposal"]):
                    work["project_replan"]["manual"] = True
                    _save(state, work)
                    return project_replan.pending_result(state, work, messages)
    return result


def _human_brief(requests):
    if not requests:
        return ""
    selected = requests[:1] + (requests[-1:] if len(requests) > 1 else [])
    return ("Recorded human request for this project session, in chronological order "
            "(full text and provenance in writing_owner.json):\n"
            + json.dumps([{"source": row["source"], "text": row["text"]}
                          for row in selected], ensure_ascii=False)
            + "\nKeep the assigned scope, requested deliverables and research restrictions. Parent summaries "
              "and suggested analyses are working guidance. A scientific assertion in a delegation needs "
              "the same original evidence as a claim in the paper. If the sources disagree with it, use the sources. "
              "When a new computation is optional, decide from "
              "the evidence whether the paper needs it.\n")


def _bind_session_brief(state, owner, messages):
    """A coordinator's task can supply valuable context alongside a selected human brief."""
    accepted = owner["accepted"]
    inputs = accepted.get("original_node_inputs") or {}
    plan = inputs.get("writing_work") or {}
    requests = accepted.get("human_requests") or []
    if not isinstance(plan, dict) or plan.get("brief_source") != "session_request" or not requests:
        return False
    # The owner stores a redacted projection. Never attribute a replacement
    # string to the user, or fetch raw secret bytes to reconstruct the text.
    if any(hashlib.sha256(row["text"].encode()).hexdigest() != row["text_sha256"] for row in requests):
        return False
    originals = []
    for row in requests:
        slot = f"writing-intake:{owner['accepted_digest']}:{row['index']}:{row['text_sha256']}"
        if not any(m.origin == "caller" and m.context_slot == slot and m.content == row["text"] for m in messages):
            originals.append(LLMMessage(role="user", content=row["text"], origin="caller", context_slot=slot))
    if originals:
        first_exchange = next((i for i, m in enumerate(messages) if m.role in {"assistant", "tool"}), len(messages))
        render_context_change(state, messages, [*messages[:first_exchange], *originals, *messages[first_exchange:]],
                              turn=state.hook_state.get("_current_turn", 0), source="writing_session_intake")
    return True


def _handback_can_start(state, messages):
    from core.conversation_store import unresolved_tool_calls
    from core.runtime_phase import load
    if unresolved_tool_calls(messages):
        return False
    return not any(p.get("result") is None and (p.get("dispatch") or p.get("waiting"))
                   for p in load(state)["phases"].values())


async def run_loop(harness, state, messages, llm):
    owner = work_owner.accept_owner(state)
    requests = owner["accepted"].get("human_requests") or []
    if work_owner.effective_scope(state, owner) != "complete_manuscript":
        requests = requests[-1:]
        slot = f"writing-work:{owner['accepted_digest']}:delegated-brief"
        if requests and not any(message.context_slot == slot for message in messages):
            notice = framework_notice(_human_brief(requests) +
                "Use this as context for the delegated task. Deliver the assigned document, edit or inspection within its requested scope.")
            notice.context_slot = slot
            messages.append(notice)
        if work_owner.effective_scope(state, owner) != "unknown" or not requests:
            return await author_loop(harness, state, messages, llm)
        result = await author_loop(harness, state, messages, llm, yield_after_tools=("begin_manuscript",),
                                   yield_result_flag="manuscript_started")
        if result.terminal_cause != "node_work_yield":
            return result
        owner = work_owner.load_owner(state)
    has_human_brief = _bind_session_brief(state, owner, messages)
    inputs = owner["accepted"].get("original_node_inputs") or {}
    plan = work_owner.delivery_plan(state, owner)
    outputs = plan.get("requested_outputs")
    from core.task_constraints import load as load_task_constraints
    constraints = load_task_constraints(state)
    if (inputs.get("mode") == "reader_edition" and plan.get("material_paths")
            and ("_reviewer" in constraints.effective_disallowed_callees()
                 or (constraints.allowed_callees is not None and "_reviewer" not in constraints.allowed_callees))):
        # An explicitly author-only revision still uses the normal manuscript
        # publisher. The full research loop dispatches an independent peer by design.
        return await author_loop(harness, state, messages, llm)
    from core.tool_registry import list_tools_for_node
    requested_pdf = (isinstance(outputs, list) and "pdf" in outputs
                     and any(tool.name == "render_manuscript" for tool in
                             list_tools_for_node(harness.node_type, harness.tools, state=state)))
    state.hook_state["_node_work_owner"] = {"node_type": state.node_type,
        "request_identity": owner["accepted_digest"], "requested_pdf": requested_pdf,
        "requested_pair": requested_pdf and "source" in outputs,
        "latest_human_request_at": requests[-1].get("at") if requests else None}
    from core import callee_policy

    callee_policy.bind(state, harness)
    if requested_pdf:
        from .tools.w_render import recover_author_render
        await recover_author_render(state)
    work = _load(state, owner, harness)
    # The actual messages checkpoint may be newer than a phase transition.
    from core.child_dispatch import checkpoint
    saved = checkpoint(state) or {}
    if type(saved.get("turn")) is int:
        work["used_turns"] = max(work["used_turns"], saved["turn"])
    delta = (state.hook_state.get("node_inputs") or {}).get("writing_revision_delta")
    if work["stage"] == "awaiting_project_decision":
        pending = work["project_replan"]
        decision = (delta or {}).get("project_replan_decision")
        if not decision:
            return project_replan.pending_result(state, work, messages)
        try:
            applied = project_replan.decision_for(state, pending, decision)
        except ValueError as exc:
            return project_replan.pending_result(state, work, messages, error=str(exc))
        work.setdefault("project_replan_decisions", []).append(applied)
        work["action_start"] = work_owner.revision_action_stamp(state, delta)
        if pending.get("manual"):
            work["manual_replan_epoch"] = work.get("manual_replan_epoch", 0) + 1
            next_message = framework_notice("The project decision for this exact author and proposal is: " +
                json.dumps(applied, ensure_ascii=False) + ". Read the reassessment where present and apply it to the manuscript.")
            next_message.context_slot = "writing-project-decision:" + pending["source"]["artifact_id"]
            messages.append(next_message)
        work["stage"] = pending["resume_stage"]
        state.hook_state.pop("project_replan_handoff", None)
        _save(state, work)
        state.append_transcript("writing_project_decision_received", **applied)
    if delta:
        digest = hashlib.sha256(json.dumps(delta, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        reviewed_draft = _reviewed_draft_needs_author(state, work)
        # A new scientific assignment may arrive after a deadline interrupted
        # layout or export. That old presentation phase cannot own new science.
        handback = work_owner.scientific_handback(state, delta)
        late_stage = work["stage"] in {"layout_revision", "final_visual", "final_observation", "export",
                                       "publication_revision", "publication_handoff"}
        new_handback = bool(handback and ((late_stage and handback != work.get("accepted_scientific_handback"))
                                         or _interrupted_argument_review(state, work)))
        interrupted_handoff = new_handback and _handback_can_start(state, messages)
        if new_handback and not interrupted_handoff:
            work["queued_scientific_handback"] = handback
        can_revise = work["stage"] == "done" or reviewed_draft or interrupted_handoff
        stamp = work_owner.revision_action_stamp(state, delta) if can_revise else None
        legacy_repeat = ("completed_actions" not in work and work.get("last_followup_digest") == digest)
        if can_revise and not legacy_repeat and (not stamp or stamp not in work.get("completed_actions", [])):
            stage = "author_followup" if reviewed_draft or interrupted_handoff or work.get("scientific_read") else "author_draft"
            if handback:
                work["accepted_scientific_handback"] = handback
                work.pop("queued_scientific_handback", None)
            if interrupted_handoff:
                state.append_transcript("writing_scientific_handback_before_layout", previous_stage=work["stage"],
                                        handback=handback, author_run_id=state.run_id)
            work.update(stage=stage, last_followup_digest=digest, action_start=stamp,
                        followup_index=int(work.get("followup_index") or 0) + 1)
            if reviewed_draft:
                state.append_transcript("writing_revision_uses_deposited_opinion",
                    critique_artifact_id=reviewed_draft["critique_artifact_id"],
                    subject=reviewed_draft["review_subject"], new_reviewer_dispatched=False)
    _save(state, work)
    if work["stage"] == "stopped":
        stopped = _restore_candidate(work, messages)
        if "delivery" not in work:
            return await _stop_failed_owner(state, work, stopped)
        return stopped
    if work["stage"] == "author_followup":
        _restore_followup_opinion(state, messages, work, delta)
        from shared.lib.scientific_assessments import named_analysis_reports
        sources = named_analysis_reports(state, delta)
        _notice(state, messages, work, "author_followup",
            "The coordinator is continuing the original paper. The native independent opinion refers to its "
            "recorded version; compare it to the working manuscript and the original evidence. Treat proposed "
            "replacement numbers and interpretations as hypotheses to check. Address supported findings within "
            "the human brief, including consequences for prose and figures. Record a reason when an objection "
            "is rebutted or remains open. When a newer Analysis report disagrees with a prior peer remedy, "
            "compare their evidence before applying that remedy. Carry the resulting inference through every affected section. "
            "For explicitly assigned Analysis versions, submit_manuscript(scientific_responses=...) can record your actual current "
            "manuscript passage, evidence and reasoning independently of the old review comments. Test the inference, including "
            "internal inconsistencies in the assessment; agreement, partial disagreement, no change and unresolved are legitimate. "
            "Use the existing Analysis path if the disagreement survives. Once the coherent revision is saved, "
            "submit_manuscript(finish_author_segment=true) hands its paired files to independent review and final-page inspection. "
            "Current assignment's named native Analysis sources: " + json.dumps(sources, ensure_ascii=False))
        result = await _segment(harness, state, messages, llm, work)
        if work["stage"] == "awaiting_project_decision":
            return result
        if result is not None and result.status in {"paused", "cancelled"}:
            return result
        if result is not None and result.terminal_kind == "failure":
            return await _stop_failed_owner(state, work, result)
        opinion = _unchanged_followup_opinion(state, work, delta)
        if result and opinion:
            observation = {"subject": opinion["review_subject"], "prior_critique_id": opinion["critique_artifact_id"],
                           "prior_critique_version": opinion["critique_version"], "new_review_started": False}
            from .scientific_responses import current_observations
            from .tools.w_common import render_dir
            from .tools.w_deliver import read_report_observation
            unchanged = read_report_observation(render_dir(state) / "render_report.json")
            if coverage := current_observations(state, unchanged.get("source_manifest") or {}):
                observation["scientific_assignment_responses"] = coverage
            state.append_transcript("author_returned_unchanged_reviewed_manuscript", **observation)
            work["unchanged_followup"] = observation
            # A reasoned rebuttal may keep the existing paper. A model can also
            # simply have stopped. Preserve its answer without certifying a fix.
            result = replace(result, final_text=(
                "The author returned with the same compiled paper and scientific inputs. "
                "The existing independent opinion applies only to what it actually reviewed. "
                "No new revision or verification of a scientific repair was observed. "
                + json.dumps(observation, ensure_ascii=False) + "\nAuthor's answer:\n" + result.final_text))
            work["candidate"] = _candidate(result)
            _finish_work(state, work, delta)
            return result
        work["stage"] = "final_visual"
        _save(state, work)
    while work["stage"] in {"author_draft", "delegated_author"}:
        # An older checkpoint can have an in-flight author or reviewer. Collect
        # it using the original segment identity and tool acknowledgements.
        restoring_delegation = work["stage"] == "delegated_author"
        if not work.get("draft_attempt"):
            brief = ("The recorded human brief is included verbatim as user input. Follow its constraints when "
                     "the coordinator's suggested treatment differs. Use the coordinator's task for the assigned "
                     "scope and evidence locations.\n" if has_human_brief else _human_brief(requests))
            if inputs.get("study_direction_sources"):
                brief += ("The assigned materials match versioned Analysis decisions in study_direction_sources. "
                          "Before using a proposed contribution, consider whether the same observations could arise "
                          "without its decisive premise. Report what the design distinguishes and what it leaves open.\n")
            _notice(state, messages, work, "initial_draft", brief +
                "This complete-manuscript task remains with you through the rough draft, an actual independent scientific read, "
                "scientific revision and final-document inspection. First form a coherent complete rough manuscript, with unresolved "
                "scientific boundaries stated honestly. Write substantive passages into the actual selected project as you go. "
                "Use a bounded write_file or edit_file for each coherent passage; build a long single-file manuscript "
                "through local edits at its actual anchors. Keep one author and one argument across those writes. "
                "As soon as its whole argument exists, save it with submit_manuscript; "
                "source_only=true can retain that draft when no current PDF exists. This first successful save yields to the actual "
                "independent scientific read, whose opinion returns to you in this same author context. A successful first render "
                "also hands its concrete draft to that read before further polishing; compilation is not scientific approval. "
                "Inspect original figures when their scientific content matters, but defer optional figure reconstruction, final "
                "typesetting and whole-document visual polish until after scientific revision: those edits can otherwise polish "
                "claims that the review will change. A review is evidence to assess, never permission to deliver or an assurance "
                "that the science is correct.")
        result = await _segment(harness, state, messages, llm, work)
        if work["stage"] == "awaiting_project_decision":
            return result
        if result is None:
            return _restore_candidate(work, messages)
        if result.status in {"paused", "cancelled"}:
            return result
        if result.terminal_kind == "failure":
            return await _stop_failed_owner(state, work, result)
        if restoring_delegation and result.terminal_cause == "node_work_yield":
            review = next(row["result"] for row in reversed(result.tool_calls)
                          if row["name"] == "referee_review" and isinstance(row.get("result"), dict)
                          and row["result"].get("full_scope_opinion_received", row["result"].get("whole_paper_read")))
            work.update(scientific_read=review, stage="scientific_consultation")
            _save(state, work)
            break
        work["stage"] = "author_draft"
        from nodes.writing.tools.w_structure import structure_observation
        try:
            observation = structure_observation(state)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError) as exc:
            observation = {"sources": {}, "body_characters_approx": 0, "missing_sources": [],
                           "error": f"Actual source could not be read: {type(exc).__name__}: {exc}"}
        work["draft_structure_observation"] = observation
        # Presence only: actual scientific/expository adequacy is assessed by
        # reading. This prevents a promise or an empty template becoming the
        # object of a wasted review. It never withholds existing draft files.
        absent = (not observation["sources"] or not observation["body_characters_approx"]
                  or bool(observation["missing_sources"]))
        if absent:
            work["draft_attempt"] = int(work.get("draft_attempt") or 0) + 1
            _save(state, work)
            state.append_transcript("writing_draft_not_yet_present", attempt=work["draft_attempt"],
                observations=observation, new_reviewer_dispatched=False)
            if work["draft_attempt"] > 2:
                return await _stop_failed_owner(state, work, replace(result, status="failed",
                    terminal_cause="hook_terminal_failed", final_text="The complete manuscript was not produced after continued author work. Existing files are retained; no scientific review or completed paper is claimed."))
            _notice(state, messages, work, f"missing_draft:{work['draft_attempt']}",
                "The whole-paper task is still drafting: the selected source is absent/empty or has missing includes. "
                "No independent review was started. Continue writing the complete manuscript now in the actual selected "
                "entry and included files. A plan, figures, an empty template or 'now the manuscript' does not perform "
                "that work. Keep the existing files and remaining budget; do not restart or delegate a replacement author. "
                "Actual source observation:\n" + json.dumps(observation, ensure_ascii=False))
            continue
        # A substantive rough draft is available now. If the user requested
        # a PDF, preserve the editable pair before waiting for independent work.
        # A compile failure still leaves a source-only scientific read available.
        last_tool = result.tool_calls[-1] if result.tool_calls else {}
        explicit_render = last_tool.get("name") == "render_manuscript" and result.terminal_cause == "node_work_yield"
        if explicit_render or requested_pdf:
            draft = await _retain_peer_candidate(state, work,
                "First compiled manuscript, before scientific revision and final-page inspection.")
            if requested_pdf and draft.get("status") == "unavailable":
                from .tools.w_common import render_dir
                from .tools.w_deliver import read_report_observation
                report = read_report_observation(render_dir(state) / "render_report.json")
                if report.get("latex_errors") and not report.get("failure_kind"):
                    from nodes.writing.tools.w_reading_copy import preview_before_figure_wait
                    preview = await preview_before_figure_wait(state, require_figure_marker=True)
                    if preview:
                        if preview.get("status") in {"unknown", "pause"} or preview.get("do_not_resubmit"):
                            raise UnconfirmedToolOutcome("The original reading copy build remains unsettled.")
                        if preview.get("status") == "cancelled":
                            return replace(result, status="cancelled", terminal_cause="external_kill",
                                           final_text=preview.get("error") or "Reading copy cancelled.")
                        draft["reading_preview"] = {key: preview[key] for key in
                            ("status", "artifact_id", "pdf_path", "preview_layout", "error") if key in preview}
            work["first_render_delivery"] = {key: draft.get(key) for key in
                ("status", "delivery_format", "pdf_path", "source_bundle_path", "error", "reading_preview")}
        work["draft_candidate"] = _candidate(result)
        work["stage"] = "scientific_read"
        _save(state, work)
    if work["stage"] == "scientific_read":
        from nodes.writing.tools.w_referee import _runtime_referee_review
        from core.runtime_phase import load as load_phases
        # A saved opinion does not settle an in-flight physical child. Once
        # this phase owns a dispatch, always reconcile that original owner.
        actual = (None if "initial_scientific_read" in load_phases(state)["phases"] else
                  await _prior_full_scope_opinion(state))
        review = actual or await _runtime_referee_review(state,
            owner_digest=owner["accepted_digest"], phase_key="initial_scientific_read")
        if review.get("status") == "pause":
            from core.node_continuation import pause_parent
            return pause_parent(harness, state, messages, llm, review, turn=work["used_turns"])
        if review.get("status") == "unknown" or review.get("do_not_resubmit"):
            raise UnconfirmedToolOutcome("Actual Writing scientific phase remains owned and unresolved; no replacement review was dispatched")
        work["scientific_read"] = review
        work["stage"] = "scientific_consultation"
        _save(state, work)
    if work["stage"] == "scientific_consultation":
        paused = await _consult_review(harness, state, messages, llm, work)
        if paused is not None:
            return paused
    if work["stage"] == "author_revision" and _defer_project_change(state, work, work["scientific_assessment"]):
        return project_replan.pending_result(state, work, messages)
    if work["stage"] == "author_revision":
        from shared.lib.external_content import frame_payload
        _keep_opinion(messages, work, work["scientific_read"])
        preview = (work.get("first_render_delivery") or {}).get("reading_preview") or {}
        _notice(state, messages, work, "scientific_read", "The complete-paper task continues in this same author context."
            + ("\nEarlier reading-copy observations; check against the current source: "
               + json.dumps(frame_payload(preview["preview_layout"], via="resources",
                                          source=preview["pdf_path"]), ensure_ascii=False)
               if preview.get("preview_layout") else "")
            + "\nActual scoped Analysis consultation (if requested):\n" + json.dumps(_assessment_view(work.get("scientific_assessment"), state=state), ensure_ascii=False)
            + "\nRead any linked coordinator decision and independent Analysis reassessment in full, apply it to this same manuscript, and retain any limitation. Read the full native opinion and its specific claim checks where relevant, and the original evidence and saved code/results. Start with the load-bearing corrections in the actual manuscript. For each, follow its consequences through the abstract, method, results, figure artwork, tables and discussion. Establish a revised paired draft before spending the remaining time on optional checks. A source-based recomputation by Analysis already checks the critic independently. Use the saved script and results. "
              "Check the critic's proposed study meaning as well as its arithmetic. If the study record omits a decision rule, "
              "classification mapping or operational definition, retain that unknown and narrow the inference; do not choose "
              "a rule suggested by the critic and report it as what the study actually did. "
              "Read the existing Analysis answer before requesting another consultation. Only for a decision-changing gap, changed evidence or a concrete discrepancy, ask for the missing comparison alone via consult_scientific_evidence "
              "with the actual question, manuscript locations and evidence. Analysis decides whether existing evidence suffices or "
              "permitted supplemental analysis, derivation or experiment is necessary, interprets the actual results, and returns "
              "to you in this same author context. Read its real answer and new evidence, then update the whole argument; "
              "do not automatically start experiments, accept an unexplained OK, or create a replacement Writing author. "
              "Revise, rebut with evidence or narrow the scientific claims; check the resulting whole argument and final claims against definitions, admissible conditions, units, denominators, quantifiers and competing explanations. "
              "Preserve unknowns and actual unresolved major concerns. Review unavailable is not approval and does not hide the usable draft. "
              "For explicitly assigned Analysis versions, record any reasoning, cited source and affected passage using "
              "submit_manuscript(scientific_responses=...). Assess its inferences independently, including contrary evidence. "
              "Compile/export the actual revised project when useful. When the requested scientific revision is actually handled, "
              "submit_manuscript(finish_author_segment=true) saves it and hands the stable argument to independent scientific assessment before final-page work. "
              "On a deadline, a compiled revision with changed reader-facing claims can also go to independent assessment "
              "when the remaining time reaches the cost of this project's previous read. The author then receives the actual findings. "
              "Ordinary submit_manuscript remains an intermediate export. Neither action certifies scientific quality. "
              "Do not replace this task with another polish-only author or rerun a full review just because source changed.")
        result = await _segment(harness, state, messages, llm, work)
        if work["stage"] == "awaiting_project_decision":
            return result
        if result is not None and result.status in {"paused", "cancelled"}:
            return result
        if result is not None and result.terminal_kind == "failure":
            return await _stop_failed_owner(state, work, result)
        work["stage"] = "final_visual"
        _save(state, work)
    cycle = work.get("followup_index", 0)
    if work["stage"] == "final_visual" and work.get("previsual_science_cycle") != cycle:
        from nodes.writing import editorial

        async def retain(reason):
            if requested_pdf or (work.get("first_render_delivery") or {}).get("delivery_format") == "pdf":
                return await _retain_peer_candidate(state, work, reason)
            from nodes.writing.tools.w_deliver import _submit_manuscript
            return await _submit_manuscript(state, source_only=True, reason=reason)

        edit = await editorial.handoff(state, work, owner, llm, retain=retain, observe=_visual)
        if edit.get("status") == "pause":
            from core.node_continuation import pause_parent
            return pause_parent(harness, state, messages, llm, edit, turn=work["used_turns"])
        work["editorial"] = edit
        if edit.get("child_run_id"):
            from shared.lib.external_content import frame_payload
            notice = framework_notice(
                "Writing's independent edit decision: " + edit["outcome"] +
                ". Use the current files for subsequent work. Preserve effective edits. "
                "Check these editorial questions against original evidence. They are not referee findings.\n"
                + json.dumps(frame_payload({"questions": edit.get("questions", [])},
                             via="resources", source="editor"), ensure_ascii=False))
            notice.context_slot = f"writing-editor:{cycle}"
            if not any(m.context_slot == notice.context_slot for m in messages):
                messages.append(notice)
                _persist_messages_checkpoint(state, messages, turn=work["used_turns"])
        publication.record_proof(state, work, stage="selected")
        work["stage"] = ("publication_revision" if publication.author_pass(state, work)
                         else "publication_handoff")
        _save(state, work)
    if work["stage"] == "publication_revision":
        _notice(state, messages, work, "publication_revision", publication.guidance(work))
        result = await _segment(harness, state, messages, llm, work)
        if work["stage"] == "awaiting_project_decision":
            return result
        if result is not None and result.status in {"paused", "cancelled"}:
            return result
        if result is not None and result.terminal_kind == "failure":
            return await _stop_failed_owner(state, work, result)
        work["stage"] = "publication_handoff"
        _save(state, work)
    if work["stage"] == "publication_handoff":
        if requested_pdf:
            candidate = await _retain_peer_candidate(state, work, "Author revision handed to independent review.")
            work["peer_candidate"] = {k: candidate[k] for k in
                ("status", "artifact", "pdf_path", "source_bundle_path", "error") if k in candidate}
        publication.record_proof(state, work, stage="submitted_to_review")
        work.update(stage="final_argument", after_final_science="final_visual", previsual_science_cycle=cycle)
        _save(state, work)
    if work["stage"] in _SCIENCE_STAGES:
        pending = await _final_science(harness, state, messages, llm, work)
        if pending is not None:
            return pending
    if work["stage"] == "final_visual":
        await _render_requested_pdf(state, work)
        if not (work.get("final_scientific_read") or {}).get("critique_artifact_id"):
            work["unavailable_science_inputs"] = work_owner.revision_action_stamp(state, {})
            _save(state, work)
        work["final_visual"] = await _visual(state, f"final_document:{work.get('followup_index', 0)}")
        work["stage"] = "final_observation" if (work.get("candidate") or {}).get("status") in {"failed", "void"} else "layout_revision"
        _save(state, work)
    if work["stage"] == "layout_revision":
        if delta and work.get("queued_scientific_handback") and _handback_can_start(state, messages):
            work.pop("queued_scientific_handback")
            _save(state, work)
            return await run_loop(harness, state, messages, llm)
        from nodes.writing.tools.w_common import render_dir
        from nodes.writing.tools.w_deliver import read_report_observation, render_freshness
        render = read_report_observation(render_dir(state) / "render_report.json")
        arithmetic = render.get("printed_arithmetic") or {}
        numerical = [*arithmetic.get("findings", []), *arithmetic.get("order_findings", []), *arithmetic.get("order_questions", [])]
        denominators = (render.get("printed_arithmetic") or {}).get("denominator_questions") or []
        layout_findings = (render.get("layout_audit") or {}).get("hard_failures") or []
        omissions = render.get("source_prose_omissions") or []
        placeholders = render.get("printed_editorial_placeholders") or []
        count_questions = render.get("printed_outcome_count_questions") or []
        from nodes.writing.tools.w_bib import review_cited_bibliography
        current = not render_freshness(state, render)
        bibliography = await review_cited_bibliography(state, render) if current else {}
        bad_citations = bibliography.get("discrepancies") or []
        render_notes = ""
        history = render.get("study_passages") or {}
        thresholds = render.get("table_threshold_questions") or []
        workflow = render.get("printed_workflow_passages") or []
        if (layout_findings or numerical or denominators or history or omissions or placeholders or bad_citations
                or count_questions or thresholds or workflow) and current:
            if thresholds:
                from nodes.writing.tools.w_result_tables import threshold_question_text
                render_notes += "\n" + "\n".join(threshold_question_text(row) for row in thresholds[:4])
            if workflow:
                render_notes += ("\nRead the following printed passages as a prospective reader. Describe any "
                                 "limitations on the scientific method or data in the paper and move incidental "
                                 "production bookkeeping into the author notes. " + json.dumps(workflow[:4], ensure_ascii=False))
            if count_questions:
                render_notes += ("\nCompare outcome counts across the printed manuscript and verify the actual "
                                 "criterion and population against the original results. If they describe "
                                 "different analyses, label them explicitly. " + json.dumps(count_questions[:4], ensure_ascii=False)[:3200])
            if bad_citations:
                render_notes += ("\nCited records have identity discrepancies: " + json.dumps(bad_citations[:8], ensure_ascii=False)[:3200]
                                 + ". Read the deposited metadata and correct the actual bibliography. "
                                 "Check each cited passage independently for support.")
            if placeholders:
                render_notes += ("\nThe printed manuscript contains editable declaration prompts: " + json.dumps(placeholders[:10])
                                 + ". Follow the venue and user request. Move missing author information to delivery notes when appropriate; never supply facts on the authors’ behalf.")
            if omissions:
                locations = [{k: item[k] for k in ("page", "path", "line", "numeric_percent_columns_to_inspect")
                              if k in item} for item in omissions]
                render_notes += ("\nThe compiled source contains prose after a numeric TeX comment which is missing "
                                 "after the printed prefix. Inspect these locations and restore any lost manuscript "
                                 "statements through the end of each affected line in the actual PDF: "
                                 + json.dumps(locations, ensure_ascii=False))
            if history:
                locations = {topic: sorted({r["page"] for r in passages}) for topic, passages in history.items()}
                render_notes += ("\nThe same study-conduct topic is printed at " + json.dumps(locations)
                                 + ". Read those passages together with the exact protocol and its source. "
                                   "Check what was decided before which results became visible, the registration record "
                                   "where claimed, and what was actually done. Revise every affected location. "
                                   "Request Analysis adjudication if the discrepancy changes the inference.")
            if layout_findings:
                render_notes += ("\nCurrent final-pass LaTeX diagnostics (full list in render_report.json): "
                                 + json.dumps(layout_findings[:20], ensure_ascii=False)
                                 + "\nLocate each affected alignment, float or unresolved reference in the compiled "
                                   "sources and inspect its rendered page. Repair overlaps, clipping or missing "
                                   "references, including wide tables in two-column layouts, then render again.")
            if denominators:
                render_notes += "\nCount pairs with an unclear printed denominator: " + json.dumps(denominators[:8], ensure_ascii=False)
            if numerical:
                render_notes += ("\nPrinted arithmetic and order observations from the current PDF "
                                 "(first eight here; complete list in paper/render_report.json): "
                                 + json.dumps(numerical[:8], ensure_ascii=False)
                                 + "\nCheck the operands, units, rounding and denominators on the printed page and in the sources. Correct every "
                                   "affected location, including embedded artwork, or explain why it is inapplicable.")
        _notice(state, messages, work, "final_visual", "Actual final-document observation (pixels only where the receipt says they were observed):\n"
            + json.dumps(_layout_observations(work["final_visual"]), ensure_ascii=False) + render_notes
            + publication.guidance(work, layout=True)
            + "\nCorrect concrete supported layout/figure/legibility problems in the same project where appropriate. "
              "Do not change scientific data or assertions merely to satisfy a visual opinion. Unseen pages, unavailable service and real remaining issues stay disclosed. "
              "Export usable actual files. submit_manuscript(finish_author_segment=true) hands the completed layout work back "
              "after its actual save; ordinary exports remain available. No approval, score, extra form or repeat-until-pass is needed.")
        result = await _segment(harness, state, messages, llm, work)
        if work["stage"] == "awaiting_project_decision":
            return result
        if result is not None and result.status in {"paused", "cancelled"}:
            return result
        if result is not None and result.terminal_kind == "failure":
            return await _stop_failed_owner(state, work, result)
        work["stage"] = "final_observation"
        _save(state, work)
    if work["stage"] == "final_observation":
        await _render_requested_pdf(state, work)
        if work.get("post_layout_science_cycle") != cycle:
            from .tools.w_visual_science_scope import layout_review_scope
            scope = layout_review_scope(state, work.get("final_scientific_read") or {},
                                        exact=plan.get("final_review_scope") == "full")
            attempted = work.get("unavailable_science_inputs")
            if (not scope["critique_artifact_id"] and work.get("previsual_science_cycle") == cycle
                    and attempted and attempted == work_owner.revision_action_stamp(state, {})):
                scope.update(needs_read=False, reason="unchanged inputs after an unavailable independent read; still unverified")
            work["layout_scientific_scope"] = scope
            work["post_layout_science_cycle"] = cycle
            if scope["needs_read"]:
                work.update(stage="verify_layout" if work.get("previsual_science_cycle") == cycle else "final_argument",
                            after_final_science="final_observation")
            _save(state, work)
            if work["stage"] in _SCIENCE_STAGES:
                pending = await _final_science(harness, state, messages, llm, work)
                if pending is not None:
                    return pending
        work["final_visual_after_layout"] = await _last_visual(state, work)
        publication.record_proof(state, work, stage="final", visual=work["final_visual_after_layout"])
        work["stage"] = "export"
        _save(state, work)
    if work["stage"] == "export":
        if delta and work.get("queued_scientific_handback") and _handback_can_start(state, messages):
            work.pop("queued_scientific_handback")
            _save(state, work)
            return await run_loop(harness, state, messages, llm)
        if work.get("queued_scientific_handback"):
            raise UnconfirmedToolOutcome("Scientific handback is queued behind an unsettled existing operation")
        delivery = await _export_actual(state, work)
        if (delivery.get("status") in {"unknown", "pause"} or delivery.get("outcome") == "unknown"
                or delivery.get("do_not_resubmit")):
            raise UnconfirmedToolOutcome("The original manuscript export remains unsettled.")
        if delivery.get("status") != "success":
            result = _restore_candidate(work, messages)
            cancelled = delivery.get("status") == "cancelled"
            result = replace(result, status="cancelled" if cancelled else "failed",
                terminal_cause="external_kill" if cancelled else "hook_terminal_failed",
                final_text=delivery.get("error") or ("Manuscript export cancelled." if cancelled
                                                     else "Manuscript export failed."))
            work.update(stage="stopped", candidate=_candidate(result), stopped_cause=result.terminal_cause)
            _save(state, work)
            return result
        _finish_work(state, work, delta)
        state.append_transcript("writing_work_finished", owner_digest=owner["accepted_digest"],
            used_author_turns=work["used_turns"], original_author_cap=work["original_cap"],
            scientific_read_status=(work.get("scientific_read") or {}).get("status"),
            final_argument_status=(work.get("final_scientific_read") or {}).get("status"),
            final_visual_status=(work.get("final_visual_after_layout") or work.get("final_visual_after_repair") or {}).get("status"),
            delivery=work.get("delivery"), scientific_approval_implied=False)
    if work["stage"] != "done":
        raise ValueError("Unrecognized actual Writing work stage")
    return _restore_candidate(work, messages)


# Each author segment runs the framework loop with its normal hooks and tools.
run_loop.uses_framework_loop = True
