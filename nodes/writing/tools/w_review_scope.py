"""Review navigation and real revision deltas, never inherited scientific approval."""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .w_common import worktree_root, paper_dir


def _manifest_files(manifest: dict | None) -> dict | None:
    status = manifest.get("observation_status") if isinstance(manifest, dict) else None
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list)
            or (status is not None and not isinstance(status, str))
            or status in {"unavailable", "unknown", "not_performed", "error"}):
        return None
    rows = manifest["files"]
    if any(not isinstance(row, dict) or not isinstance(row.get("path"), str) or not row["path"] for row in rows):
        return None
    if any(row.get("sha256") is not None and (not isinstance(row["sha256"], str)
           or not re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", row["sha256"])) for row in rows):
        return None
    return {row["path"]: row.get("sha256") for row in rows}


def _file_changes(before: dict | None, after: dict | None, *, observations: bool = False) -> list[dict]:
    old, new = _manifest_files(before), _manifest_files(after)
    if old is None or new is None:
        # An absent historical observation cannot establish that today's files
        # were absent in the previous study or were newly added.
        return []
    added, removed = ("newly_observed", "not_observed_this_round") if observations else ("added", "removed")
    return [{"path": path, "before_sha256": old.get(path), "after_sha256": new.get(path),
             "change": removed if path not in new else "unavailable" if new[path] is None
                       else added if path not in old else "modified"}
            for path in sorted(old.keys() | new.keys())
            if path not in old or path not in new or old.get(path) != new.get(path) or new.get(path) is None]


def _revision_targets(by_id, previous_targets, delta):
    """Navigation only: edits inside a one-file template do not change every passage."""
    changed = {row["path"] for row in delta["compilation_inputs"]}
    old = {row["target_id"]: row["sha256"] for row in previous_targets
           if row.get("target_id") and row.get("sha256")}
    same = {key for key, row in by_id.items() if key in old and old[key] == row.get("sha256")}
    paths = {key: (row.get("location") or {}).get("path") for key, row in by_id.items()}
    # A changed file without a localizable passage (e.g. a macro edit) still
    # gets file-wide navigation. Evidence coverage is not a manuscript edit.
    localized = ({paths[key] for key in by_id if key not in same and by_id[key].get("sha256")}
                 if old else set())
    return [key for key, row in by_id.items()
            if (paths[key] in changed and (key not in same or paths[key] not in localized))
            or changed.intersection(row.get("figure_inputs") or ())]


def _changed_or_unavailable_evidence(state, observations):
    """Recheck only formerly observed files missing from this round's inventory."""
    from .w_deliver import review_evidence_manifest

    changed = [row["path"] for row in observations if row["change"] in {"modified", "unavailable"}]
    missing = [row for row in observations if row["change"] == "not_observed_this_round"]
    if missing:
        try:
            live = _manifest_files(review_evidence_manifest(state, baseline={"files": missing})) or {}
        except OSError:
            live = {}
        changed.extend(row["path"] for row in missing
                       if not row["before_sha256"] or live.get(row["path"]) != row["before_sha256"])
    return changed


def only_response_changed(before: dict, after: dict, response: dict | None) -> bool:
    """Compare full evidence manifests while attributing one byte change to the recorded reply."""
    if not response or not before.get("revision") or not after.get("revision"):
        return False
    roles_before = {k: v for k, v in before.items() if k not in {"files", "revision"}}
    roles_after = {k: v for k, v in after.items() if k not in {"files", "revision"}}
    return roles_before == roles_after and _file_changes(before, after) == [{
        "path": response["path"], "change": "modified",
        "before_sha256": response["reviewed_sha256"], "after_sha256": response["current_sha256"]}]


def build_review_request(state: Any, *, focus: str, paths: list[str] | None,
                         target_ids: list[str] | None, targets: list[dict], render: dict,
                         evidence: dict, revision_context: dict | None,
                         snapshot_dir: Path, content: str, scope: str = "auto") -> dict:
    """Keep full-project access and all unchecked targets visible in a focused review.

    Selectors only help a reviewer find the requested problem. Unmatched paths or
    IDs are observations, not a license to refuse the review or export. A byte
    delta never proves that an unchanged claim remains scientifically valid.
    """
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    selected_paths = []
    for raw in paths or []:
        path = Path(raw)
        path = path.resolve() if path.is_absolute() else (root / path).resolve()
        # A selector grants no read/write access. Preserve an outside selector
        # as unmatched instead of leaking its content into a review snapshot.
        selected_paths.append(path.relative_to(root).as_posix() if path.is_relative_to(root) else raw)
    selected_paths = list(dict.fromkeys(selected_paths))
    selected_ids = list(dict.fromkeys(target_ids or []))
    by_id = {row.get("target_id") or row.get("id"): row for row in targets}
    matched_paths = set()
    requested = []
    for identifier, row in by_id.items():
        path = (row.get("location") or {}).get("path", "")
        inputs = [path, *(row.get("figure_inputs") or [])]
        matches = [raw for raw in selected_paths if any(item == raw or item.startswith(raw.rstrip("/") + "/") for item in inputs)]
        if matches or identifier in selected_ids:
            requested.append(identifier)
            matched_paths.update(matches)
    study_targets = {}
    for target in targets:
        for topic in target.get("study_topics", []):
            study_targets.setdefault(topic, []).append(target["target_id"])
    related = {topic: members for topic, members in study_targets.items()
               if any(identifier in requested for identifier in members)}
    for members in related.values():
        requested.extend(identifier for identifier in members if identifier not in requested)
    prior = (revision_context or {}).get("prior_critique")
    # A scientific question is a priority, not an automatic reduction in scope.
    # The first auto review sees the whole argument; later auto reviews follow
    # the actual revision. A deliberately local question can still opt in to
    # focused scope. No review is required to save or export a manuscript.
    kind = scope if scope != "auto" else "focused" if prior else "full"
    request = {"kind": kind, "requested_scope": scope,
               "focus": focus, "paths": selected_paths, "target_ids": selected_ids,
               "requested_target_ids": requested, "related_study_statements": study_targets,
               "unmatched_paths": [path for path in selected_paths if path not in matched_paths],
               "unmatched_target_ids": [identifier for identifier in selected_ids if identifier not in by_id],
               "all_current_target_ids": list(by_id),
               "revision_delta": None,
               "limitations": ["Scope is a request, not a scientific verdict or an access restriction.",
                   "Unchecked claims and prior concerns remain unverified; no earlier approval is transferred.",
                   "The reviewer may inspect other project sources and expand the review when the argument requires it."]}
    if not prior:
        return request
    # prepare_revision_context authenticated this exact native critique/subject.
    # Re-read its immutable version rather than an editable report convenience file.
    from core.review_revision import _record, _write_once
    previous = _record(state, prior["review_subject"]["artifact_id"],
                       prior["review_subject"]["version"])
    metadata = previous.get("metadata") or {}
    delta = {"previous_subject": prior["review_subject"],
             "compilation_inputs": _file_changes(metadata.get("source_manifest"), render.get("source_manifest")),
             "observed_evidence": _file_changes(metadata.get("evidence_manifest"), evidence, observations=True),
             "previous_input_manifest_available": _manifest_files(metadata.get("source_manifest")) is not None,
             "previous_evidence_manifest_available": _manifest_files(metadata.get("evidence_manifest")) is not None,
             "note": "Newly observed or unobserved evidence describes coverage, not file creation or deletion. Byte and text changes locate work; they do not establish scientific equivalence."}
    patch = "".join(difflib.unified_diff((previous.get("content") or "").splitlines(keepends=True),
        content.splitlines(keepends=True), fromfile="previous-reviewed-source", tofile="current-source"))
    raw = patch.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    path = snapshot_dir / f"source-diff-{digest}.patch"
    _write_once(state, path, raw)
    delta["source_diff"] = {"path": str(path), "sha256": digest, "bytes": len(raw)}
    prior_targets = metadata.get("final_claim_targets") or []
    delta["affected_target_ids"] = _revision_targets(by_id, prior_targets, delta)
    from .w_claims import repeated_revision_wording, revision_claim_readback
    critique = _record(state, prior["artifact_id"], prior["version"])
    opinion = json.loads(critique["content"])
    if critique["content_hash"] != prior["content_hash"] or opinion.get("review_subject") != prior["review_subject"]:
        raise ValueError("Revision findings must refer to the selected prior review and manuscript")
    earlier = revision_claim_readback(targets, prior_targets,
                                     opinion.get("final_claim_checks") or [])
    delta["prior_findings"] = {key: earlier[key] for key in
                               ("unchanged_disputed", "prior_disputed_without_exact_match")}
    echoes = repeated_revision_wording(targets, metadata.get("final_claim_targets") or [])
    if echoes:
        delta["revised_wording_elsewhere"] = echoes
    if kind == "focused" and not focus and not selected_paths and not selected_ids:
        request["focus"] = "Assess the actual revision, its consequences for the argument, and previous unresolved concerns."
        selected = set(delta["affected_target_ids"])
        changed = (_changed_or_unavailable_evidence(state, delta["observed_evidence"])
                   if delta["previous_evidence_manifest_available"] and _manifest_files(evidence) is not None
                   else None)
        delta["prior_evidence_changed_or_unavailable"] = changed
        if changed:
            selected.update(by_id)  # Unchanged prose can depend on the old evidence.
        selected.update(row["target_id"] for row in earlier["unchanged_disputed"])
        selected.update(row["target_id"] for row in echoes)
        for concern in revision_context.get("prior_concerns") or []:
            original = concern.get("contradicted_claim") or {}
            target = by_id.get(original.get("target_id"))
            if target and target.get("sha256") == original.get("target_sha256"):
                selected.add(original["target_id"])
        # A disputed passage can move or be rewritten. Related current passages
        # are navigation for a reviewer, never an automatic finding or closure.
        for members in study_targets.values():
            if selected.intersection(members):
                selected.update(members)
        request["requested_target_ids"] = [identifier for identifier in by_id if identifier in selected]
    request["revision_delta"] = delta
    return request


def review_request_hint(request: dict) -> str:
    if request["kind"] == "full":
        return ("整篇审读：先用read_argument_context完整读实际冻结稿（含 Methods，按 next_offset 续读）。"
                "独立判断问题、测量、比较与结论能否连起来；用原始证据、反例或竞争解释检验关键推断。")
    return ('局部审读：先回答本次具体问题，不要求先读无关全文。用 read_artifact 的 metadata_key="review_request" '
            '查本次位置、正文变化、新证据和旧异议；需要扩读时用 read_argument_context。'
            '核实新证据是否改变其他结论，旧问题是否真的解决。注明检查范围，局部通过不等于整篇通过。')
