"""Independent review uses the normal reviewer agent and native critique ledger."""
from __future__ import annotations

import re
import hashlib
import json
import yaml
from pathlib import Path
from typing import Any

from core.review_dialogue import independent_first
from core.review_findings import receive as published_review_findings
from core.tool_registry import ToolDefinition, register_tool
from shared.tools.run_node import _run_node_tool

from .w_bib import review_cited_bibliography
from .w_brief import load_brief, load_outline
from .w_common import figure_text_sample, graphics_files, manuscript_dir, paper_dir, render_dir, read_json, worktree_root, write_json, ensure_directory
from .w_deliver import (file_sha, manuscript_content, render_freshness,
                        read_native_critique, review_binding_errors, review_consistency, reviewer_source_audit,
                        read_report_observation, reader_package)


def _optional_metadata(state, loader) -> dict:
    try:
        value = loader(state)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("Optional working metadata must be a mapping")
        return value
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        return {"observation_error": f"{loader.__name__}: {type(exc).__name__}: {exc}"}


def _pdf_sha(path: str | None) -> str | None:
    """Compatibility with older reports; native subjects use the raw hex digest."""
    return file_sha(path)


def _figure_crosswalk(state: Any, render: dict | None = None) -> str:
    """Navigation to actual figure files; extracted text is not a visual check."""
    from .w_dossier import build_dossier
    from .w_project import project_tex_sources
    mdir = manuscript_dir(state)
    captions = {Path(f["name"]).stem: f["caption"] for f in build_dossier(state).get("figures", []) if f.get("caption")}
    rows = []
    root = worktree_root(state)
    for path in project_tex_sources(state, render=render):
        text = path.read_text(encoding="utf-8")
        for env in re.finditer(r"\\begin\{figure\*?\}(.*?)\\end\{figure\*?\}", text, re.S):
            files = graphics_files(env.group(1))
            caption = re.search(r"\\caption\{((?:[^{}]|\{[^{}]*\})*)\}", env.group(1))
            recorded = "；".join(captions[Path(f).stem] for f in files if captions.get(Path(f).stem))
            if not recorded:
                samples = [figure_text_sample(Path(f).stem, [path.parent, mdir, mdir / "figures", root / "figures" if root else None]) for f in files]
                recorded = "；".join(s for s in samples if s) or "无记录，需直接核对图文件"
            source = str(path.relative_to(root)) if root and path.is_relative_to(root) else str(path)
            line = text[:env.start()].count("\n") + 1
            rows.append(f"源码图环境 {source}:{line}（编号以实际 PDF 为准）：文件 {files}\n图表服务记录：{recorded}\n稿件图题：{caption.group(1) if caption else '无'}")
    return "\n\n".join(rows) or "未提取到图导航；请检查实际源码/编译依赖和 PDF，不据此断言无图。"


def _manuscript_scope(state: Any) -> dict:
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    manuscript = manuscript_dir(state).resolve()
    return {"project_id": getattr(state, "project_id", None),
            "session_id": getattr(state, "session_id", None),
            "manuscript_path": str(manuscript.relative_to(root)) if manuscript.is_relative_to(root) else str(manuscript)}


def _matching_reader_package(state, render):
    receipt = read_report_observation(paper_dir(state) / "delivery_report.json")
    if not isinstance(receipt.get("artifact_id"), str) or not render.get("source_revision"):
        return None
    try:
        record = state.read_artifact(receipt["artifact_id"]) or {}
    except (OSError, ValueError, KeyError):
        return None  # A missing download is not a reason to skip scientific review.
    meta = record.get("metadata") or {}
    if (record.get("version") != receipt.get("artifact_version")
            or not record.get("content_hash") or record["content_hash"] != receipt.get("artifact_content_hash")
            or any(meta.get(key) != render.get(key) for key in ("source_revision", "pdf_sha256"))):
        return None
    index = reader_package(meta)
    return {**index, "artifact_id": receipt["artifact_id"], "version": record["version"]} if index else None


def _request_identity(state, render, evidence, *, focus, paths, target_ids,
                      previous_critique_id, response_path, scope):
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    response_sha = None
    if response_path:
        from core.secrets import is_sensitive_path
        path = (root / response_path).resolve()
        if not path.is_relative_to(root) or is_sensitive_path(path):
            return None
        response_sha = file_sha(path)
    values = {"source_revision": render.get("source_revision"), "pdf_sha256": render.get("pdf_sha256"),
              "review_subject_mode": render.get("review_subject_mode", "pdf"),
              "evidence_revision": evidence.get("revision"), "focus": focus, "paths": paths or [],
              "target_ids": target_ids or [], "scope": scope,
              "previous_critique_id": previous_critique_id, "response_path": response_path,
              "response_sha256": response_sha}
    from .w_format import format_context
    values["format_requirements"] = format_context(state)
    if render.get("reader_package_sha256"):
        values["reader_package_sha256"] = render["reader_package_sha256"]
    return hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def _invocation_identity(state, tool_call_id, arguments):
    from core.approvals import current_operation
    operation = current_operation(state) or {}
    if operation.get("tool") != "referee_review" or operation.get("tool_call_id") != tool_call_id:
        operation = {}
    anchor = operation.get("dispatch_anchor") or getattr(state, "_tool_dispatches", {}).get(tool_call_id)
    values = {key: arguments.get(key, default) for key, default in {
        "focus": "", "previous_critique_id": "", "response_path": "", "scope": "auto",
        "fresh_review": False, "source_only": False, "mode": "auto"}.items()}
    values.update(paths=arguments.get("paths") or [], target_ids=arguments.get("target_ids") or [])
    return {"tool_call_id": tool_call_id, "dispatch_anchor": anchor,
            "helper_turn": state.hook_state.get("_current_turn") if not anchor else None,
            "arguments_sha256": hashlib.sha256(json.dumps(values, sort_keys=True,
                ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()}


def _settled_revision(report, metadata, arguments):
    """A default delta check can use the actual resolution of the previous issues."""
    request = report.get("review_request") or {}
    if arguments["previous_critique_id"] not in {"", report["critique_artifact_id"]}:
        return False
    if (report.get("native_verdict") != "approve" or report.get("concerns")
            or (report.get("recommended_action") or {}).get("action") != "proceed"
            or any(row.get("status") in {"contradicted", "unverified"}
                   for row in report.get("final_claim_checks") or [])):
        return False
    prior = (metadata.get("revision_context") or {}).get("prior_concerns") or []
    revision = report.get("revision_review") or {}
    assessments = revision.get("assessments") or []
    if (revision.get("incomplete") or revision.get("missing_required") or revision.get("unaddressed_minor")
            or any(row.get("disposition") not in {"resolved", "withdrawn"} or not row.get("references")
                   for row in assessments)
            or {(row["prior_concern_id"], row["prior_concern_hash"]) for row in assessments}
                != {(row["concern_id"], row["concern_hash"]) for row in prior}):
        return False
    if any(arguments[key] for key in ("focus", "paths", "target_ids")) or arguments["scope"] != "auto":
        # Free-text paraphrases and new selectors can ask a different scientific question.
        return (request.get("kind") in {"focused", "full"}
                and arguments["scope"] == request.get("requested_scope")
                and arguments["focus"] == metadata.get("review_focus")
                and all((arguments[key] or []) == request.get(key) for key in ("paths", "target_ids")))
    return bool(prior) or (request.get("kind") == "full" and not metadata.get("review_focus"))


def _manuscript_observation(state, report, metadata, render, evidence, arguments):
    """Identify only the old manuscript opinion. A changed reply has its own identity."""
    from .w_format import format_context
    from .w_review_scope import only_response_changed
    if (metadata.get("snapshot_for_run_id") != state.run_id
            or report["source_revision"] != render["source_revision"]
            or report.get("pdf_sha256") != render.get("pdf_sha256")
            or report.get("review_subject_mode") != render.get("review_subject_mode", "pdf")
            or metadata.get("manuscript_format") != format_context(state, render.get("source_manifest"))
            or not _settled_revision(report, metadata, arguments)):
        return None
    old = metadata.get("evidence_manifest") or {}
    if not old.get("revision") or not evidence.get("revision"):
        return None
    reply = (metadata.get("revision_context") or {}).get("author_response") or {}
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    requested_reply = arguments["response_path"]
    change = {}
    if reply:
        from core.secrets import is_sensitive_path
        path = Path(reply["original_path"]).resolve()
        if not path.is_relative_to(root) or is_sensitive_path(path) or not reply.get("sha256"):
            return None
        if requested_reply and (root / requested_reply).resolve() != path:
            return None
        prior_hash = "sha256:" + reply["sha256"]
        current_hash = file_sha(path)
        if current_hash != prior_hash:
            # An explicitly requested rebuttal may introduce a new scientific argument.
            name = path.relative_to(root).as_posix()
            # A rebuttal used as claim evidence has both roles. A change to its science
            # cannot be separated from the letter merely by naming it a response.
            reply_paths = {str(path), reply.get("snapshot_path")}
            claim_evidence = any(ref.get("path") in reply_paths
                for claim in report.get("final_claim_checks") or [] for ref in claim.get("references") or []
                if ref.get("path"))
            input_paths = {*state.hook_state.get("writing_calculation_paths", []),
                           *state.hook_state.get("writing_figure_source_paths", [])}
            if (not current_hash or requested_reply or claim_evidence or not path.is_relative_to(paper_dir(state))
                    or not input_paths.isdisjoint({name, str(path)})
                    or name in old.get("analysis_file_sources", {})
                    or name in old.get("saved_calculation_outputs", [])
                    or name in old.get("protocol_source_candidates", [])):
                return None
            change = {"path": name, "reviewed_sha256": prior_hash, "current_sha256": current_hash,
                      "status": "unreviewed", "next": "Check the changed response for new arguments or evidence. "
                      "Request review of the response or a new scientific question with response_path and focus."}
    elif requested_reply:
        return None
    if old["revision"] != evidence["revision"] and not only_response_changed(old, evidence, change):
        return None
    return {"reused_scope": "previous_manuscript_opinion",
            **({"response_change": change} if change else {})}


async def _same_review_observation(state, render, identities, invocation, *, evidence, arguments):
    report = read_report_observation(paper_dir(state) / "referee_report.json")
    if report.get("status") != "success":
        return None
    from core.review_revision import latest_native_critique_id
    critique_id = report.get("critique_artifact_id")
    if not critique_id or latest_native_critique_id(state, _manuscript_scope(state)) != critique_id:
        return None
    subject = state.read_artifact(report.get("subject_artifact_id") or "") or {}
    metadata = subject.get("metadata") or {}
    identity = metadata.get("review_request_identity")
    if not identity:
        return None
    try:
        extra = {}
        if identity not in identities:
            extra = _manuscript_observation(state, report, metadata, render, evidence, arguments)
            if extra is None:
                return None
        additional = reviewer_source_audit(state, report["reviewer_run_id"], metadata.get("evidence_manifest") or {})
        if additional != report.get("reviewer_additional_sources", []):
            return None
        if await review_binding_errors(state, report, render, unreviewed_response=extra.get("response_change")):
            return None
        record = state.read_artifact(critique_id) or {}
        native = json.loads(record.get("content") or "{}")
        if (report.get("critique_version") != record.get("version")
                or any(report.get(key) != native.get(key) for key in ("summary", "review_scope", "verdict"))):
            return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    state.append_transcript("writing_referee_reused", subject_artifact_id=report["subject_artifact_id"],
                            critique_artifact_id=critique_id, request_identity=identities[0],
                            reviewed_request_identity=identity, new_model_call=False, **extra)
    result = {**_review_receipt(report), **extra, "reused_existing_observation": True,
              "note": "Returning the prior native opinion within its recorded coverage. Use fresh_review=true for "
                      "another independent assessment."}
    state.hook_state["writing_last_review_reuse"] = {
        "invocation_identity": invocation, "request_identity": identities[0], "result": result}
    return result


def _subject_freshness(state: Any, binding: dict) -> list[str]:
    if binding.get("review_subject_mode") == "source_only":
        from .w_project import review_source_freshness
        return review_source_freshness(state, binding.get("source_manifest") or {})
    return render_freshness(state, binding)


async def _referee_review(state: Any, focus: str = "", previous_critique_id: str = "",
                          response_path: str = "", paths: list[str] | None = None,
                          target_ids: list[str] | None = None, scope: str = "auto",
                          fresh_review: bool = False, source_only: bool = False,
                          mode: str = "auto", **_: Any) -> dict:
    return await _prepare_and_review(state, focus=focus, previous_critique_id=previous_critique_id,
        response_path=response_path, paths=paths, target_ids=target_ids, scope=scope,
        fresh_review=fresh_review, source_only=source_only, mode=mode)


def _settle_previous_review(state, attempt):
    """An earlier review owns its frozen subject until its exact child terminates."""
    from core import child_dispatch, runtime_phase
    from shared.tools.run_node import recorded_child_dispatch, run_has_live_executor

    subject_id = attempt["subject_artifact_id"]
    snapshot = state.read_artifact(subject_id) or {}
    metadata = snapshot.get("metadata") or {}
    phase = attempt.get("runtime_phase")
    if metadata.get("snapshot_for_run_id") != state.run_id or metadata.get("runtime_phase") != phase:
        return False
    if phase:
        prior = runtime_phase.load(state)["phases"].get(phase["phase_key"]) or {}
        record = prior.get("dispatch") or {}
        if (record.get("execution") or {}).get("node_inputs", {}).get("artifact_id") != subject_id:
            return False
    else:
        call = attempt.get("tool_call_id")
        if not call or metadata.get("review_tool_call_id") != call:
            return False
        edge = recorded_child_dispatch(state, call, "_reviewer")
        if edge is None:
            return False
        dispatch, child_id, _ = edge
        record = {"node_type": "_reviewer", "dispatch_id": dispatch["dispatch_id"],
                  "child_run_id": child_id, "execution": {}}
    child_id = record.get("child_run_id")
    if (not child_id or record.get("node_type") != "_reviewer"
            or attempt.get("child_run_id") not in (None, child_id) or run_has_live_executor(child_id)):
        return False
    try:
        _, summary = child_dispatch.child_facts(state, record)
    except (ValueError, OSError):
        return False
    if not summary or summary.get("status") not in {"error", "failed", "cancelled", "completed", "incomplete", "blocked"}:
        return False
    # Preserve the previous subject's receipts and opinion. A terminal child
    # releases ownership; it supplies no judgment about the new PDF.
    state.append_transcript("writing_previous_review_settled", subject_artifact_id=subject_id,
        child_run_id=child_id, dispatch_id=record["dispatch_id"], child_status=summary["status"],
        child_artifact_ids=[row["id"] for row in summary.get("artifacts") or [] if isinstance(row, dict) and row.get("id")])
    state.hook_state.pop("writing_active_review", None)
    return True


def _review_inputs(state, identifier, version, metadata, hint):
    """Use the same frozen assignment on dispatch and recovery, including older snapshots."""
    return {"artifact_id": identifier, "subject_version": version,
            "source_node_type": "writing", "producer_run_id": state.run_id, "rubric_hint": hint,
            **({"independent_read": True} if metadata.get("independent_read") else {})}


async def _runtime_referee_review(state: Any, *, owner_digest: str, phase_key: str,
                                  prior_full_opinion: bool | None = None) -> dict:
    """Actual runtime-origin scientific work, with a recoverable typed subject."""
    from nodes.writing.work_owner import delivery_plan, load_owner, effective_scope
    owner = load_owner(state)
    if not owner or owner["accepted_digest"] != owner_digest or effective_scope(state, owner) != "complete_manuscript":
        raise ValueError("Runtime scientific work needs its actual complete Writing owner")
    binding = {"owner_digest": owner_digest, "phase_key": phase_key}
    active = state.hook_state.get("writing_active_review") or {}
    if active and active.get("runtime_phase") != binding and not _settle_previous_review(state, active):
        previous = active.get("pause_result") or {}
        if previous.get("status") == "pause" and active.get("child_run_id"):
            return {**previous, "subject_artifact_id": active["subject_artifact_id"]}
        return {"status": "unknown", "do_not_resubmit": True, "subject_artifact_id": active["subject_artifact_id"],
                "child_run_id": active.get("child_run_id"),
                "note": "The preceding review has no confirmed terminal receipt. Preserve its original child."}
    # The subject may commit before the phase intent/checkpoint. Recover only
    # this exact owner/phase metadata, never the latest manuscript or a new round.
    matches = []
    for row in state.list_artifacts("manuscript", own_only=True):
        record = state.read_artifact(row["id"]) or {}
        metadata = record.get("metadata") or {}
        if metadata.get("runtime_phase") == binding and metadata.get("snapshot_for_run_id") == state.run_id:
            matches.append((row["id"], record))
    if len(matches) > 1:
        raise ValueError("Runtime scientific phase has multiple native subjects")
    if matches:
        identifier, record = matches[0]
        metadata = record["metadata"]
        active = {"round": metadata["review_round"], "subject_artifact_id": identifier,
            "render": metadata.get("source_binding") or metadata.get("render_binding"),
            "revision_context": metadata.get("revision_context"), "evidence_manifest": metadata.get("evidence_manifest"),
            "tool_call_id": None, "runtime_phase": binding,
            "node_inputs": _review_inputs(state, identifier, record["version"], metadata, metadata["runtime_rubric_hint"])}
        state.hook_state["writing_active_review"] = active
        return await _dispatch_review_attempt(state, active)
    # A timed complete-paper run has two distinct editorial decisions: which
    # research needs changing now, and whether the revised whole paper stands.
    # Recovery above keeps the original subject and scope, including old full reads.
    if phase_key == "initial_scientific_read" and getattr(state, "research_deadline", None):
        return await _prepare_and_review(state, scope="focused", mode="auto", runtime_phase=binding,
            focus=("Choose the consequential claim whose failure would change what this paper contributes. "
                   "Test it against the original observations or implementation and the strongest competing "
                   "interpretation. Even if correct, what remains beyond the matched baseline? Identify a "
                   "runnable comparison or a counterexample when it would change the research decision. Return the "
                   "evidence and what remains unchecked so the author can act. An unexpected major problem "
                   "anywhere in the paper is in scope."))
    # An owner without a completed full opinion needs a full review even during
    # verification. An unqualified verification can reuse a signed, scoped
    # opinion on the same manuscript when only the reply changed.
    plan = delivery_plan(state, owner)
    full_requested = plan.get("final_review_scope") == "full"
    may_follow_up = prior_full_opinion is True or (prior_full_opinion is None and ":verify:" in phase_key)
    scope = "auto" if phase_key.startswith("final_argument:") and may_follow_up and not full_requested else "full"
    return await _prepare_and_review(state, scope=scope, mode="auto", runtime_phase=binding)


async def _prepare_and_review(state: Any, focus: str = "", previous_critique_id: str = "",
                          response_path: str = "", paths: list[str] | None = None,
                          target_ids: list[str] | None = None, scope: str = "auto",
                          fresh_review: bool = False, source_only: bool = False,
                          mode: str = "auto", runtime_phase: dict | None = None) -> dict:
    active = state.hook_state.get("writing_active_review") or {}
    call_id = state.hook_state.get("_current_tool_call_id_being_executed")
    if active.get("child_run_id"):
        # A human pause is resumed by Core, not by a hidden Writing loop. Collect
        # that original child on the next review call instead of launching again.
        run = (state.root.parent / str(active["child_run_id"])).resolve()
        summary = (read_json(run / "summary.json") or {}) if run.parent == state.root.parent.resolve() else {}
        if summary.get("status") in {"completed", "incomplete", "failed", "cancelled", "blocked"}:
            return await _record_review(state, active, {"child_run_id": active["child_run_id"],
                "all_child_artifacts": summary.get("artifacts") or [], "child_status": summary.get("status")})
        return {**active["pause_result"], "subject_artifact_id": active["subject_artifact_id"],
                "note": "原 reviewer 仍在等待人工答复；由正常子节点生命周期续跑，不另起审读。"}
    if active and call_id and active.get("tool_call_id") == call_id:
        return await _dispatch_review_attempt(state, active)
    if mode not in {"auto", "source", "pdf"} or (source_only and mode == "pdf"):
        return {"status": "error", "error": "mode must be auto/source/pdf; source_only cannot request PDF mode"}
    execution_arguments = {"scope": scope, "fresh_review": fresh_review,
        **({"source_only": True} if source_only else {}), **({"mode": mode} if mode != "auto" else {})}
    invocation_arguments = {"focus": focus, "previous_critique_id": previous_critique_id,
        "response_path": response_path, "paths": paths, "target_ids": target_ids,
        "scope": scope, "fresh_review": fresh_review, "source_only": source_only, "mode": mode}
    brief = _optional_metadata(state, load_brief)
    render = read_report_observation(render_dir(state) / "render_report.json")
    render_observation = render
    source_only = source_only or mode == "source" or (mode == "auto" and bool(render_freshness(state, render)))
    if source_only:
        from .w_project import review_source_manifest
        manifest = review_source_manifest(state)
        render = {"review_subject_mode": "source_only", "source_manifest": manifest,
                  "source_revision": manifest["revision"]}
    stale = _subject_freshness(state, render)
    if stale:
        return {"status": "error", "error": "不能审读旧稿：" + "；".join(stale)}
    if scope not in {"auto", "full", "focused"}:
        return {"status": "error", "error": "scope must be auto, full or focused"}
    from .w_deliver import review_evidence_manifest
    if package := _matching_reader_package(state, render):
        render = {**render, "reader_package_sha256": package["sha256"]}
    evidence_manifest = review_evidence_manifest(state)
    identity = _request_identity(state, render, evidence_manifest, focus=focus, paths=paths,
        target_ids=target_ids, previous_critique_id=previous_critique_id,
        response_path=response_path, scope=scope)
    final_read = runtime_phase and runtime_phase["phase_key"].startswith("final_argument:")
    if not fresh_review and (not runtime_phase or final_read):
        invocation = _invocation_identity(state, call_id, invocation_arguments)
        identities = [identity]
        if final_read and scope == "auto" and not any((focus, paths, target_ids, response_path, previous_critique_id)):
            identities.append(_request_identity(state, render, evidence_manifest, focus="", paths=None,
                target_ids=None, previous_critique_id="", response_path="", scope="full"))
        cached = await _same_review_observation(state, render, identities, invocation,
            evidence=evidence_manifest, arguments=invocation_arguments)
        if cached:
            return cached
    bibliography = await review_cited_bibliography(state, render)
    if _subject_freshness(state, render):
        return {"status": "error", "error": "准备审读时稿件已改变，请基于当前版本重试"}
    revision = render["source_revision"].removeprefix("sha256:")
    pdf_hash = str(render.get("pdf_sha256") or "").removeprefix("sha256:")
    snapshot_dir = paper_dir(state) / "review_snapshots" / f"{revision[:16]}-{pdf_hash[:16] if pdf_hash else 'source'}"
    ensure_directory(state, snapshot_dir)
    snapshot_pdf = snapshot_dir / "manuscript.pdf"
    from core.review_revision import _write_once, prepare_revision_context
    from .w_author import build_final_claim_targets
    from .w_deliver import review_evidence_manifest
    from .w_review_scope import build_review_request, review_request_hint

    manuscript_scope = _manuscript_scope(state)
    try:
        source_snapshots = []
        root = (worktree_root(state) or paper_dir(state).parent).resolve()
        for entry in render["source_manifest"]["files"]:
            original = (root / entry["path"]).resolve()
            if not original.is_relative_to(root):
                raise ValueError("Source snapshot escaped the project")
            raw = original.read_bytes()
            if "sha256:" + hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise ValueError("Source changed during review capture")
            frozen = snapshot_dir / "project" / original.relative_to(root)
            _write_once(state, frozen, raw)
            source_snapshots.append({**entry, "snapshot_path": str(frozen)})
        if not source_only:
            # Re-evaluate the archived text for this opinion even if its render
            # report predates the current checks. Do not rewrite a previous opinion.
            from .w_result_tables import range_count_questions
            verified_tex = [(entry["path"], Path(entry["snapshot_path"]).read_text("utf-8", errors="replace"))
                            for entry in source_snapshots if entry["path"].lower().endswith(".tex")]
            render = {**render, "table_threshold_questions": range_count_questions(verified_tex)}
            pdf_bytes = Path(render["pdf_path"]).read_bytes()
            page_bytes = (render_dir(state) / "pages.txt").read_bytes()
            if (hashlib.sha256(pdf_bytes).hexdigest() != pdf_hash
                    or "sha256:" + hashlib.sha256(page_bytes).hexdigest() != render.get("pages_sha256")):
                raise ValueError("Rendered bytes changed before the review snapshot; render again")
            from .w_arithmetic import printed_order_observations
            pages = page_bytes.decode("utf-8", errors="replace").split("\f")
            from .w_study_claims import study_passages
            render["study_passages"] = study_passages(pages)
            render["printed_arithmetic"] = {**(render.get("printed_arithmetic") or {}), **printed_order_observations(pages)}
            _write_once(state, snapshot_pdf, pdf_bytes)
            _write_once(state, snapshot_dir / "pages.txt", page_bytes)
        revision_context = prepare_revision_context(state, scope=manuscript_scope, snapshot_dir=snapshot_dir,
            previous_critique_id=previous_critique_id, response_path=response_path,
            inherited_report=read_report_observation(paper_dir(state) / "referee_report.json"))
        from .w_comparison_evidence import author_comparisons
        comparisons = author_comparisons(state, manifest=render["source_manifest"])
        final_targets = build_final_claim_targets(state, render=render)
        evidence_manifest = review_evidence_manifest(state)
        protocol_snapshots = []
        original_records = set(evidence_manifest.get("protocol_source_candidates", []))
        for entry in evidence_manifest["files"]:
            if entry["path"] not in original_records:
                continue
            original = (root / entry["path"]).resolve()
            if not original.is_relative_to(root):
                raise ValueError("Protocol source outside project")
            raw = original.read_bytes()
            if "sha256:" + hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise ValueError("Original protocol changed during review capture")
            frozen = snapshot_dir / "evidence" / entry["path"]
            _write_once(state, frozen, raw)
            protocol_snapshots.append({**entry, "snapshot_path": str(frozen)})
        identity = _request_identity(state, render, evidence_manifest, focus=focus, paths=paths,
            target_ids=target_ids, previous_critique_id=previous_critique_id,
            response_path=response_path, scope=scope)
        content = manuscript_content(state, binding=render)
        if not content.strip():
            raise ValueError("No actual manuscript source is available for scientific review")
        if _subject_freshness(state, render):
            raise ValueError("Source changed during review capture; no reviewer was started")
        review_request = build_review_request(state, focus=focus, paths=paths, target_ids=target_ids,
            targets=final_targets, render=render, evidence=evidence_manifest,
            revision_context=revision_context, snapshot_dir=snapshot_dir, content=content,
            scope=("full" if fresh_review and scope == "auto" and not (focus or paths or target_ids) else scope))
    except (OSError, ValueError) as exc:
        return {"status": "error", "error": f"Cannot prepare evidence-bound review: {exc}"}
    rounds = int(state.hook_state.get("writing_referee_rounds") or 0) + 1
    state.hook_state["writing_referee_rounds"] = rounds
    outline_meta = _optional_metadata(state, load_outline)
    crosswalk_audit = render.get("question_crosswalk_audit")
    if crosswalk_audit is None:
        from .w_project import project_tex_sources
        from .w_question_crosswalk import audit_question_crosswalk
        root_dir = (worktree_root(state) or paper_dir(state).parent).resolve()
        tex_pairs = []
        for tex_path in project_tex_sources(state, render=render):
            try:
                rel = str(tex_path.relative_to(root_dir)) if tex_path.is_relative_to(root_dir) else str(tex_path)
                tex_pairs.append((rel, tex_path.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
        crosswalk_audit = audit_question_crosswalk(
            state, brief=brief, outline=outline_meta, tex_sources=tex_pairs
        )
    metadata = {"format": "latex", "deliverable": False, "quality_status": "review_snapshot",
                "source_revision": render["source_revision"], "source_manifest": render["source_manifest"],
                "brief": brief, "outline": outline_meta, "mechanical_checks": render.get("hard_lines"),
                "bibliography_verification": bibliography.get("entries", []),
                "cited_duplicate_works": bibliography.get("cited_duplicate_works", []),
                "figure_crosswalk": _figure_crosswalk(state, render=render),
                "visual_review": "unverified", "review_focus": focus, "snapshot_for_run_id": state.run_id,
                "review_round": rounds, "review_tool_call_id": call_id,
                "manuscript_scope": manuscript_scope, "final_claim_targets": final_targets,
                "study_passages": render.get("study_passages", {}), "protocol_sources": protocol_snapshots,
                "review_request": review_request,
                "review_request_identity": identity,
                "review_request_arguments": {"paths": paths or [], "target_ids": target_ids or []},
                "review_execution_arguments": execution_arguments,
                "evidence_manifest": evidence_manifest, "evidence_revision": evidence_manifest["revision"],
                "revision_context": revision_context,
                "review_dialogue_arguments": {"previous_critique_id": previous_critique_id,
                                              "response_path": response_path}}
    from .w_format import format_context
    metadata["manuscript_format"] = format_context(state, render.get("source_manifest"))
    if package:
        metadata["reader_package"] = package
    from nodes.writing.work_owner import load_owner
    from shared.lib.scientific_assessments import pinned_assessment
    owner = load_owner(state) or {}
    initial = (owner.get("accepted") or {}).get("original_node_inputs") or {}
    directions = []
    conduct_changes = []
    for ref in initial.get("study_direction_sources") or []:
        record = pinned_assessment(state, ref)
        if record:
            if ((metadata.get("study_passages") or {}).get("registration_and_timing")
                    or any("registration_and_timing" in t.get("study_topics", []) for t in final_targets)):
                from .w_study_claims import recorded_material_changes
                changes = recorded_material_changes(state, record, (initial.get("writing_work") or {}).get("material_paths"))
                if changes:
                    conduct_changes.append({"artifact_id": ref["artifact_id"], "version": ref["version"],
                                            "content_hash": ref["content_hash"], "files": changes})
            premise = ((record.get("metadata") or {}).get("direction_choice") or {}).get("decisive_premise")
            if premise:
                directions.append({**{k: ref[k] for k in ("artifact_id", "version", "content_hash")},
                                   "decisive_premise": premise})
    if directions:
        metadata["study_direction_sources"] = directions
    if conduct_changes:
        metadata["study_material_change_history"] = conduct_changes
    if source_only:
        metadata.update(review_subject_mode="source_only", source_binding=render, source_snapshots=source_snapshots,
                        render_observation={key: render_observation[key] for key in
                            ("status", "error", "observation_status", "observation_error") if key in render_observation})
    else:
        metadata.update(frozen_inputs_root=str(snapshot_dir / "project"),
                        pdf_path=str(snapshot_pdf), pdf_sha256=render["pdf_sha256"],
                        pages_path=str(snapshot_dir / "pages.txt"), pages=render.get("pages"),
                        render_binding=render)
    # A focused or freshly requested independent read keeps its original scientific scope.
    # The owner recomputes the review subject from the revised files before its ordinary follow-up.
    if not any((fresh_review, focus, paths, target_ids)) and (scope == "auto" or final_read):
        from nodes.writing.scientific_responses import changed_review_navigation
        navigation = changed_review_navigation(state, render, revision_context)
        if navigation:
            metadata["scientific_revision_scope"] = navigation
    subject_hint = (
        '本轮只有源码：冻结原件位置见 metadata_key="source_snapshots"，不是编译依赖证明。可以查原图，不能声称看过成稿页面。'
        if source_only else
        '本轮绑定了 PDF 与同版编译输入。核实图表的印刷效果要看对应页，不能用文本提取代替；未看的页如实说明。')
    if package:
        subject_hint += ('若稿件称随稿提供数据或代码，直接用 read_artifact 的 metadata_key="reader_package" '
                         '查这版 ZIP 的成员或核对另行交付的附件；项目里有不等于读者拿到了。清单截短时按 full_list 查全。')
    if conduct_changes:
        subject_hint += (" The paper makes a claim about when study choices were made. "
                         "metadata.study_material_change_history records actual changes to assigned files in the "
                         "originating Analysis run. Compare these times, the proposed design and the reported results. "
                         "A code edit can implement an earlier plan; a file timestamp alone cannot prove prespecification.")
    if directions:
        subject_hint += (" metadata.study_direction_sources identifies versioned Analysis assumptions behind the "
                         "materials. If a central claim depends on one, compare the reported observation with a "
                         "different admissible explanation or measurement process. A signed study choice and an "
                         "exact numerical reproduction do not identify a physical cause.")
    if metadata.get("scientific_revision_scope"):
        subject_hint += (" A scientific question separate from earlier peer comments was assigned to the author. "
                         "scientific_revision_scope gives current passage locations where available and whether an "
                         "author argument was located. Reconstruct the inference from the paper and original evidence. "
                         "The author's response or its absence does not decide whether the inference holds.")
    if comparisons:
        metadata["numerical_comparisons"] = comparisons
        subject_hint += (" Inspect numerical_comparisons for quoted comparisons, hash-bound table rows, "
                         "named denominators and baseline treatments. Derivations depend on their stated model.")
    arithmetic = render.get("printed_arithmetic") or {}
    order_rows = [*arithmetic.get("order_findings", []), *arithmetic.get("order_questions", [])]
    if order_rows:
        hint_pages = sorted({row["page"] for row in order_rows})
        subject_hint += (f" Inspect the actual numerical comparisons on physical PDF pages {hint_pages}. "
            "render_binding.printed_arithmetic.order_findings/order_questions identify the expressions. "
            "Check the common scale, units, underlying precision and consequences for the argument.")
    if render.get("table_threshold_questions"):
        subject_hint += (" Inspect render_binding.table_threshold_questions for numerical ranges or detailed rows inconsistent with the "
                         "reported passing or failing fraction. Recompute the predicate on the original population.")
    if render.get("result_table_observations"):
        subject_hint += (" In render_binding.result_table_observations, keyed numerical rows differ from a project "
                         "result file. Check the actual file, parameter definitions and strata against the printed "
                         "table, derive the correct comparison, and trace its consequences through the main argument.")
    if render.get("source_prose_omissions"):
        subject_hint += (" The frozen render records source_prose_omissions with TeX lines and physical PDF pages. "
                         "Compare those manuscript passages with the printed conclusions.")
    if isinstance(outline_meta, dict) and outline_meta.get("question_crosswalk"):
        metadata["question_crosswalk"] = outline_meta["question_crosswalk"]
    if (crosswalk_audit or {}).get("findings"):
        metadata["question_crosswalk_audit"] = crosswalk_audit
        subject_hint += (" Inspect metadata.question_crosswalk_audit (and outline.question_crosswalk if declared) "
                         "for per-question count mismatches across manuscript tables or against upstream research_state, "
                         "and for any recycled or remapped question labels (e.g. Q1–Q5). Verify the counting basis and "
                         "ensure no recycled label silently transfers a verdict across distinct questions.")
    if evidence_manifest.get("study_comparisons"):
        subject_hint += ("审查 evidence_manifest.study_comparisons 的原判据、实际分母、最终阶段测量与 Analysis 处置。"
                         "仅有诊断、失配、失效或尚未解释的比较不能支持验证性主张。核对文献遗漏与“首次”断言；"
                         "如实报告失败、未匹配对照与可靠阴性结果是允许的。")
    if evidence_manifest.get("analysis_file_sources"):
        subject_hint += ("evidence_manifest.analysis_file_sources links the Analysis answer to its input and output files. "
                         "For a disputed decision, check which rule the original source actually specifies, the population "
                         "it covers, and what was measured. If several interpretations fit, report the conditional outcomes. ")
    if independent_first(metadata):
        metadata["independent_read"] = True
        subject_hint += ("本次整稿复审先独立检查当前论证和原始证据，用 open_review_dialogue 保存初判后再读历史。"
                         "逐条判断作者如何回应、原质疑是否成立，依据证据保留或修正初判。")
    elif revision_context:
        subject_hint += ('复审时用 metadata_key="revision_context" 查冻结的前轮意见和作者答复。'
                         '核实旧问题后记录实际处置，作者答复本身不证明问题已解决。')
    hint = (review_request_hint(review_request) + ("本轮重点：" + focus + "。" if focus else "") + subject_hint +
            '按已提供的 Writing review_spec 审读。针对具体主张查原件：read_artifact 用 metadata_key="evidence_manifest" '
            '找证据；用 read_claim_context 直接读本轮指派的稿件段落。不必从头翻整份 metadata 或逐项填表。'
            '有已查实的重大问题、还有工作未完时，可先用 record_manuscript_finding 保存位置、依据和影响。'
            '最后用一次 submit_scientific_review 提交独立意见及未核实之处。仅审读，不改稿。')
    if runtime_phase:
        if runtime_phase["phase_key"] == "initial_scientific_read":
            hint += "首稿先给出足以指导修稿的科学意见；缺图时说明哪条结论无法核实，最终排版另查。"
            if review_request["kind"] == "focused":
                hint += "先交付针对关键推断的审读意见，并列出未核范围；修订后仍需全文审读。"
        metadata.update(runtime_phase=runtime_phase, runtime_rubric_hint=hint)
        suffix = hashlib.sha256(runtime_phase["phase_key"].encode()).hexdigest()[:16]
        name = f"runtime_review_{runtime_phase['owner_digest'][:16]}_{suffix}"
    else:
        name = f"review_snapshot_{state.run_id}_{rounds}"
    snapshot = state.save_artifact("manuscript", name, content, metadata=metadata)
    state.append_transcript("writing_referee_started", round=rounds, subject_artifact_id=snapshot["id"],
                            source_revision=render["source_revision"], pdf_sha256=render.get("pdf_sha256"),
                            review_subject_mode="source_only" if source_only else "pdf")
    attempt = {"round": rounds, "subject_artifact_id": snapshot["id"], "render": render,
               "revision_context": revision_context,
               "evidence_manifest": evidence_manifest,
               **({"runtime_phase": runtime_phase} if runtime_phase else {}),
               "tool_call_id": call_id,
               "node_inputs": _review_inputs(state, snapshot["id"], snapshot["version"], metadata, hint)}
    state.hook_state["writing_active_review"] = attempt
    return await _dispatch_review_attempt(state, attempt)


async def _dispatch_review_attempt(state: Any, attempt: dict) -> dict:
    # Framework dispatch owns cancellation, checkpoints and child lifecycle.
    # Keeping the exact subject and inputs also makes replay after interruption
    # use Core's existing child dispatch rather than mint a different subject.
    forwarded = [attempt["subject_artifact_id"]]
    prior_id = ((attempt.get("revision_context") or {}).get("prior_critique") or {}).get("artifact_id")
    # Full re-readers get the authenticated history via the subject after their own reading.
    # Resuming an existing dispatch must preserve its exact original inputs.
    if prior_id and not attempt["node_inputs"].get("independent_read"):
        forwarded.append(prior_id)
    if attempt.get("runtime_phase"):
        from core.runtime_phase import dispatch_child, load
        subject = state.read_artifact(attempt["subject_artifact_id"])
        phase = attempt["runtime_phase"]
        phase_key = phase["phase_key"]
        identity = {"artifact_id": attempt["subject_artifact_id"], "version": subject["version"],
                    "content_hash": subject["content_hash"],
                    "evidence_revision": (subject.get("metadata") or {}).get("evidence_revision")}
        saved = load(state)["phases"].get(phase_key)
        if saved is not None:
            intent = saved["intent"]
            if (intent["request_identity"] != phase["owner_digest"] or intent["node_type"] != "_reviewer"
                    or intent["subject_identity"] != identity or intent["forward_artifact_ids"] != forwarded
                    or intent["read_only"] is not True):
                raise ValueError("Saved Writing review belongs to different work or a different subject")
            # Older phases started without subject_version in node_inputs.
            # Their already accepted dispatch keeps the exact original intent.
            result = await dispatch_child(state, phase_key=phase_key, **intent)
        else:
            result = await dispatch_child(state, phase_key=phase_key, request_identity=phase["owner_digest"],
                subject_identity=identity, node_type="_reviewer", node_inputs=attempt["node_inputs"],
                forward_artifact_ids=forwarded, read_only=True)
    else:
        result = await _run_node_tool(state, node_type="_reviewer", node_inputs=attempt["node_inputs"],
                                      forward_artifact_ids=forwarded)
    if (result.get("status") in {"unknown", "cancelled"}
            or result.get("outcome") == "unknown" or result.get("do_not_resubmit")):
        # Missing critique is not evidence of a failed child while the original
        # runtime operation is unsettled. Preserve that owner and do not mint a
        # replacement report or start another review.
        if result.get("child_run_id"):
            attempt.update(child_run_id=result["child_run_id"], pause_result=result,
                published_findings=published_review_findings(state, result["child_run_id"], attempt["subject_artifact_id"]))
        return result
    if result.get("status") == "pause":
        result = {**result, "published_findings": published_review_findings(
            state, result["child_run_id"], attempt["subject_artifact_id"])}
        attempt.update(child_run_id=result["child_run_id"], pause_result=result)
        write_json(state, paper_dir(state) / "referee_report.json", {"status": "pending",
            "round": attempt["round"], "subject_artifact_id": attempt["subject_artifact_id"],
            "reviewer_run_id": result["child_run_id"], "source_revision": attempt["render"]["source_revision"],
            "published_findings": result["published_findings"]})
        return {**result, "subject_artifact_id": attempt["subject_artifact_id"]}
    return await _record_review(state, attempt, result)


async def _record_review(state: Any, attempt: dict, result: dict) -> dict:
    render, rounds = attempt["render"], attempt["round"]
    snapshot = {"id": attempt["subject_artifact_id"]}
    candidates = [a for a in (result.get("all_child_artifacts") or result.get("imported_artifacts") or [])
                  if isinstance(a, dict) and a.get("id") and a.get("type") == "review_critique"]
    child_id = result.get("child_run_id")
    published = published_review_findings(state, child_id, snapshot["id"])
    # A real child can use the shared project store or a run-local store. Resolve
    # its actual credential through the native reader, not the caller's store
    # alone, and never mistake another same-role run's output for this child.
    admitted = []
    rejected = []
    for row in candidates:
        observed = await read_native_critique(state, child_id, row["id"], snapshot["id"])
        if observed.get("status") == "success":
            admitted.append((row, observed))
        else:
            rejected.append({"artifact_id": row["id"], "observation": observed})
    previous = read_report_observation(paper_dir(state) / "referee_report.json")
    if ((attempt.get("tool_call_id") or attempt.get("runtime_phase"))
            and previous.get("tool_call_id") == attempt.get("tool_call_id")
            and previous.get("runtime_phase") == attempt.get("runtime_phase")
            and previous.get("round") == rounds
            and previous.get("subject_artifact_id") == snapshot["id"]
            and previous.get("reviewer_run_id") == child_id
            and previous.get("critique_artifact_id") in {row["id"] for row, _ in admitted}):
        # The report can commit before the parent's final receipt/checkpoint.
        # Revalidate the same native credential; never mint a second review.
        errors = _subject_freshness(state, render) + await review_binding_errors(state, previous, render)
        if errors:
            previous.update(status="error", error="审读未绑定当前版本：" + "；".join(errors))
        else:
            previous["status"] = "success"
            previous.pop("error", None)
        previous["review_observations"] = review_consistency(previous) + errors
        previous["published_findings"] = published
        write_json(state, paper_dir(state) / "referee_report.json", previous)
        state.hook_state.pop("writing_active_review", None)
        return _review_receipt(previous)
    if not admitted or not child_id:
        partials = [item["observation"]["partial_opinion"] for item in rejected if item["observation"].get("partial_opinion")]
        report = {"status": "error", "round": rounds, "source_revision": render["source_revision"],
                  "pdf_sha256": render.get("pdf_sha256"), "review_subject_mode": render.get("review_subject_mode", "pdf"), "subject_artifact_id": snapshot["id"],
                  "tool_call_id": attempt.get("tool_call_id"), "reviewer_run_id": child_id,
                  "error": "reviewer 未产出可读取的原生 review_critique", "child_result": result,
                  "unverified_candidate_observations": rejected, "published_findings": published,
                  "partial_opinions": partials, "complete_review": False}
        if partials or published:
            report["review_incomplete"] = True
            report["next"] = ("Use these attributed observations to revise or rebut the affected passages now. "
                              "If a consequential question remains, focus any follow-up on that question and its evidence.")
            if partials or result.get("child_status") in {"completed", "incomplete"}:
                report["status"] = "partial"
        write_json(state, paper_dir(state) / "referee_report.json", report)
        state.hook_state.pop("writing_active_review", None)
        return report
    row, read = admitted[-1]
    critique_id = row["id"]
    critique = read["artifact"]
    native = read["native"]
    report = {"status": "success", "round": rounds, "reviewer_run_id": child_id, "published_findings": published,
              **({"runtime_phase": attempt["runtime_phase"]} if attempt.get("runtime_phase") else {}),
              "tool_call_id": attempt.get("tool_call_id"),
              "critique_artifact_id": critique_id, "critique_version": critique.get("version"), "subject_artifact_id": snapshot["id"],
              "source_revision": render["source_revision"], "pdf_sha256": render.get("pdf_sha256"),
              "review_subject_mode": render.get("review_subject_mode", "pdf"),
              "evidence_manifest": attempt.get("evidence_manifest"),
              "evidence_revision": (attempt.get("evidence_manifest") or {}).get("revision"),
              "native_verdict": native.get("verdict"), "verdict": native.get("verdict"),
              "scores": native.get("per_dimension_scores") or {}, "concerns": native.get("concerns") or [],
              "comments": native.get("concerns") or [], "summary": native.get("summary"),
              "recommended_action": native.get("recommended_action") or {},
              "unverified_checks": native.get("unverified_checks") or [],
              "review_incomplete": bool((critique.get("metadata") or {}).get("review_incomplete")),
              "review_subject": native.get("review_subject"), "visual_review": "unverified",
              "mechanical_hard_lines_passed": bool((render.get("hard_lines") or {}).get("passed")), "pages": render.get("pages")}
    for key in ("revision_review", "final_claim_checks", "final_claim_coverage", "visual_inspections", "manuscript_scope", "review_request", "review_scope", "unbound_observations", "prior_staged_decisions"):
        if key in native:
            report[key] = native[key]
    visual = native.get("visual_inspections") or []
    current = [row for row in visual if row.get("completed") and row.get("visual_status") == "observed"
               and row.get("wire_request_sha256") and row.get("images")
               and render.get("pdf_sha256")
               and row.get("source_sha256") == render["pdf_sha256"].removeprefix("sha256:")]
    pages_seen = {image.get("page") for row in current for image in row.get("images") or []
                  if image.get("crop") in (None, [], [0, 0, 1, 1])}
    if current:
        page_count = int(render.get("pages") or 0)
        report["visual_review"] = ("completed" if page_count and pages_seen == set(range(1, page_count + 1)) else "partial")
    report["visual_pages_seen"] = sorted(page for page in pages_seen if isinstance(page, int))
    report["reviewer_additional_sources"] = reviewer_source_audit(state, child_id, attempt.get("evidence_manifest") or {})
    errors = _subject_freshness(state, render) + await review_binding_errors(state, report, render)
    if errors:
        report.update(status="error", error="审读未绑定当前版本：" + "；".join(errors))
    report["review_observations"] = review_consistency(report) + errors
    write_json(state, paper_dir(state) / "referee_report.json", report)
    state.hook_state.pop("writing_active_review", None)
    state.append_transcript("writing_referee", round=rounds, verdict=report["native_verdict"],
                            subject_artifact_id=snapshot["id"], critique_artifact_id=critique_id,
                            source_revision=render["source_revision"], review_findings=len(report["review_observations"]))
    return _review_receipt(report)


def _review_receipt(report: dict) -> dict:
    focused = (report.get("review_request") or {}).get("kind") == "focused"
    return {**{key: value for key, value in report.items() if key != "ready_blockers"},
            "full_scope_opinion_received": (report.get("status") == "success" and bool(report.get("critique_artifact_id"))
                                 and (report.get("review_request") or {}).get("kind") == "full"),
            "review_observations": report.get("review_observations") or report.get("ready_blockers") or [],
            "next": ("本次是聚焦问题审读，整篇未核查范围保留，不必重跑全篇或填满记录。" if focused else "") +
                    "按实际科学问题继续修订或核查；原生审读的缺口与未知保留。现有稿件随时可导出，不需为结束补评分、记录或作者备注。"}


async def _recover_referee_review(arguments: dict, *, state: Any, tool_call_id: str) -> dict | None:
    """Collect only this call's existing child and immutable native review subject."""
    from core import child_dispatch

    reuse = state.hook_state.get("writing_last_review_reuse") or {}
    if (tool_call_id and reuse.get("invocation_identity") == _invocation_identity(state, tool_call_id, arguments)
            and reuse.get("result")):
        return {"result": {**reuse["result"], "recovered_original_observation": True,
            "note": "Recovered this call's original reused observation and its recorded source/scope identities, not another review or proof about subsequent edits."}}

    saved = child_dispatch.checkpoint(state) or {}
    active = state.hook_state.get("writing_active_review") or {}
    report = read_report_observation(paper_dir(state) / "referee_report.json")
    child_id = (active.get("child_run_id") if active.get("tool_call_id") == tool_call_id
                else report.get("reviewer_run_id") if report.get("tool_call_id") == tool_call_id else None)
    records = [record for record in saved.get("child_dispatches", {}).values()
               if record.get("call_id") == tool_call_id and record.get("node_type") == "_reviewer"
               and not record.get("background") and record.get("child_run_id") == child_id]
    if not child_id or len(records) != 1:
        return None
    record = records[0]
    inputs = (record.get("execution") or {}).get("node_inputs") or {}
    subject_id = inputs.get("artifact_id")
    if inputs.get("producer_run_id") != state.run_id or inputs.get("source_node_type") != "writing":
        return None
    snapshot = state.read_artifact(subject_id) or {}
    metadata = snapshot.get("metadata") or {}
    if active:
        if (active.get("tool_call_id") != tool_call_id
                or active.get("child_run_id") != record["child_run_id"]
                or active.get("subject_artifact_id") != subject_id):
            return None
        attempt = active
    else:
        if (report.get("tool_call_id") != tool_call_id
                or report.get("reviewer_run_id") != record["child_run_id"]
                or report.get("subject_artifact_id") != subject_id):
            return None
        attempt = {"round": metadata.get("review_round"), "render": metadata.get("source_binding") or metadata.get("render_binding"),
                   "subject_artifact_id": subject_id, "tool_call_id": tool_call_id,
                   "revision_context": metadata.get("revision_context"),
                   "evidence_manifest": metadata.get("evidence_manifest")}
    if (metadata.get("snapshot_for_run_id") != state.run_id
            or metadata.get("review_tool_call_id") != tool_call_id
            or metadata.get("review_focus") != arguments.get("focus", "")
            or (metadata.get("review_request_arguments") or {"paths": [], "target_ids": []}) != {
                "paths": arguments.get("paths") or [], "target_ids": arguments.get("target_ids") or []}
            or (metadata.get("source_binding") or metadata.get("render_binding")) != attempt.get("render")
            or metadata.get("review_round") != attempt.get("round")
            or (metadata.get("review_execution_arguments") or {"scope": "auto", "fresh_review": False}) != {
                "scope": arguments.get("scope", "auto"), "fresh_review": arguments.get("fresh_review", False),
                **({"source_only": True} if arguments.get("source_only") else {}),
                **({"mode": arguments["mode"]} if arguments.get("mode", "auto") != "auto" else {})}
            or (metadata.get("review_dialogue_arguments") or {"previous_critique_id": "", "response_path": ""}) != {
                "previous_critique_id": arguments.get("previous_critique_id", ""),
                "response_path": arguments.get("response_path", "")}):
        return None
    _, summary = child_dispatch.child_facts(state, record)
    if summary is None:
        return None
    result = await _record_review(state, attempt, {"child_run_id": record["child_run_id"],
        "all_child_artifacts": summary.get("artifacts") or [], "child_status": summary.get("status")})
    return {"result": result}


def _compact_referee_result(raw):
    from core.review_observations import review_observations
    report = json.loads(raw)
    binding = {key: report[key] for key in (
        "status", "tool_call_id", "reviewer_run_id", "subject_artifact_id", "critique_artifact_id",
        "critique_version", "source_revision", "pdf_sha256", "round", "error",
    ) if key in report}
    return json.dumps({**review_observations(report), **binding}, ensure_ascii=False)


register_tool(ToolDefinition(name="referee_review", result_compactor=_compact_referee_result,
    description="按实际科学问题请求独立审读。完整源码/PDF可读；focus、paths、target_ids可聚焦修订，自动提供与前轮真实源码/来源变化；已核修订可复用原意见；续查新回复信请指定 response_path，新问题请指定 focus。未检查范围和旧重大问题保留，不继承科学通过。可带response_path证据答复；审读不是交付或结束的许可。",
    parameters_schema={"type": "object", "properties": {"focus": {"type": "string"},
        "mode": {"type": "string", "enum": ["auto", "source", "pdf"], "description": "Default auto attaches a real current PDF when available, otherwise reviews the actual frozen source project without a PDF. source always reviews source only; pdf explicitly requires a current PDF for page/layout work. No mode certifies science or permits export."},
        "source_only": {"type": "boolean", "description": "Alias for an explicit source-only scientific review, independent of missing/stale builds. Final PDF layout remains unseen; cannot combine with mode=pdf."},
        "scope": {"type": "string", "enum": ["auto", "full", "focused"], "description": "Default auto: initial full review, then focus on actual revision consequences and prior concerns. Explicit full requests a whole-paper assessment; scope is not approval."},
        "fresh_review": {"type": "boolean", "description": "Request another independent assessment even if the source/PDF/evidence and question are identical. With auto scope and no focus, paths or targets, this is a whole-paper review. Otherwise an authenticated identical previous observation can be returned explicitly as reused, never a new review."},
        "paths": {"type": "array", "items": {"type": "string"}, "description": "Optional project-relative source paths/directories to focus on. Selectors do not restrict the reviewer's project access or certify unaffected claims."},
        "target_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional existing final_claim_targets IDs. Unmatched selectors are reported; other relevant targets may still be checked."},
        "previous_critique_id": {"type": "string", "description": "Optional actual native critique ID, especially for an inherited manuscript; cannot replace this session's newer review."},
        "response_path": {"type": "string", "description": "Project-local author response file. Identify each concern, proposed correction/rebuttal/narrowing and actual evidence/calculation locations. Pass this path when the revised response or evidence introduced there needs review. Its original bytes are frozen."}}},
    allowed_node_types=["writing"], interrupted_recovery=_recover_referee_review), _referee_review)
