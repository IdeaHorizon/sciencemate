"""Observe the final workspace without granting or vetoing loop completion."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.loop_hooks import LoopHook, register_loop_hook


async def writing_delivery_observations(state: Any) -> dict:
    """Read actual delivery identities; never repair files or decide task outcome."""
    from .tools.w_common import paper_dir
    from .tools.w_deliver import (file_sha, manuscript_revision, render_freshness,
                                  review_binding_errors, review_consistency, read_report_observation)

    paper = paper_dir(state)
    receipt = state.hook_state.get("writing_delivery_receipt") or {}
    render = read_report_observation(paper / "render_report.json")
    record = state.read_artifact(receipt.get("artifact_id") or "") if receipt else None
    observations = []
    available_files = []
    output_root = paper.resolve()
    rejected_output = False
    from .tools.w_project import manuscript_main, project_argument_sources
    try:
        main = manuscript_main(state)
        sources = [main] if main.is_file() else project_argument_sources(state)
    except (ValueError, OSError, KeyError) as exc:
        sources = []
        observations.append(f"Source navigation unavailable: {type(exc).__name__}: {exc}")
    for source in sources:
        resolved_source = source.resolve()
        if not resolved_source.is_relative_to(output_root):
            rejected_output = True
            observations.append("Source link target is outside the author's actual output directory.")
            continue
        available_files.append({"path": str(resolved_source), "sha256": file_sha(resolved_source),
                                "kind": "source", "basis": "editable_source", "current": True})
    render_event = None
    if state.transcript_path.is_file():
        with state.transcript_path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if row.get("event") == "writing_render" and row.get("render_run_id") == state.run_id:
                    render_event = row
    pdf_path = render.get("pdf_path") or (render_event or {}).get("pdf_path")
    resolved_pdf = Path(pdf_path).resolve() if pdf_path else None
    if resolved_pdf is not None and not resolved_pdf.is_relative_to(output_root):
        rejected_output = True
        observations.append("Recorded PDF path is outside the author's actual output directory.")
        pdf_path = None
        resolved_pdf = None
        # Historical execution identity does not grant access to a new symlink
        # target. Downstream byte observations must not follow that target.
        render = {**render, "pdf_path": None}
    actual_pdf_sha = file_sha(resolved_pdf)
    if actual_pdf_sha:
        executed = bool(render_event and render_event.get("ok")
            and render_event.get("pdf_path") == pdf_path
            and render_event.get("pdf_sha256") == actual_pdf_sha
            and render_event.get("source_revision") == render.get("source_revision"))
        try:
            current = executed and not render_freshness(state, render)
        except (ValueError, OSError, KeyError) as exc:
            current = False
            observations.append(f"Current compilation identity is unverified: {type(exc).__name__}: {exc}")
        available_files.append({"path": str(resolved_pdf),
            "sha256": actual_pdf_sha, "kind": "pdf", "basis": "current_render" if current else "observed_file",
            "current": current, "render_run_id": render.get("render_run_id")})
    registration = None
    if not receipt or not record:
        observations.append("No submitted snapshot; workspace files remain available.")
    else:
        from core.artifact_delivery import submission_status
        registration = ({"registered": False, "errors": ["An output link target left the author's output domain."]}
                        if rejected_output else submission_status(record, getattr(state, "project_worktree", None)))
        observations.extend(registration.get("errors") or [])
        metadata = record.get("metadata") or {}
        if registration.get("registered") and isinstance(metadata.get("delivery_snapshot"), dict):
            for key, kind in (("pdf_path", "pdf"), ("source_path", "source"),
                              ("source_bundle_path", "source_bundle"), ("author_notes_path", "author_notes")):
                project = Path(getattr(state, "project_worktree", None) or output_root.parent).resolve()
                path = (project / metadata[key]).resolve() if metadata.get(key) else None
                if path is not None and path.is_relative_to(output_root):
                    available_files.append({"path": str(path), "sha256": metadata.get(key[:-5] + "_sha256"),
                        "kind": kind, "basis": "submitted_snapshot", "source_revision": metadata.get("source_revision"),
                        "current": registration.get("working_copy_matches") is True})
        from core.ledger import sha256_text
        if (record.get("version") != receipt.get("artifact_version")
                or record.get("content_hash") != receipt.get("artifact_content_hash")
                or record.get("content_hash") != sha256_text(record.get("content") or "")):
            observations.append("Submitted source snapshot differs from its recorded bytes/version.")
        try:
            manifest = (record.get("metadata") or {}).get("source_manifest") or {}
            if manifest.get("dependency_mode") == "review_source_tree":
                from .tools.w_project import review_source_freshness
                observations.extend(review_source_freshness(state, manifest))
            elif receipt.get("source_revision") != manuscript_revision(state)["revision"]:
                observations.append("Workspace compilation inputs changed after this snapshot.")
        except (ValueError, OSError, KeyError) as exc:
            observations.append(f"Submitted input identity is unverified: {type(exc).__name__}: {exc}")
        if receipt.get("delivery_format") != "source_only":
            if not rejected_output:
                observations.extend(render_freshness(state, render))
            if receipt.get("pdf_sha256") != render.get("pdf_sha256"):
                observations.append("Rendered PDF differs from the submitted snapshot.")
        notes = paper / "author_notes.md"
        notes_sha = file_sha(notes) if notes.resolve().is_relative_to(output_root) else None
        if notes_sha != receipt.get("author_notes_sha256"):
            observations.append("Author notes differ from the optional submitted notes.")
    referee = read_report_observation(paper / "referee_report.json")
    try:
        review_observations = review_consistency(referee)
        binding_errors = await review_binding_errors(state, referee, render) if referee else ["No native review recorded."]
    except Exception as exc:
        review_observations = [f"Review observations unavailable: {type(exc).__name__}: {exc}"]
        binding_errors = ["Review identity remains unverified."]
    try:
        if receipt.get("delivery_format") == "source_only" and ((record or {}).get("metadata") or {}).get("source_manifest", {}).get("dependency_mode") == "review_source_tree":
            from .tools.w_project import review_source_manifest
            current_revision = review_source_manifest(state)["revision"]
        else:
            current_revision = manuscript_revision(state)["revision"]
    except (ValueError, OSError, KeyError) as exc:
        current_revision = None
        observations.append(f"Compilation input identity unavailable: {type(exc).__name__}: {exc}")
    submitted_metadata = (record or {}).get("metadata") or {}
    observed_pdf = bool((registration or {}).get("registered") and receipt.get("delivery_format") == "pdf"
                        and receipt.get("pdf_sha256") == submitted_metadata.get("pdf_sha256"))
    return {
        "artifact_id": receipt.get("artifact_id"), "delivery_format": receipt.get("delivery_format"),
        "available_files": available_files, "render_run_id": render.get("render_run_id"),
        "source_revision": receipt.get("source_revision"),
        "current_revision": current_revision,
        "pdf_sha256": (receipt.get("pdf_sha256") if record and (record.get("metadata") or {}).get("delivery_snapshot")
                       else actual_pdf_sha) if receipt.get("delivery_format") == "pdf" else None,
        "working_pdf_sha256": actual_pdf_sha,
        "quality_status": receipt.get("quality_status"), "quality_status_basis": "author_declared",
        "registration": registration, "observations": observations,
        "review_observations": review_observations, "review_binding_errors": binding_errors,
        "measured_passage_coverage": (((record.get("metadata") or {}).get("measurement_trace") or {}).get("passage_coverage")
                                     if record and (registration or {}).get("registered") else None),
        "visual_review": submitted_metadata.get("visual_review", "unverified") if observed_pdf else "unverified",
        "visual_pages_seen": submitted_metadata.get("visual_pages_seen", []) if observed_pdf else [],
        "review_subject_visual_review": referee.get("visual_review", "unverified"),
        "final_claim_coverage": referee.get("final_claim_coverage"),
        "note": "Observed identities and checks do not certify scientific quality or determine task completion.",
    }


async def observe_writing_end(ctx: Any, _result: Any = None) -> None:
    # Core owns real process/side-effect uncertainty. Missing or malformed quality
    # observations must never become provider_unavailable or a completion retry.
    try:
        facts = await writing_delivery_observations(ctx.state)
    except Exception as exc:
        facts = {"observation_status": "unavailable", "error": f"{type(exc).__name__}: {exc}"}
    ctx.state.append_transcript("writing_delivery_observed", **facts)


register_loop_hook(LoopHook(name="writing_delivery_observation",
    description="Observe final source/PDF/review facts without deciding completion or task outcome.",
    on_end=observe_writing_end))
