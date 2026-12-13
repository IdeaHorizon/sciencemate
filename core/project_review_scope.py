"""Bind the actual project or working-file subject before dispatching its reviewer."""
from __future__ import annotations

import hashlib
import json
import os
import tarfile
import zipfile
from pathlib import Path

from core import materials
from core.paths import home
from shared.lib.filelock import exclusive
from core.artifact_capabilities import save_typed_artifact
from core.ledger import sha256_text


SCOPE_TYPE = "project_material_scope"


def _sources(state, selected=None):
    root = Path(state.project_worktree).resolve()
    refs = materials.inventory(root)
    if selected is not None:
        if not isinstance(selected, list) or not selected:
            raise ValueError("material_paths must identify one or more uploaded originals.")
        chosen = {}
        for raw in selected:
            match = next((ref for ref in refs if raw in
                          (ref.path, str(root / ref.path), ref.path + ".extracted", str(root / ref.path) + ".extracted")), None)
            if match is None:
                raise ValueError("A selected path has no upload receipt. Select the original sources/<name> or an existing native artifact.")
            chosen[match.path] = match
        refs = list(chosen.values())
    if not refs:
        return []
    pool = materials.pool_root(root)
    return [materials.verified_upload(root, pool, ref) for ref in sorted(refs, key=lambda item: item.path)]


def _identity(aid, record):
    return {"artifact_id": aid, "version": record["version"], "content_hash": record["content_hash"]}


def verify_review_subject(state, aid, record, pin):
    identity = _identity(aid, record)
    if not isinstance(pin, dict) or any(pin.get(key) != value for key, value in identity.items()):
        raise ValueError("The selected review_subject version or content_hash has changed. Select the intended saved version.")
    if record["type"] == "manuscript" and (record.get("metadata") or {}).get("delivery_snapshot"):
        from core.artifact_delivery import submission_status
        status = submission_status(record, state.project_worktree)
        if not status["registered"]:
            raise ValueError("The source or file package for the pinned manuscript cannot be verified. "
                             "For a current revision, return to its original Writing author to recover the files.")


def manuscript_review_options(state, manuscripts):
    """Offer verifiable current submissions from this coordinator's actual writers."""
    from core.artifact_delivery import submission_status
    from shared.lib.scientific_assessments import actual_child

    candidates = []
    earlier = []
    authors = {path.parent.name for path in state.root.parent.glob("*/writing_owner.json")
               if actual_child(state, path.parent.name, node_type="writing")}
    for row in manuscripts:
        aid = row["id"]
        record = state.read_artifact(aid)
        meta = (record or {}).get("metadata") or {}
        if (not record or record.get("produced_by_node_type") != "writing"
                or not meta.get("delivery_snapshot")):
            continue
        status = submission_status(record, state.project_worktree)
        author = status.get("submitted_by_run_id")
        if not actual_child(state, author, node_type="writing"):
            continue
        authors.add(author)
        if not (status["registered"] and status["working_copy_matches"]):
            earlier.append({"author_run_id": author, "artifact_id": aid, "version": record["version"],
                            "archived_files_verified": status["registered"],
                            "manuscript_path": (meta.get("manuscript_scope") or {}).get("manuscript_path")})
            continue
        candidates.append({"author_run_id": author, "review_subject": _identity(aid, record),
            **{key: meta.get(key) for key in ("source_revision", "pdf_sha256", "delivery_format",
                                               "pdf_path", "source_bundle_path")}})
    return {"current_registered": candidates, "other_submissions": earlier, "original_author_run_ids": sorted(authors),
            "guidance": "Current matches the registered source inputs and any paired PDF. Select the intended saved "
                        "version with node_inputs.review_subject. For a working revision with no matching submission, "
                        "continue its existing Writing author to recover or register the current files."}


def bind_focused(state, inputs, forwarded=None):
    """A coordinator can request an opinion on a saved record or a specific working note."""
    from core.project_workspace import ordinary_workspace_file
    from shared.lib.filesystem import open_regular_input

    inputs = dict(inputs)
    target = inputs.get("artifact_id") or inputs.get("review_target")
    selected = forwarded or inputs.get("selected_input_ids") or []
    if not target and len(selected) == 1:
        target = selected[0]
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Select the object of this review before dispatch. Set node_inputs.artifact_id "
                         "to its saved record, or node_inputs.review_target to the project-relative "
                         "path of the working text. Other files in the task are supporting evidence.")
    aid = state.resolve_artifact_id(target)
    if not aid:
        if inputs.get("review_target") != target or inputs.get("artifact_id"):
            raise ValueError("The selected artifact does not exist. For a working text, supply its "
                             "project-relative path in node_inputs.review_target.")
        root = Path(state.project_worktree).resolve()
        path = root / target
        if Path(target).is_absolute() or not ordinary_workspace_file(root, path, source=True):
            raise ValueError("Select a readable project-relative working text as the review_target.")
        with os.fdopen(open_regular_input(path), "rb") as source:
            before = os.fstat(source.fileno())
            try:
                content = source.read().decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("For a binary document select its registered artifact or uploaded original.") from exc
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_ctime_ns, before.st_mtime_ns) != (after.st_size, after.st_ctime_ns, after.st_mtime_ns):
                raise ValueError("The working file changed while it was being read. Select the current version again.")
        if not content.strip() or "\x00" in content:
            raise ValueError("The review_target must contain reviewable text.")
        relative = path.relative_to(root).as_posix()
        name = sha256_text(json.dumps([relative, sha256_text(content)]))

        with exclusive(home() / "locks" / "material-review" / name):
            aid = "review_input__" + name
            existing = state.read_artifact(aid)
            if existing is None:
                aid = state.save_artifact("review_input", name, content,
                                          metadata={"reviewed_working_path": relative})["id"]
            elif existing.get("content") != content or (existing.get("metadata") or {}).get("reviewed_working_path") != relative:
                raise ValueError("The saved review input conflicts with the selected working file.")
    record = state.read_artifact(aid)
    if not record:
        raise ValueError("The selected review record is unavailable.")
    inputs["artifact_id"] = aid
    inputs["review_subject"] = _identity(aid, record)
    return bind(state, inputs, selected)


def bind(state, inputs, forwarded=None):
    """Bind the selected native subject or uploaded originals. Forwarded records provide context."""
    inputs = dict(inputs)
    pin = inputs.get("review_subject")
    selected = inputs.get("artifact_id") or inputs.get("review_target")
    if pin is not None:
        if (not isinstance(pin, dict) or not isinstance(pin.get("artifact_id"), str)
                or not pin["artifact_id"] or type(pin.get("version")) is not int or pin["version"] < 1
                or not isinstance(pin.get("content_hash"), str) or not pin["content_hash"]):
            raise ValueError("review_subject needs the saved artifact_id, version and content_hash.")
        if selected and (not isinstance(selected, str) or state.resolve_artifact_id(selected) != pin["artifact_id"]):
            raise ValueError("The explicit artifact and versioned review_subject identify different objects.")
        selected = pin["artifact_id"]
    material_paths = inputs.get("material_paths")
    if not selected and material_paths is None and inputs.get("producer_run_id"):
        candidates = [row["id"] for row in state.list_artifacts()
                      if state.artifact_head(row["id"]).produced_by_run_id == inputs["producer_run_id"]]
        if len(candidates) != 1:
            raise ValueError("Choose the primary artifact_id of the requested producer; its run does not identify exactly one visible record.")
        selected = candidates[0]
    if selected:
        aid = state.resolve_artifact_id(selected) if isinstance(selected, str) else None
        if not aid:
            raise ValueError("The assigned review object is not a registered artifact. Use its native artifact_id or select uploaded originals in material_paths.")
    else:
        existing = [row for row in state.list_artifacts() if row["type"] not in (SCOPE_TYPE, "review_critique")]
        if material_paths is None and (existing or forwarded or inputs.get("selected_input_ids")):
            raise ValueError("Select the primary artifact_id or review_subject, or choose uploaded originals with material_paths. "
                             "Forwarded records remain reference material. list_artifacts(artifact_type='manuscript') "
                             "shows registered versions matching the original author's working files and identifies the author for recovery.")
        if state.node_type != "_orchestrator" or not state.project_worktree:
            raise ValueError("Choose a registered artifact_id, or have the project coordinator dispatch the review of its uploaded originals.")
        sources = _sources(state, material_paths)
        if not sources:
            raise ValueError("No uploaded original or registered review target is available. If a research plan is requested, dispatch Analysis to prepare one, then review its artifact_id.")
        content = json.dumps({"scope": "uploaded_originals", "sources": sources}, ensure_ascii=False, sort_keys=True)
        name = "intake_" + sha256_text(content)[:48]
        aid = SCOPE_TYPE + "__" + name
        with exclusive(home() / "locks" / "material-review" / name):
            current = state.read_artifact(aid)
            if current is None:
                aid = save_typed_artifact(state, artifact_type=SCOPE_TYPE, name=name, content=content)["id"]
            elif current.get("content") != content or current.get("content_hash") != sha256_text(content):
                raise ValueError("The registered intake scope's content differs from its original digest. Restore it before assigning this review.")
        inputs["material_review_scope"] = ("This assignment reviews the uploaded originals. Identify the inspected sources, "
            "archive members, locations and limitations in the opinion. Forwarded opinions and subsequent working revisions "
            "are separate from this subject.")
    rec = state.read_artifact(aid)
    if not rec or sha256_text(rec["content"]) != rec["content_hash"]:
        raise ValueError("The registered subject's bytes have changed. Select or register the correct version before dispatch.")
    if selected and rec["type"] == SCOPE_TYPE:
        _validate_material_record(state, rec)
    assigned = _identity(aid, rec)
    if pin is not None:
        verify_review_subject(state, aid, rec, pin)
    inputs["artifact_id"] = aid
    if state.project_worktree or pin is not None:
        inputs["project_review_assignment"] = assigned
    return inputs


def observe_material_read(state, result):
    if getattr(state, "node_type", None) != "_reviewer":
        return
    assignment = (state.hook_state.get("node_inputs") or {}).get("project_review_assignment") or {}
    if not str(assignment.get("artifact_id", "")).startswith(SCOPE_TYPE + "__"):
        return
    reads = state.hook_state.setdefault("project_material_reads", {})
    for observed in result.get("_source_observations", []):
        if observed.get("read_chars") and observed.get("read_lines"):
            reads[observed["path"]] = {"sha256": observed["sha256"], "source_bytes": result["size_bytes"],
                                      "offset": observed["offset"], "read_lines": observed["read_lines"],
                                      "method": observed["extraction"]}


def material_locator_in_scope(state, aid, reference):
    """Accept an original or an observed member as a locator within this assigned review."""
    if reference == aid:
        return True
    raw = Path(reference)
    if ".." in raw.parts:
        return False
    root = Path(state.project_worktree)
    path = raw if raw.is_absolute() else root / raw
    if path == state.find_artifact_path(aid):
        return True
    record = state.read_artifact(aid)
    if not record or record.get("type") != SCOPE_TYPE:
        return False
    sources = json.loads(record["content"])["sources"]
    reads = state.hook_state.get("project_material_reads") or {}
    visual = {v.get("source_path") for v in state.hook_state.get("visual_source_inspections") or [] if v.get("completed")}
    for row in sources:
        original = root / row["path"]
        extracted = original.with_name(original.name + ".extracted")
        if path in (original, extracted) or (path.is_relative_to(extracted) and (str(path) in reads or str(path) in visual)):
            return True
    return False


def _archive_observations(original, candidates):
    """Bind actually inspected working files to original member bytes without extracting another tree."""
    checked = {}
    def inspect(name, size, opener):
        name = name.removeprefix("./")
        view = candidates.get(name)
        if not view or view.get("source_bytes") != size:
            return
        with opener() as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == view["sha256"]:
                checked[name] = view
    try:
        if zipfile.is_zipfile(original):
            with zipfile.ZipFile(original) as archive:
                for info in archive.infolist():
                    if not info.is_dir():
                        inspect(info.filename, info.file_size, lambda: archive.open(info))
        else:
            with tarfile.open(original, mode="r|*") as archive:
                for info in archive:
                    if info.isfile():
                        inspect(info.name, info.size, lambda: archive.extractfile(info))
    except (ValueError, OSError, EOFError, RuntimeError, zipfile.BadZipFile, tarfile.TarError):
        pass  # Unavailable members remain outside the bound observations.
    return checked


def _validate_material_record(state, record):
    sources = json.loads(record["content"])["sources"]
    expected = _sources(state, [row["path"] for row in sources])
    if expected != sources:
        raise ValueError("This material scope changed after dispatch. Review the newly registered original scope.")
    return sources


def material_review_coverage(state, record):
    """Report read windows or pixel inspections actually bound to the selected source bytes."""
    sources = _validate_material_record(state, record)
    root = Path(state.project_worktree).resolve()
    reads = dict(state.hook_state.get("project_material_reads") or {})
    for item in state.hook_state.get("visual_source_inspections") or []:
        if item.get("completed") and item.get("source_path") and item.get("source_sha256"):
            reads[item["source_path"]] = {"sha256": item["source_sha256"], "source_bytes": item.get("source_bytes"),
                                         "method": "visual_inspection", "inspection_id": item.get("inspection_id")}
    observations = []
    for row in sources:
        original = root / row["path"]
        extracted = original.with_name(original.name + ".extracted")
        opened = {}
        if reads.get(str(original), {}).get("sha256") == row["sha256"]:
            opened[row["path"]] = reads[str(original)]
        candidates = {p.relative_to(extracted).as_posix(): observation
                      for path, observation in reads.items() if (p := Path(path)).is_relative_to(extracted)}
        if candidates:
            opened.update(_archive_observations(original, candidates))
        observations.append({"source": row["path"], "sha256": row["sha256"],
                             "read_examples": [{"path_or_member": path, **obs} for path, obs in list(opened.items())[:12]],
                             "observed_read_path_count": len(opened)})
    return {"scope": "uploaded_originals", "sources": observations,
            "scope_note": "Examples are witnessed read windows or visual inspections of hash-matched originals/members. Other archive members and scientific claims remain unverified."}
