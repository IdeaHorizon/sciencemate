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


def _file_changes(before: dict | None, after: dict | None) -> list[dict]:
    old, new = _manifest_files(before), _manifest_files(after)
    if old is None or new is None:
        # An absent historical observation cannot establish that today's files
        # were absent in the previous study or were newly added.
        return []
    return [{"path": path, "before_sha256": old.get(path), "after_sha256": new.get(path),
             "change": "removed" if path not in new else "unavailable" if new[path] is None
                       else "added" if path not in old else "modified"}
            for path in sorted(old.keys() | new.keys())
            if path not in old or path not in new or old.get(path) != new.get(path) or new.get(path) is None]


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
             "observed_evidence": _file_changes(metadata.get("evidence_manifest"), evidence),
             "previous_input_manifest_available": _manifest_files(metadata.get("source_manifest")) is not None,
             "previous_evidence_manifest_available": _manifest_files(metadata.get("evidence_manifest")) is not None,
             "note": "File-byte changes and source text differences locate work; they do not establish semantic impact or scientific equivalence."}
    patch = "".join(difflib.unified_diff((previous.get("content") or "").splitlines(keepends=True),
        content.splitlines(keepends=True), fromfile="previous-reviewed-source", tofile="current-source"))
    raw = patch.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    path = snapshot_dir / f"source-diff-{digest}.patch"
    _write_once(state, path, raw)
    delta["source_diff"] = {"path": str(path), "sha256": digest, "bytes": len(raw)}
    changed_paths = {row["path"] for row in delta["compilation_inputs"]}
    delta["affected_target_ids"] = [identifier for identifier, row in by_id.items()
        if (row.get("location") or {}).get("path") in changed_paths or changed_paths.intersection(row.get("figure_inputs") or ())]
    from .w_claims import revision_claim_readback
    critique = _record(state, prior["artifact_id"], prior["version"])
    opinion = json.loads(critique["content"])
    if critique["content_hash"] != prior["content_hash"] or opinion.get("review_subject") != prior["review_subject"]:
        raise ValueError("Revision findings must refer to the selected prior review and manuscript")
    earlier = revision_claim_readback(targets, metadata.get("final_claim_targets") or [],
                                     opinion.get("final_claim_checks") or [])
    delta["prior_findings"] = {key: earlier[key] for key in
                               ("unchanged_disputed", "prior_disputed_without_exact_match")}
    if kind == "focused" and not focus and not selected_paths and not selected_ids:
        request["focus"] = "Assess the actual revision, its consequences for the argument, and previous unresolved concerns."
        selected = set(delta["affected_target_ids"])
        selected.update(row["target_id"] for row in earlier["unchanged_disputed"])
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
    figure_hint = "复核图中数字、符号或曲线的修订时，检查当前 PDF 中相应的图，再与图注及引用该图的段落核对。可在对应核查意见的 printed_evidence 填这次实际视觉检查的 inspection_id 与 PDF 页码，并说明图中所见。"
    if request["kind"] == "full":
        return "本轮请求整篇科学审读。" + figure_hint
    return figure_hint + ("本轮是聚焦问题的审读，范围见 metadata.review_request（focus、paths、requested_target_ids）。"
            "先处理该科学问题及它影响的论证、数据、图表和前轮异议；可按需要扩展到全文，不必为小修重新跑全部检查。"
            "revision_delta 提供真实文件变化、源码diff和前轮受质疑的论断。对照旧位置和理由，"
            "查明原问题在现稿何处，以及修改或补充证据是否回应质疑。原话消失也可能只是换了说法。"
            "明确本轮实际检查与未检查范围；approve只表达本次范围内意见，不能描述成整篇新版本已通过。"
            "所有final_claim_targets仍可读取和记录，未检查项/未复审旧重大问题继续如实保留，不要求填满表才能保存或结束。")
