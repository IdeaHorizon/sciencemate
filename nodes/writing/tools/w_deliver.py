"""Bind the sources, evidence, PDF, independent critique and delivered snapshot."""
from __future__ import annotations

import hashlib
import json
import math
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from core.artifact_delivery import delivery_metadata
from core.tool_registry import ToolDefinition, register_tool

from nodes.writing.scientific_responses import RESPONSE_SCHEMA
from .w_brief import load_brief
from .w_common import (manuscript_dir, paper_dir, render_dir, read_json, worktree_root,
                       checked_write_path, ensure_directory, write_text)

NOTES_SECTIONS = ["数据与稿件来源", "待作者补充", "缺口与未兑现", "图表事项", "未采纳的审读意见", "AI 参与说明"]
SCORE_DIMENSIONS = ("contribution_clarity", "argument_chain", "evidence_support",
                    "figures_tables", "writing_quality", "brief_compliance")
_COMPILER_SUFFIXES = {".aux", ".bbl", ".bcf", ".blg", ".log", ".out", ".pdf", ".run.xml",
                      ".synctex.gz", ".fls", ".fdb_latexmk", ".toc", ".lof", ".lot", ".xdv", ".dvi"}


def file_sha(path: str | Path | None) -> str | None:
    p = Path(path) if path else None
    if not p or not p.is_file():
        return None
    with p.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def read_report_observation(path: Path) -> dict:
    """An unavailable quality report is an observation, not an export licence."""
    try:
        value = read_json(path)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("Report must be a JSON object")
        return value
    except (OSError, ValueError, TypeError) as exc:
        return {"observation_status": "unavailable", "observation_error": f"{path.name}: {type(exc).__name__}: {exc}"}


def manuscript_revision(state: Any) -> dict:
    """Only compilation dependencies determine whether the printed PDF is stale."""
    from .w_project import compilation_manifest

    return compilation_manifest(state)


def _analysis_file_sources(state, root):
    from shared.lib.scientific_assessments import for_author_revision

    sources = {}
    for answer in for_author_revision(state):
        for item in answer["evidence_observations"]:
            if not isinstance(item, dict) or item.get("status") != "available":
                continue
            raw_path, digest = item.get("path"), item.get("sha256")
            if not isinstance(raw_path, str) or not raw_path or not isinstance(digest, str) or not digest:
                continue
            path = (root / raw_path).resolve()
            name = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
            sources.setdefault(name, []).append({
                "assessment_id": answer["artifact_id"], "version": answer["version"],
                "analysis_run_id": answer["analysis_run_id"], "declared_basis": answer["declared_basis"],
                "sha256_at_analysis": "sha256:" + digest.removeprefix("sha256:")})
    return sources


def _printed_figure_records(root: Path, compilation: dict) -> set[str]:
    """Locate figure notes for the bytes TeX used; a match is not scientific approval."""
    if compilation.get("dependency_mode") != "tex_recorder":
        return set()
    used = {row["sha256"] for row in compilation["files"] if row.get("sha256") and
            Path(row["path"]).suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg"}}
    if not used:
        return set()
    from core.ledger import iter_heads

    return {head.path for head in iter_heads(root, artifact_type="figure")
            if head.metadata.get("record") == "rendered_figure" and head.path
            and (root / head.path).resolve().is_relative_to(root)
            and any(isinstance(f, dict) and isinstance(h := f.get("content_hash"), str) and h in used
                    for f in head.metadata.get("files") or [])}


def review_evidence_manifest(state: Any, baseline: dict | None = None) -> dict:
    """Bind observed scientific inputs separately from compilation dependencies.

    Rechecking a snapshot uses exactly its recorded paths. Merely opening a new,
    unrelated file does not invalidate a PDF or retrospectively change a review.
    This does not claim to capture every Python I/O or certify a source's claims.
    """
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    from core.paths import literature_papers_dir
    from core.secrets import is_sensitive_path
    papers = literature_papers_dir().resolve()
    paper = paper_dir(state).resolve()
    compilation = manuscript_revision(state) if baseline is None else {}
    compile_paths = {entry["path"] for entry in compilation.get("files", [])}
    figure_records = _printed_figure_records(root, compilation)
    generated = {"render_report.json", "referee_report.json", "delivery_report.json", "figure_staging.json",
                 "pages.txt", "manuscript.pdf", "manuscript-source.zip", "author_notes.md", "brief.yaml",
                 "outline.yaml", "argument_map.json", "argument.yaml", "argument.md",
                 "manuscript_project.json", "manuscript_format.json", "compilation_inputs.json"}
    from .w_study_claims import protocol_source_candidates
    protocol_sources = (protocol_source_candidates(root) if baseline is None else
                        baseline.get("protocol_source_candidates", []))
    saved_outputs = set()
    consultation_files = {}
    if baseline is not None:
        consultation_files = baseline.get("analysis_file_sources") or {}
        navigation_paths = set(baseline.get("analysis_navigation_paths", []))
        saved_outputs.update(baseline.get("saved_calculation_outputs") or [])
        candidates = [entry.get("path") for entry in baseline.get("files", [])]
    else:
        consultation_files = _analysis_file_sources(state, root)
        candidates = [*protocol_sources, *figure_records, *(getattr(state, "files_read", set()) or [])]
        for name in ("writing_evidence_paths", "writing_calculation_paths", "writing_figure_source_paths"):
            candidates += list(state.hook_state.get(name) or [])
        # execute_python may write a real result without invoking read_file.
        # Make the author's result tables addressable alongside their scripts.
        # Discovering their bytes does not claim that either author read them.
        analysis = paper / "analysis"
        if analysis.is_dir() and not analysis.is_symlink() and analysis.is_relative_to(root):
            for result_file in analysis.rglob("*"):
                if (result_file.suffix.lower() in {".csv", ".tsv", ".json", ".jsonl"}
                        and result_file.is_file() and result_file.resolve().is_relative_to(analysis)):
                    saved_outputs.add(result_file.resolve().relative_to(root).as_posix())
            candidates.extend(saved_outputs)
        direct_paths = {(root / raw).resolve() for raw in candidates if isinstance(raw, (str, Path))}
        navigation_paths = {name for name, refs in consultation_files.items()
                            if (root / name).resolve() not in direct_paths
                            and all(ref["declared_basis"] != "supplemented_evidence" for ref in refs)}
        candidates.extend(consultation_files)
    paths = set()
    for raw in candidates:
        if not isinstance(raw, (str, Path)):
            continue
        path = Path(raw).expanduser()
        path = (root / path).resolve() if not path.is_absolute() else path.resolve()
        if not (path.is_relative_to(root) or path.is_relative_to(papers)) or is_sensitive_path(path):
            continue
        relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        if baseline is None:
            if relative in compile_paths or path.is_dir():
                continue
            if any(part in {".git", ".state", "node_modules", "__pycache__", ".research"}
                   for part in (path.relative_to(root).parts if path.is_relative_to(root) else path.relative_to(papers).parts)):
                continue
            if path.is_relative_to(paper):
                local = path.relative_to(paper)
                if (local.parts[0] in {"review_snapshots", "rendered", "deliveries"} or local.as_posix() in generated
                        or (path.parent == paper and path.name.startswith(("manuscript__", "writing_asset_receipt__")))):
                    continue
            consulted = state.hook_state.setdefault("writing_evidence_paths", [])
            if (relative not in figure_records and relative not in protocol_sources
                    and relative not in saved_outputs and relative not in consultation_files
                    and relative not in consulted):
                consulted.append(relative)
        paths.add(relative)
    files = [{"path": relative, "sha256": file_sha(root / relative)} for relative in sorted(paths)]
    from core.study_history import history_index
    # Existing review receipts continue to verify against their original inputs.
    study_history = history_index(state) if baseline is None or "study_history" in baseline else []
    if baseline is not None:
        observed_ids = {row["artifact_id"] for row in baseline.get("study_history", [])}
        study_history = [row for row in study_history if row["artifact_id"] in observed_ids]
    # An expert pointing to existing, unchanged records is navigation. New
    # reported supplemental evidence or changed bytes can warrant a fresh read.
    bound_files = [f for f in files if f["path"] not in navigation_paths or
                   any(f["sha256"] != ref["sha256_at_analysis"] for ref in consultation_files[f["path"]])]
    binding = ({"files": bound_files, "study_history": study_history}
               if study_history or (baseline or {}).get("study_history") else bound_files)
    # Links attribute existing evidence. Only the evidence bytes/paths or study
    # history change its scientific revision; rediscovering a source does not.
    consultation_files = {p: consultation_files[p] for p in sorted(paths.intersection(consultation_files))}
    from core.study_feedback import review_bindings
    comparisons = review_bindings(state)
    if comparisons or (baseline or {}).get("study_comparisons"):
        binding = {"materials": binding, "study_comparisons": comparisons}
    payload = json.dumps(binding, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {"schema_version": 2, "purpose": "observed_review_evidence", "study_history": study_history,
            **({"study_comparisons": comparisons} if comparisons else {}),
            "revision": "sha256:" + hashlib.sha256(payload.encode()).hexdigest(), "files": files,
            "protocol_source_candidates": sorted(set(protocol_sources) & paths),
            "saved_calculation_outputs": sorted(paths & saved_outputs),
            **({"analysis_file_sources": consultation_files,
                "analysis_navigation_paths": sorted(navigation_paths & paths)} if consultation_files else {}),
            "limitation": "File-byte binding includes saved result tables. Discovery does not establish use, scientific correctness or complete Python I/O."}


def capture_render_binding(state: Any, pdf_path: str | Path) -> dict:
    from .w_format import format_context
    manifest = manuscript_revision(state)
    format_observation = format_context(state, manifest).get("resource_comparison")
    return {"source_revision": manifest["revision"], "source_manifest": manifest,
            **({"format_resource_comparison": format_observation} if format_observation else {}),
            "pdf_sha256": file_sha(pdf_path), "pages_sha256": file_sha(render_dir(state) / "pages.txt")}


def render_freshness(state: Any, render: dict) -> list[str]:
    errors = []
    if render.get("status") != "success":
        errors.append("最近一次渲染没有成功")
    if not render.get("source_revision"):
        errors.append("渲染没有源码与证据版本指纹，请重新 render_manuscript")
    else:
        current = manuscript_revision(state)
        if current.get("dependency_observation_error"):
            errors.append("旧编译依赖记录不可核验；当前 PDF 身份未核验，仍可审读和导出实际源码")
        if render["source_revision"] != current["revision"]:
            errors.append("实际编译输入、图表或书目已改变，请重新 render_manuscript")
    if not render.get("pdf_sha256") or file_sha(render.get("pdf_path")) != render.get("pdf_sha256"):
        errors.append("渲染 PDF 已丢失或字节已改变，请重新 render_manuscript")
    if not render.get("pages_sha256") or file_sha(render_dir(state) / "pages.txt") != render.get("pages_sha256"):
        errors.append("逐页文字与渲染版本不匹配，请重新 render_manuscript")
    return errors


def manuscript_content(state: Any, binding: dict | None = None) -> str:
    """Actual scientific sources, not a model summary or bundled style listing.

    Byte-verified official style implementations stay in the native source
    snapshot/bundle and metadata. Custom/modified macro sources remain inline.
    """
    from .w_project import (
        MANUSCRIPT_TEXT_SUFFIXES, manuscript_main, manuscript_reading_text, project_tex_sources,
    )

    mdir = manuscript_dir(state)
    paths = set(project_tex_sources(state, render=binding))
    manifest = binding.get("source_manifest") if binding else manuscript_revision(state)
    for entry in manifest.get("files", []):
        path = Path(entry["path"])
        root = worktree_root(state) or paper_dir(state).parent
        path = (root / path).resolve() if not path.is_absolute() else path.resolve()
        if (path.is_file() and path.is_relative_to(mdir.resolve())
                and path.suffix.lower() in MANUSCRIPT_TEXT_SUFFIXES):
            paths.add(path)
    from .w_format import is_verified_format_asset
    return manuscript_reading_text(manuscript_main(state).relative_to(mdir), (
        (p.relative_to(mdir), p.read_text(encoding="utf-8"))
        for p in paths if not is_verified_format_asset(state, p)))


def review_consistency(report: dict) -> list[str]:
    """A favourable word cannot erase consequential findings or invalid scores."""
    problems = []
    verdict = report.get("native_verdict") or report.get("verdict")
    if verdict not in {"approve", "approve_with_revisions"}:
        problems.append(f"独立审读结论是 {verdict or '缺失'}")
    concerns = report.get("concerns") or report.get("comments") or []
    if any(c.get("severity") in {"critical", "major"} for c in concerns if isinstance(c, dict)):
        problems.append("审读仍有未解决的 critical/major 科学意见")
    scores = report.get("scores") or {}
    if not isinstance(scores, dict):
        scores = {}
    for dim in SCORE_DIMENSIONS:
        if dim not in scores:
            continue  # An optional opinion scale is not a research check.
        score = scores.get(dim)
        if (isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score)
                or not 1 <= score <= 5 or int(score) != score):
            problems.append(f"已提供的审读评分 {dim} 不合法")
    focused = (report.get("review_request") or {}).get("kind") == "focused"
    if report.get("review_incomplete"):
        problems.append("本次为聚焦审读，范围外未核查内容或未绑定数据保留；具体科学影响见原生意见" if focused else
                        "原生审读含未核查范围或未绑定数据；具体科学影响见原文")
    if (report.get("final_claim_coverage") or {}).get("incomplete"):
        problems.append("本轮范围外段落保留未核查；无需为结束补齐全篇记录" if focused else
                        "自动定位段落尚有未记录核查；具体科学影响须依据证据判断")
    if any(row.get("status") == "contradicted" for row in report.get("final_claim_checks") or [] if isinstance(row, dict)):
        problems.append("最终论断核查仍明确记录了未解决的矛盾")
    # Missing visual access and optional unperformed checks remain disclosed.
    # Unverified load-bearing science must be explained as a major/critical
    # concern by the native reviewer, not inferred from keywords or a low score.
    action = report.get("recommended_action") or {}
    if not isinstance(action, dict):
        action = {}
    if action.get("action") in {"redirect_upstream", "abort", "escalate_to_human"}:
        problems.append("审读明确建议进一步介入：" + str(action["action"]))
    return problems


def visual_coverage(native: dict, render: dict) -> tuple[str, list[int]]:
    """Project actual current-PDF image receipts; a string assertion is not vision."""
    if not render.get("pdf_sha256"):
        return "unverified", []
    digest = str(render.get("pdf_sha256") or "").removeprefix("sha256:")
    inspections = [row for row in native.get("visual_inspections") or []
                   if row.get("completed") and row.get("visual_status") == "observed"
                   and row.get("wire_request_sha256") and row.get("images")
                   and str(row.get("source_sha256") or "").removeprefix("sha256:") == digest]
    pages = {image.get("page") for row in inspections for image in row.get("images") or []
             if type(image.get("page")) is int and image.get("crop") in (None, [], [0, 0, 1, 1])}
    total = int(render.get("pages") or 0)
    status = ("completed" if total and pages == set(range(1, total + 1))
              else "partial" if inspections else "unverified")
    return status, sorted(pages)


def reviewer_source_audit(state: Any, run_id: str, source_manifest: dict) -> list[dict]:
    """Observe child source reads without importing them into the author's state."""
    root = worktree_root(state)
    if root is None:
        return []
    root = root.resolve()
    run = (state.root.parent / str(run_id)).resolve()
    if run.parent != state.root.parent.resolve() or not run.is_dir():
        return []
    transcript = run / "transcript.jsonl"
    if not transcript.is_file():
        return []
    known = {entry.get("path") for entry in source_manifest.get("files", [])}
    material_dirs = {"sources", "papers", "literature", "experiments", "experiment", "derivation",
                     "results", "data", "code", "simulation", "simulations", "notebooks", "figures"}
    data_code_suffixes = {".pdf", ".csv", ".tsv", ".json", ".jsonl", ".parquet", ".h5", ".hdf5",
                          ".npy", ".npz", ".xlsx", ".py", ".ipynb", ".jl", ".r", ".m", ".c", ".cpp", ".cu", ".f90"}
    newly_read = {}
    with transcript.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                event = json.loads(line)
                if event.get("event") != "tool_result" or event.get("name") not in {"read_file", "read_writing_source"}:
                    continue
                result = json.loads(event.get("content") or "{}")
            except (ValueError, TypeError):
                continue
            if result.get("status") != "success" or not isinstance(result.get("path"), str):
                continue
            p = Path(result["path"])
            p = (root / p).resolve() if not p.is_absolute() else p.resolve()
            if not p.is_relative_to(root) or p.is_relative_to(paper_dir(state).resolve()):
                continue
            relative = p.relative_to(root).as_posix()
            parts = p.relative_to(root).parts
            if any(part in {".git", ".state", "__pycache__"} for part in parts):
                continue
            if parts[0] not in material_dirs and p.suffix.lower() not in data_code_suffixes:
                continue
            if len(parts) == 1 and p.name in {"tasks.json", "project.json", "summary.json", "meta.json"}:
                continue
            if relative not in known:
                newly_read[relative] = {"path": relative, "sha256_at_review_end": file_sha(p),
                    "scope": "outside_author_manifest",
                    "limitation": "Hash observed after review, not proof of the exact bytes read or scientific verification"}
    return [newly_read[key] for key in sorted(newly_read)]


async def read_native_critique(state: Any, run_id: str, artifact_id: str, subject_id: str) -> dict:
    """Read the actual child's complete credential in Project or run-local storage.

    Project records already live on the shared ledger. Importing or copying them
    would mutate their identity/version; read them in place and verify producer.
    An existing mismatched record is rejected, never replaced by an older copy.
    """
    from core.artifact_provenance import true_producer
    from core.ledger import sha256_text
    from shared.tools.run_node import _read_external_artifact

    run = (state.root.parent / str(run_id)).resolve()
    if run.parent != state.root.parent.resolve() or not run.is_dir():
        return {"status": "error", "error": "审读 child run 不在本项目 runs 目录内"}
    record = state.read_artifact(artifact_id)
    if record is None:
        external = await _read_external_artifact(state, run_id, artifact_id)
        record = external.get("artifact") if external.get("status") == "success" else None
    if not isinstance(record, dict):
        return {"status": "error", "error": "读不到实际 child 产生的审读凭证"}
    if record.get("type") != "review_critique" or true_producer(record) != ("_reviewer", run_id):
        return {"status": "error", "error": "审读凭证 type/producer 与实际 reviewer child 不一致"}
    if record.get("content_hash") != sha256_text(record.get("content") or ""):
        return {"status": "error", "error": "审读凭证实际正文与账本 content_hash 不一致"}
    try:
        native = json.loads(record.get("content") or "")
    except (TypeError, ValueError):
        native = None
    if isinstance(native, dict) and native.get("_composed_by") == "reviewer_critique_lands_hook":
        # Authentic incomplete scientific work remains useful to the author.
        # Preserve it as an attributed opinion without granting a complete,
        # subject-bound review credential or inventing a verdict.
        return {"status": "error", "error": "实际 reviewer 只留下未完成意见，不能作为完整审读凭据",
                "partial_opinion": {"artifact_id": artifact_id, "reviewer_run_id": run_id,
                                    "content": native, "complete_review_credential": False,
                                    "subject_binding_verified": False}}
    if not isinstance(native, dict) or native.get("_composed_by") != "compose_review_critique":
        return {"status": "error", "error": "审读凭证未经原生 compose_review_critique 生成"}
    subject = native.get("review_subject") or {}
    metadata = record.get("metadata") or {}
    if (not subject_id or subject.get("artifact_id") != subject_id
            or metadata.get("artifact_under_review") != subject_id
            or metadata.get("source_node_type") != "writing"
            or metadata.get("review_subject") != subject):
        return {"status": "error", "error": "审读凭证没有绑定实际 Writing 审读对象"}
    return {"status": "success", "artifact": record, "native": native}


async def review_binding_errors(state: Any, report: dict, render: dict, *,
                                unreviewed_response: dict | None = None) -> list[str]:
    """Read the native credential again; editable report JSON is never approval."""
    errors = []
    source_only = report.get("review_subject_mode") == "source_only"
    if not source_only and report.get("source_revision") != render.get("source_revision"):
        errors.append("审读针对另一版源码或证据")
    if not source_only and report.get("pdf_sha256") != render.get("pdf_sha256"):
        errors.append("审读结论针对另一版 PDF；旧结论只覆盖旧稿。可聚焦核查本次改动，或保留未复审状态导出。")
    run_id, critique_id = report.get("reviewer_run_id"), report.get("critique_artifact_id")
    if not run_id or not critique_id:
        return errors + ["未记录可核对的原生审读凭据；当前审读状态未核验，已有稿件仍可导出。"]
    from core.ledger import sha256_text
    result = await read_native_critique(state, run_id, critique_id, report.get("subject_artifact_id") or "")
    record = result.get("artifact") or {}
    native = result.get("native") or {}
    if result.get("status") != "success":
        return errors + [result.get("error") or "原生审读凭证不可读"]
    subject = native.get("review_subject") or {}
    snapshot = state.read_artifact(subject.get("artifact_id") or "") or {}
    snapshot_metadata = snapshot.get("metadata") or {}
    if source_only != (snapshot_metadata.get("review_subject_mode") == "source_only"):
        errors.append("本地审读范围与实际原生快照不一致")
    expected_revision = snapshot_metadata.get("source_revision") if source_only else render.get("source_revision")
    if source_only:
        from .w_project import review_source_freshness
        if report.get("source_revision") != expected_revision:
            errors.append("源码审读报告与原生源码快照不一致")
        errors += review_source_freshness(state, snapshot_metadata.get("source_manifest") or {})
        if (subject.get("pdf_variant_sha256") or snapshot_metadata.get("pdf_path")
                or report.get("pdf_sha256") or snapshot_metadata.get("render_binding")):
            errors.append("源码审读不能带入 PDF 或页面核查身份")
    if (subject.get("artifact_id") != report.get("subject_artifact_id")
            or subject.get("content_hash") != snapshot.get("content_hash")
            or snapshot.get("content_hash") != sha256_text(snapshot.get("content") or "")
            or subject.get("version") != snapshot.get("version")
            or snapshot_metadata.get("source_revision") != expected_revision
            or (not source_only and (subject.get("pdf_variant_sha256") or {}).get("primary") != str(render.get("pdf_sha256") or "").removeprefix("sha256:"))):
        errors.append("原生审读未绑定当前稿件快照、证据与 PDF")
    evidence = snapshot_metadata.get("evidence_manifest")
    if isinstance(evidence, dict):
        if (report.get("evidence_revision") != evidence.get("revision")
                or subject.get("evidence_revision") != evidence.get("revision")
                or report.get("evidence_manifest") != evidence):
            errors.append("审读的科学来源版本与原生快照不一致")
        from .w_review_scope import only_response_changed
        current = review_evidence_manifest(state, baseline=evidence)
        if current.get("revision") != evidence.get("revision"):
            # The narrower result may cover only the manuscript. The sole excluded
            # file must be the authenticated prior subject's actual reply.
            reply = (snapshot_metadata.get("revision_context") or {}).get("author_response") or {}
            root = worktree_root(state) or paper_dir(state).parent
            if not (unreviewed_response and reply.get("original_path") and reply.get("sha256")
                    and (root / unreviewed_response["path"]).resolve() == Path(reply["original_path"])
                    and unreviewed_response["reviewed_sha256"] == "sha256:" + reply["sha256"]
                    and only_response_changed(evidence, current, unreviewed_response)):
                errors.append("审读所依据的原件或计算结果已改变；重新核查受影响论断，不必为未改的编译输入重编 PDF")
    if bool(report.get("review_incomplete")) != bool((record.get("metadata") or {}).get("review_incomplete")):
        errors.append("审读完整性与原生凭证不一致")
    # These are the native facts used below. Prevent an edited local report from
    # replacing block with approve, dropping concerns or inflating scores.
    for key, native_key in (("native_verdict", "verdict"), ("concerns", "concerns"),
                            ("scores", "per_dimension_scores"), ("recommended_action", "recommended_action"),
                            ("unverified_checks", "unverified_checks")):
        if report.get(key, {} if key in {"scores", "recommended_action"} else []) != native.get(native_key, {} if key in {"scores", "recommended_action"} else []):
            errors.append(f"本地审读报告 {key} 与原生凭证不一致")
    for key in ("revision_review", "final_claim_checks", "final_claim_coverage", "visual_inspections",
                "manuscript_scope", "review_subject", "review_request"):
        if (key in report or key in native) and report.get(key) != native.get(key):
            errors.append(f"本地审读报告 {key} 与原生凭证不一致")
    from core.review_revision import validate_review_references
    errors += validate_review_references(state, native)
    if "visual_inspections" in native:
        status, pages = visual_coverage(native, {} if source_only else render)
        if report.get("visual_review") != status or report.get("visual_pages_seen") != pages:
            errors.append("视觉状态与实际看过的当前 PDF 页图不一致")
    return errors


async def _write_author_notes(state: Any, markdown: str, **_: Any) -> dict:
    if not markdown.strip():
        return {"status": "error", "error": "作者备注需有实际内容；如有待核事项请如实说明。"}
    text = markdown.strip() + "\n"
    missing = [s for s in NOTES_SECTIONS if s not in text]
    path = paper_dir(state) / "author_notes.md"
    path = write_text(state, path, text)
    state.append_transcript("writing_author_notes", chars=len(text), missing_sections=missing)
    return {"status": "success", "path": str(path), "missing_sections": missing,
            "suggested_sections": NOTES_SECTIONS,
            "note": "备注随包交付、不进 PDF；按实际需要组织，可用任意语言。小节名是组织建议，不是科学通过条件。"}


def _reading_copy_check(state, title, content=None):
    """Compare to the ledger digest, never to read_artifact's mutable body."""
    from .w_project import project_spec, project_tex_sources

    name = title or "manuscript"
    # The manuscript extension is fixed even before a first save.
    aid, target = state.artifact_write_target("manuscript", name, "")
    head = state.artifact_head(aid)
    previous = head.sha256 if head else None
    try:
        current = target.read_bytes()
    except FileNotFoundError:
        return previous, None
    except OSError as exc:
        return previous, {"status": "error", "registration_status": "not_registered",
                          "error": f"无法核对阅读副本 {target}，保留现状。{exc}"}
    if hashlib.sha256(current).hexdigest() == previous:
        return previous, None
    # Compare an already reconciled edit to the new preview, allowing Windows
    # text-mode line endings. Ledger and archive identities remain byte-exact.
    preview = content if content is not None else manuscript_content(state)
    if current.replace(b"\r\n", b"\n") == preview.encode().replace(b"\r\n", b"\n"):
        return previous, None
    spec = project_spec(state)
    root = Path(spec["root"])
    paths = [p.relative_to(root).as_posix() for p in project_tex_sources(state)]
    return previous, {
        "status": "error", "registration_status": "not_registered",
        "conflict": "reading_copy_modified",
        "reading_copy": str(target), "working_root": str(root), "main_tex": spec["main_tex"],
        "source_files": paths[:24], "artifact_id": aid, "version": head.version if head else None,
        "error": f"阅读副本 {target} 有未同步修改，已保留，未登记新版本。"
                 f"请按副本中的 % === source: 标记核对 {root} 下的源文件"
                 f"（入口 {spec['main_tex']}）。"
                 "将需要的修改合入对应章节，确认副本与源稿一致，或先另存副本并移出交付路径，再提交。",
    }


def _brief_metadata(brief: dict) -> dict:
    """Record the original questions for the reader of the delivery receipt.
    Their presence is not a claim that the manuscript answered them.
    """
    fields = {"genre": brief.get("genre"), "title": brief.get("title"),
              "brief_provided": bool(brief) and not brief.get("observation_error")}
    if brief.get("required_questions"):
        fields["required_questions"] = brief["required_questions"]
    return fields


async def _submit_manuscript_files(state: Any, quality_status: str | None = None, reason: str = "",
                             force: bool = False, source_only: bool = False, verified_pdf: bool = False,
                             *, compiled_report: dict | None = None, scientific_responses=None) -> dict:
    """Export real files; author stage and observed quality never grant completion."""
    if force:
        quality_status = "draft"
    try:
        brief = load_brief(state) or {}
        if not isinstance(brief, dict):
            raise ValueError("Brief metadata is not a mapping")
    except Exception as exc:
        brief = {"observation_error": f"Brief metadata unavailable: {type(exc).__name__}: {exc}"}
    _, conflict = _reading_copy_check(state, brief.get("title"))
    if conflict:
        return conflict
    render = compiled_report if compiled_report is not None else read_report_observation(render_dir(state) / "render_report.json")
    if verified_pdf:
        if source_only:
            return {"status": "error", "error": "verified_pdf 与 source_only 不能同时指定。"}
        if render.get("status") != "success" or render_freshness(state, render):
            from .w_render import render_current
            render = await render_current(state, checkpoint=False)
            if render.get("status") != "success":
                return render
    referee = read_report_observation(paper_dir(state) / "referee_report.json")
    notes = paper_dir(state) / "author_notes.md"
    # A missing compiler/review/brief does not make an existing source disappear.
    # A previously bound PDF that changed is not silently relabelled current.
    if source_only or not render.get("pdf_path") or render.get("status") != "success":
        return await _submit_source_only(state, brief, render, notes, quality_status, reason, force, scientific_responses=scientific_responses)
    structural = render_freshness(state, render)
    if structural:
        return {"status": "error", "error": "PDF/source identity mismatch: " + "; ".join(structural),
                "source_path": str(manuscript_dir(state)),
                "hint": "Existing source remains readable/exportable with source_only=true; rerender only to claim a current PDF."}
    hl = render.get("hard_lines") or {}
    structural_checks = render.get("structural_checks")
    try:
        gaps = review_consistency(referee)
    except Exception as exc:
        gaps = [f"Review observations unavailable: {type(exc).__name__}: {exc}"]
    gaps += [item["observation_error"] for item in (brief, render, referee) if item.get("observation_error")]
    if isinstance(structural_checks, dict) and not structural_checks.get("passed"):
        gaps.append("Recorded structure findings: " + ", ".join(
            structural_checks.get("blocking_failures") or structural_checks.get("blocking") or []))
    layout = render.get("layout_audit") or {}
    editorial = render.get("printed_editorial_placeholders") or []
    if editorial:
        gaps.append("Printed editorial placeholders remain on pages " + ", ".join(str(n) for n in sorted({row["page"] for row in editorial})))
    # A parent may receive the export directly, without a Writing loop turn.
    # Carry the current PDF observations with it, including at draft stage.
    arithmetic = (render.get("printed_arithmetic") or {}).get("findings") or []
    if arithmetic:
        examples = [f"page {row['page']}: {row['expression']}" for row in arithmetic[:3]]
        gaps.append(f"Check {len(arithmetic)} printed numerical equalities. " + " / ".join(examples))
    for row in (render.get("printed_arithmetic") or {}).get("order_findings", [])[:4]:
        gaps.append(f"Check the printed order on page {row['page']}: {row['expression']}. Verify the common scale.")
    from .w_result_tables import threshold_question_text
    gaps.extend(threshold_question_text(row) for row in (render.get("table_threshold_questions") or [])[:4])
    for question in (render.get("printed_outcome_count_questions") or [])[:4]:
        counts = ", ".join(f"page {row['page']} reports {row['count']}" for row in question["passages"][:8])
        gaps.append(f"Check whether these {question['outcome']} counts refer to the same {question['total']} "
                    f"{question['unit']}: {counts}.")
    workflow = render.get("printed_workflow_passages") or []
    if workflow:
        examples = [f"page {row['page']}: {row['passage']}" for row in workflow[:3]]
        gaps.append("Review possible internal workflow passages for reader relevance. " + " / ".join(examples))
    layout_findings = layout.get("hard_failures") or []
    if layout_findings:
        categories = sorted({str(row.get("category") or "unspecified") for row in layout_findings if isinstance(row, dict)})
        gaps.append(f"Final-pass LaTeX reported {len(layout_findings)} layout/reference finding(s): "
                    + ", ".join(categories))
    try:
        binding_errors = await review_binding_errors(state, referee, render)
    except Exception as exc:
        binding_errors = [f"Review identity is unverified: {type(exc).__name__}: {exc}"]
    gaps += binding_errors
    review_bound = not binding_errors
    native_proof = None
    native = {}
    if review_bound:
        # The native review may live in its actual child's private store. A
        # parent lookup returning None must never manufacture an empty, complete
        # review. Reuse the real producer/subject reader used for authentication.
        checked = await read_native_critique(state, referee.get("reviewer_run_id"),
                                            referee.get("critique_artifact_id"),
                                            referee.get("subject_artifact_id"))
        if checked.get("status") == "success":
            record, native = checked["artifact"], checked["native"]
            native_proof = {"artifact_id": referee["critique_artifact_id"],
                "version": record.get("version"), "content_hash": record.get("content_hash"),
                "reviewer_run_id": referee["reviewer_run_id"],
                "review_subject": native.get("review_subject"), "verdict": native.get("verdict"),
                "review_request": native.get("review_request"), "reported_scope": native.get("review_scope"),
                "review_incomplete": bool((record.get("metadata") or {}).get("review_incomplete"))}
        else:
            review_bound = False
            binding_errors.append(checked.get("error") or "Native review unavailable at export")
            gaps.append(binding_errors[-1])
    # A final author inspection is a real observation even when a prior peer
    # review covers an older revision. Do not require another reviewer merely
    # to attach actual final-page pixels, or let a stale cache certify them.
    from .w_visual import verified_author_visuals
    author_visuals, visual_errors = verified_author_visuals(state, render)
    current_visuals = author_visuals + (native.get("visual_inspections") or [] if review_bound else [])
    visual_status, visual_pages = visual_coverage({"visual_inspections": current_visuals}, render)
    direct_reads = [row for row in author_visuals
                    if (row.get("invocation_identity") or {}).get("tool") == "inspect_visual_source"]
    _, direct_pages = visual_coverage({"visual_inspections": direct_reads}, render)
    gaps += ["Author visual receipt unavailable: " + message for message in visual_errors]
    if visual_status != "completed":
        gaps.append("Current PDF visual inspection is " + visual_status)
    for table in render.get("result_table_observations") or []:
        gaps.append(f"Check {table['label'] or table['tex']}: {table['rows_with_differences']} table rows "
                    f"differ from candidate results in {table['result_file']}. Check study conditions and source.")
    from .w_bib import _read_bibliography, review_cited_bibliography
    if quality_status == "ready":
        bibliography = await review_cited_bibliography(state, render)
        cited = set(bibliography.get("cited_keys") or [])
        for field, message in (("bad", "Public bibliographic identity discrepancies"),
                               ("unchecked", "Unverified bibliographic identities")):
            keys = sorted(cited.intersection(bibliography.get(field) or []))
            if keys:
                gaps.append(message + ": " + ", ".join(keys))
    else:
        bibliography = await _read_bibliography(state)
    # Recheck the actual input/PDF bytes after awaited observations. Neither a
    # favourable author label nor an incomplete review can replace these facts.
    if render_freshness(state, render):
        return {"status": "error", "error": "Actual PDF/source inputs changed during export; existing source remains available.",
                "source_path": str(manuscript_dir(state))}
    notes_text = notes.read_text(encoding="utf-8") if notes.is_file() else ""
    metadata = {
        "format": "latex", "delivery_format": "pdf", **_brief_metadata(brief),
        "pdf_path": render.get("pdf_path"), "pdf_sha256": render.get("pdf_sha256"), "pages": render.get("pages"),
        "source_revision": render.get("source_revision"), "source_manifest": render.get("source_manifest"),
        "evidence_revision": referee.get("evidence_revision") if review_bound else None,
        "evidence_manifest": referee.get("evidence_manifest") if review_bound else None,
        "structural_checks": structural_checks, "layout_audit": layout, "diagnostics": render.get("diagnostics"),
        "hard_lines_passed": hl.get("passed"), "quality_status": quality_status,
        "review_status": "bound" if review_bound else "unverified",
        "review_concerns": native.get("concerns") if review_bound else None,
        "review_binding_errors": binding_errors,
        "referee_verdict": referee.get("native_verdict") if review_bound else None,
        "claimed_referee_verdict": referee.get("native_verdict"), "referee_round": referee.get("round"),
        "referee_pdf_matches": review_bound and referee.get("review_subject_mode") != "source_only",
        "review_subject_mode": referee.get("review_subject_mode", "pdf") if review_bound else None,
        "referee_scores": referee.get("scores") if review_bound else None,
        "reviewer_run_id": referee.get("reviewer_run_id"), "critique_artifact_id": referee.get("critique_artifact_id"),
        "reviewed_subject_artifact_id": referee.get("subject_artifact_id"),
        "visual_review": visual_status, "visual_pages_seen": visual_pages, "author_inspect_visual_source_pages": direct_pages,
        "visual_inspections": current_visuals,
        "author_visual_receipt_errors": visual_errors,
        "final_claim_coverage": referee.get("final_claim_coverage") if review_bound else None,
        "final_claim_checks": referee.get("final_claim_checks") if review_bound else None,
        "revision_review": referee.get("revision_review") if review_bound else None,
        "review_request": referee.get("review_request") if review_bound else None,
        "author_notes_path": str(notes) if notes.is_file() else None, "author_notes_sha256": file_sha(notes),
        "author_notes_format_suggestions": [s for s in NOTES_SECTIONS if s not in notes_text],
        "bibliography_entries": (hl.get("H5_bibliography") or {}).get("n_entries"),
        "bibliography_verification": bibliography.get("entries", []),
        "cited_duplicate_works": bibliography.get("cited_duplicate_works", []),
        "cited_identity_discrepancies": bibliography.get("discrepancies", []),
        "known_gaps": gaps, "delivery_reason": reason or None, "forced": bool(force), "deliverable": True,
    }
    if native_proof is not None:
        metadata["native_review"] = native_proof
    if verified_pdf:
        from .w_reading_copy import verify_source_bundle
        try:
            bundle = _source_bundle(state, metadata["source_manifest"])
            proof = await verify_source_bundle(state, bundle, render)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            return {"status": "error", "stage": "source_rebuild", "error": str(exc)}
        if proof.get("status") != "success":
            return {**proof, "stage": "source_rebuild"}
        if render_freshness(state, render):
            return {"status": "error", "error": "重编期间原稿或交付 PDF 已改变。"}
        metadata["rebuild_verified"] = True
        metadata["verified_bundle_sha256"] = proof["inputs"][0]
        return _register_delivery(state, metadata, reason=reason, verified_bundle=bundle,
                                  scientific_responses=scientific_responses)
    return _register_delivery(state, metadata, reason=reason, scientific_responses=scientific_responses)


async def _submit_manuscript(state: Any, finish_author_segment: bool = False, quality_status: str | None = None,
                             reason: str = "", force: bool = False, source_only: bool = False,
                             scientific_responses=None, *, verified_pdf=False, _author_checkpoint=False, **_: Any) -> dict:
    result = await _submit_manuscript_files(state, quality_status, reason, force, source_only,
                                            verified_pdf=verified_pdf, scientific_responses=scientific_responses)
    if result.get("status") == "success":
        result["writing_segment_complete"] = finish_author_segment is True
        if finish_author_segment is True or _author_checkpoint:
            from nodes.writing.scientific_responses import closing_opportunity
            try:
                pending = closing_opportunity(state, result.get("scientific_assignment_responses") or [],
                                              finishing=finish_author_segment is True)
            except (OSError, TypeError, ValueError) as exc:
                pending = []
                result["author_handoff_note"] = f"The scientific response reminder could not be recovered: {exc}"
            if pending:
                result.update(writing_segment_complete=False, open_scientific_assignments=pending,
                    author_handoff_note="Files are saved. Compare the actual wording of each affected reader-facing section "
                    "with the evidence for these open scientific questions. A correct author note alone does not change "
                    "the manuscript. Edit the affected passages, retain them with evidence, or state what remains unresolved. "
                    "You can cite the actual passages and evidence in scientific_responses. The choice remains with the author.")
    return result


async def _author_submit_manuscript(state: Any, **arguments) -> dict:
    # Automatic exports also call the private saver. Only offer the one-time
    # response when a model will actually receive this tool result.
    stage = (state.hook_state.get("_node_work_segment") or {}).get("stage", "").split(":")[0]
    return await _submit_manuscript(state, **arguments,
                                    _author_checkpoint=stage in {"author_revision", "author_followup", "final_repair"})


async def _submit_source_only(state: Any, brief: dict, render: dict, notes: Path,
                        quality_status: str | None, reason: str, force: bool, *, scientific_responses=None) -> dict:
    tex_files = list(manuscript_dir(state).rglob("*.tex"))
    if not any(p.read_text(encoding="utf-8").strip() for p in tex_files):
        return {"status": "error", "error": "No actual nonempty LaTeX source to export. "
                "Select the existing project or standalone .tex via configure_manuscript_project. "
                "For a new manuscript, write to prepare_manuscript_format's section_paths."}
    from .w_project import project_spec, review_source_manifest
    manifest = review_source_manifest(state)
    notes_text = notes.read_text(encoding="utf-8") if notes.is_file() else ""
    gaps = ["Source-only delivery; no current PDF, render certification or final page pixels are claimed."]
    if render.get("status") != "success":
        gaps.append("Render observation: " + str(render.get("status") or "not_attempted") + "; " + str(render.get("error") or ""))
    metadata = {"format": "latex", "delivery_format": "source_only", **_brief_metadata(brief),
        "quality_status": quality_status, "review_status": "unverified",
        "source_revision": manifest["revision"], "source_manifest": manifest,
        "pdf_path": None, "pdf_sha256": None, "pages": None, "hard_lines_passed": None,
        "referee_verdict": None, "referee_pdf_matches": False, "reviewed_subject_artifact_id": None,
        "reviewer_run_id": None, "critique_artifact_id": None, "visual_review": "unverified",
        "render_status": render.get("status") or "not_attempted", "render_error": render.get("error"),
        "author_notes_path": str(notes) if notes.is_file() else None, "author_notes_sha256": file_sha(notes),
        "author_notes_format_suggestions": [s for s in NOTES_SECTIONS if s not in notes_text],
        "metadata_observations": [item["observation_error"] for item in (brief, render) if item.get("observation_error")],
        "known_gaps": gaps, "delivery_reason": reason or None,
        "forced": bool(force), "deliverable": True}
    if (render.get("status") == "error" and render.get("render_run_id") == state.run_id
            and render.get("manuscript_project") == project_spec(state)
            and isinstance(render.get("render_failure"), dict)):
        metadata["render_failure"] = render["render_failure"]
    referee = read_report_observation(paper_dir(state) / "referee_report.json")
    if referee.get("critique_artifact_id"):
        try:
            errors = await review_binding_errors(state, referee, render)
            checked = await read_native_critique(state, referee.get("reviewer_run_id"),
                referee.get("critique_artifact_id"), referee.get("subject_artifact_id"))
            if checked.get("status") != "success":
                errors.append(checked.get("error") or "Native opinion unavailable")
            native, record = checked.get("native") or {}, checked.get("artifact") or {}
            gaps += review_consistency(referee) + errors
            metadata.update(review_status="bound" if not errors else "unverified",
                review_binding_errors=errors, reviewer_run_id=referee.get("reviewer_run_id"),
                critique_artifact_id=referee.get("critique_artifact_id"),
                reviewed_subject_artifact_id=referee.get("subject_artifact_id"),
                review_subject_mode=referee.get("review_subject_mode", "pdf"),
                claimed_referee_verdict=referee.get("native_verdict"))
            if not errors:
                metadata.update(referee_verdict=native.get("verdict"),
                    review_concerns=native.get("concerns"),
                    evidence_revision=referee.get("evidence_revision"), evidence_manifest=referee.get("evidence_manifest"),
                    review_request=native.get("review_request"),
                    final_claim_checks=native.get("final_claim_checks"),
                    final_claim_coverage=native.get("final_claim_coverage"),
                    revision_review=native.get("revision_review"),
                    native_review={"artifact_id": referee["critique_artifact_id"],
                        "version": record.get("version"), "content_hash": record.get("content_hash"),
                        "reviewer_run_id": referee["reviewer_run_id"], "review_subject": native.get("review_subject"),
                        "review_request": native.get("review_request"), "reported_scope": native.get("review_scope"),
                        "verdict": native.get("verdict"),
                        "review_incomplete": bool((record.get("metadata") or {}).get("review_incomplete"))})
        except (OSError, ValueError, TypeError, KeyError) as exc:
            gaps.append(f"Native scientific opinion is unverified: {type(exc).__name__}: {exc}")
    else:
        gaps.append("No native scientific opinion is recorded for this delivery.")
    return _register_delivery(state, metadata, reason=reason, scientific_responses=scientific_responses)


def _source_bundle(state: Any, manifest: dict) -> Path:
    """Preserve the editable project; compilation inputs are checked separately."""
    from .w_project import project_source_paths

    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    source = manuscript_dir(state).resolve()
    entries = {}
    for item in manifest.get("files") or []:
        path = Path(item["path"])
        path = (root / path).resolve() if not path.is_absolute() else path.resolve()
        if not path.is_relative_to(source):
            continue
        if item.get("sha256") is None and not path.exists():
            # A source-only draft can legitimately contain unfinished fragments
            # without an entrypoint. Never skip a formerly present bound input.
            continue
        raw = path.read_bytes()
        if "sha256:" + hashlib.sha256(raw).hexdigest() != item.get("sha256"):
            raise ValueError(f"Source changed while preparing its bundle: {path.name}")
        entries[path.relative_to(source).as_posix()] = raw
    # Keep editable source assets/scripts that the compiler did not consume.
    # Their byte manifest describes the ZIP, not PDF freshness or scientific truth.
    for path in project_source_paths(state, include_unused=True):
        path = Path(path).resolve()
        if path.is_file() and path.is_relative_to(source):
            entries.setdefault(path.relative_to(source).as_posix(), path.read_bytes())
    if not entries or not any(name.endswith(".tex") for name in entries):
        raise ValueError("No actual editable manuscript sources to package")
    output = ensure_directory(state, paper_dir(state))
    if render_dir(state) != paper_dir(state):
        from uuid import uuid4
        output = ensure_directory(state, output / "latex_build" / f"source-{uuid4().hex}")
    target = checked_write_path(state, output / "manuscript-source.zip")
    with tempfile.NamedTemporaryFile(dir=output, prefix=".manuscript-source-", suffix=".zip", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, raw in sorted(entries.items()):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, raw)
        with zipfile.ZipFile(temporary) as archive:
            if set(archive.namelist()) != set(entries) or any(archive.read(name) != raw for name, raw in entries.items()):
                raise ValueError("Editable source bundle does not match the submitted files")
        target = checked_write_path(state, target)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    state.hook_state["writing_last_source_bundle_manifest"] = {
        "purpose": "editable_project_package", "compilation_revision": manifest.get("revision"),
        "files": [{"path": name, "sha256": "sha256:" + hashlib.sha256(raw).hexdigest()}
                  for name, raw in sorted(entries.items())]}
    return target


def reader_package(metadata):
    """Small view of the verified ZIP directory, not the upstream evidence inventory."""
    manifest = metadata.get("source_bundle_manifest")
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, list) or not metadata.get("source_bundle_sha256"):
        return None
    return {"sha256": metadata["source_bundle_sha256"], "member_count": len(files),
            "members": [p for entry in files[:24] if isinstance(entry, dict)
                        and isinstance(p := entry.get("path"), str) and len(p) <= 240],
            "full_list": "manuscript artifact metadata.source_bundle_manifest.files"}


def _previous_author_stage(state, title):
    """Read the last declaration from this manuscript's registered history, including resumed runs."""
    for row in reversed(state.list_artifacts("manuscript")):
        if row.get("name") != title:
            continue
        previous = state.read_artifact(row["id"]) or {}
        meta = delivery_metadata(previous)
        if not meta.get("deliverable"):
            continue
        if meta.get("quality_status_basis") == "author_declared" and (
                meta.get("author_explicit_stage") or meta.get("quality_status") not in {None, "draft"}):
            return {"artifact_id": row["id"], "version": previous["version"],
                    **{key: meta.get(key) for key in ("quality_status", "source_revision", "pdf_sha256",
                                                     "source_bundle_path", "pdf_path")}}
        return meta.get("previous_author_stage")
    return None


def _publish_delivery_receipt(state, artifact_id, saved):
    """Rebuild the reader-facing pointer from the committed producer record."""
    from core.project_workspace import manuscript_publication_paths

    meta = delivery_metadata(saved)
    receipt = {key: meta.get(key) for key in ("quality_status", "delivery_format", "source_revision",
        "pdf_sha256", "author_notes_sha256", "known_gaps", "quality_status_basis", "content_revision",
        "build_id", "revision_observation", "review_status", "review_summary", "pdf_path", "source_bundle_path")}
    declaration = meta.get("previous_author_stage")
    if meta.get("author_explicit_stage"):
        declaration = {"artifact_id": artifact_id, "version": saved["version"], **{k: meta.get(k) for k in
            ("quality_status", "source_revision", "pdf_sha256", "pdf_path", "source_bundle_path")}}
    receipt.update(artifact_id=artifact_id, artifact_version=saved["version"],
        artifact_content_hash=saved["content_hash"], reason=meta.get("delivery_reason") or "",
        author_stage_reference=declaration, snapshot_root=meta["delivery_snapshot"]["root"],
        reader_package=reader_package(meta), rebuild_verified=bool(meta.get("rebuild_verified")),
        author_stage_applies_to_export=meta.get("quality_status_basis") in {"author_declared", "prior_author_declaration"},
        analysis_answers=[{key: answer.get(key) for key in ("artifact_id", "version", "content_hash")}
                          for answer in meta.get("scientific_assessments") or []])
    _, report_path = manuscript_publication_paths(state)
    target = checked_write_path(state, report_path, publish_manuscript=True)
    if read_report_observation(target) != receipt:
        stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                json.dump(receipt, stream, ensure_ascii=False, indent=2)
            temporary.replace(checked_write_path(state, target, publish_manuscript=True))
        finally:
            temporary.unlink(missing_ok=True)
    state.hook_state["writing_delivery_receipt"] = receipt
    return receipt


def registered_render(state, render):
    """Find this author's live ledger record and authenticate the archived and working pair."""
    from core.artifact_delivery import submission_status
    from .w_project import project_source_paths

    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    source = manuscript_dir(state).resolve()
    for row in reversed(state.list_artifacts("manuscript", own_only=True)):
        record = state.read_artifact(row["id"])
        meta = delivery_metadata(record)
        if (not meta.get("delivery_snapshot") or meta.get("source_revision") != render["source_revision"]
                or meta.get("pdf_sha256") != render["pdf_sha256"]):
            continue
        status = submission_status(record, root)
        if not (status["registered"] and status["working_copy_matches"]
                and status["submitted_by_run_id"] == state.run_id):
            continue
        # Editable assets unused by TeX also belong to the source ZIP.
        paths = set(project_source_paths(state, render)) | set(project_source_paths(state, include_unused=True))
        files = [{"path": p.relative_to(source).as_posix(), "sha256": file_sha(p)} for p in sorted(paths, key=lambda p: p.as_posix())]
        if files != (meta.get("source_bundle_manifest") or {}).get("files"):
            continue
        from nodes.writing.scientific_responses import current_observations
        if current_observations(state, render.get("source_manifest") or {}) != meta.get("scientific_assignment_responses", []):
            continue
        receipt = _publish_delivery_receipt(state, row["id"], record)
        return {"status": "success", "artifact": {"id": row["id"], "version": record["version"]},
                "source_bundle_path": str(root / receipt["source_bundle_path"]), "pdf_path": str(root / receipt["pdf_path"]),
                **{key: meta.get(key) for key in ("delivery_format", "quality_status", "review_status", "content_revision", "build_id")}}
    return None


def _register_delivery(state: Any, metadata: dict, *, reason: str, verified_bundle=None, scientific_responses=None) -> dict:
    from .w_project import manuscript_main, project_spec
    from shared.lib.scientific_assessments import for_author_revision
    from .w_format import format_context
    metadata["manuscript_format"] = format_context(state, metadata.get("source_manifest"))

    from core.project_workspace import manuscript_publication_paths
    _, report_path = manuscript_publication_paths(state)
    checked_write_path(state, report_path, publish_manuscript=True)
    assessments = for_author_revision(state)
    from nodes.writing.scientific_responses import observations
    responses, unmatched = observations(state, assessments, metadata["source_manifest"], scientific_responses)
    if responses:
        metadata["scientific_assignment_responses"] = responses
    if assessments:
        from .w_comparison_evidence import author_comparisons
        comparisons = author_comparisons(state, assessments, manifest=metadata.get("source_manifest"))
        if comparisons:
            metadata["numerical_comparisons"] = comparisons
        metadata["scientific_assessments"] = assessments
        metadata["scientific_assessment_approval_implied"] = False
        # Historical consultations stay visible. Their old labels must not
        # become permanent current-gap verdicts after an evidence-backed repair.
    previous = _previous_author_stage(state, metadata.get("title") or "manuscript")
    explicit = bool(metadata.get("quality_status"))
    same = bool(previous and previous["source_revision"] == metadata["source_revision"]
                and previous["pdf_sha256"] == metadata.get("pdf_sha256"))
    quality_status = metadata.get("quality_status") or (previous["quality_status"] if same else "draft")
    metadata.update(quality_status=quality_status, author_explicit_stage=explicit,
                    quality_status_basis=("author_declared" if explicit else
                                          "prior_author_declaration" if same else "export_checkpoint"),
                    previous_author_stage=previous)
    sources = sorted(manuscript_dir(state).rglob("*.tex"))
    main = manuscript_main(state)
    editable = main if main.is_file() else next((p for p in sources if p.read_text(encoding="utf-8").strip()), None)
    metadata["source_path"] = str(editable) if editable else None
    metadata["source_sha256"] = file_sha(editable)
    try:
        bundle = verified_bundle or _source_bundle(state, metadata["source_manifest"])
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        return {"status": "error", "error": f"不能登记源码包：{exc}"}
    metadata["source_bundle_path"] = str(bundle)
    metadata["source_bundle_sha256"] = file_sha(bundle)
    if verified_bundle and metadata["source_bundle_sha256"] != metadata["verified_bundle_sha256"]:
        return {"status": "error", "error": "源码包与独立重编的版本不一致。"}
    metadata["source_bundle_manifest"] = state.hook_state.get("writing_last_source_bundle_manifest")
    subject = (metadata.get("native_review") or {}).get("review_subject") or {}
    if subject.get("artifact_id"):
        from core.review_revision import _record
        try:
            snapshot = _record(state, subject["artifact_id"], subject["version"])
        except (OSError, ValueError, KeyError, TypeError):
            snapshot = None
        package = ((snapshot or {}).get("metadata") or {}).get("reader_package") or {}
        if reviewed_sha := package.get("sha256"):
            same_package = reviewed_sha == metadata["source_bundle_sha256"]
            metadata["reader_package_review"] = {
                "status": "bound" if same_package else "unverified",
                "reviewed_sha256": reviewed_sha,
                "delivered_sha256": metadata["source_bundle_sha256"],
            }
            if not same_package:
                metadata.setdefault("known_gaps", []).append(
                    "The delivered ZIP changed after review. Recheck any claims about included files.")
    # ZIP container, PDF bytes, notes and ledger saves have independent
    # lifetimes. Content identity covers all editable project inputs by name.
    inputs = sorted((r["path"], r["sha256"]) for r in metadata["source_bundle_manifest"]["files"])
    def identity(value):
        return "sha256:" + hashlib.sha256(json.dumps(value, ensure_ascii=False,
            separators=(",", ":")).encode()).hexdigest()
    metadata["content_revision"] = identity(inputs)
    metadata["build_id"] = (identity([metadata["source_revision"], metadata["pdf_sha256"]])
                            if metadata.get("pdf_sha256") else None)
    prior_receipt = state.hook_state.get("writing_delivery_receipt") or {}
    prior_content = prior_receipt.get("content_revision")
    metadata["content_changed_since_last_export"] = (
        prior_content != metadata["content_revision"] if prior_content else None)
    metadata["manuscript_project"] = project_spec(state)
    if metadata.get("pdf_sha256"):
        from .w_reading_copy import verification_inputs
        inputs = verification_inputs(metadata["manuscript_project"], metadata["source_bundle_sha256"],
                                     metadata["pdf_sha256"])
        proof = state.hook_state.get("writing_zip_verification") or {}
        if inputs == proof.get("inputs"):
            metadata.update(rebuild_verified=True, verified_bundle_sha256=inputs[0])
    from .w_delivery_snapshot import preserve_delivery
    try:
        metadata, content = preserve_delivery(state, metadata)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        # History is auxiliary. Do not hide real working files if a volume is
        # full/unsupported or the source raced this capture. These paths are
        # observable bytes, not an authenticated archived source/PDF pair.
        root = (worktree_root(state) or paper_dir(state).parent).resolve()
        def existing(key):
            value = metadata.get(key)
            if not value:
                return None
            path = (root / value).resolve()
            return str(path) if path.is_relative_to(root) and path.is_file() else None
        observation = f"Saved export history unavailable: {exc}"
        state.append_transcript("writing_export_snapshot_unavailable", reason=str(exc),
                                pdf_path=existing("pdf_path"), source_bundle_path=existing("source_bundle_path"))
        return {"status": "partial", "snapshot_status": "unavailable", "registration_status": "not_registered",
                "snapshot_unavailable": observation, "source_path": str(manuscript_dir(state)),
                "pdf_path": existing("pdf_path"), "source_bundle_path": existing("source_bundle_path"),
                "author_notes": existing("author_notes_path"), "known_gaps": metadata["known_gaps"] + [observation],
                "note": "Existing working files remain available. No saved-pair receipt, current-pair identity or scientific approval was issued; these working paths can change with later edits."}
    # A coordinator can dispatch a reviewer directly against this saved version.
    # Bind the same prior scientific dialogue as an author-requested review.
    from core.review_revision import prepare_revision_context
    from .w_referee import _manuscript_scope
    scope = _manuscript_scope(state)
    metadata["manuscript_scope"] = scope
    try:
        context = prepare_revision_context(state, scope=scope,
            snapshot_dir=paper_dir(state) / "review_snapshots" / metadata["content_revision"].removeprefix("sha256:"),
            inherited_report=read_report_observation(paper_dir(state) / "referee_report.json"))
    except (OSError, ValueError) as exc:
        metadata["revision_history_observation"] = {"status": "unverified", "reason": str(exc)}
    else:
        if context:
            metadata["revision_context"] = context
    # Return the facts already recorded for this preserved export to its caller.
    # The producer submission binds these fields to the exact saved artifact.
    review = metadata.get("native_review") or {}
    coverage = metadata.get("final_claim_coverage") or {}
    review_summary = {
        "binding": metadata.get("review_status") or "unverified",
        "reviewer_run_id": review.get("reviewer_run_id"),
        "verdict": review.get("verdict"),
        "requested_scope": (review.get("review_request") or {}).get("kind"),
        "reviewer_reported_scope": review.get("reported_scope"),
        "review_incomplete": review.get("review_incomplete"),
        "checked_targets": len(coverage["checked"]) if "checked" in coverage else None,
        "unchecked_targets": len(coverage["unchecked"]) if "unchecked" in coverage else None,
        "unverified_targets": coverage.get("unverified"),
        "contradicted_targets": [row["target_id"] for row in metadata.get("final_claim_checks") or []
                                 if row.get("status") == "contradicted"] if review else None,
        "unassessed_prior_concerns": (metadata.get("revision_review") or {}).get("missing_required"),
    }
    if responses:
        review_summary["scientific_assignment_responses"] = [
            {k: row[k] for k in ("artifact_id", "version", "content_hash", "response_status", "reported_action") if k in row}
            for row in responses]
    metadata["review_summary"] = review_summary
    if "reader_package_review" in metadata:
        review_summary["reader_package"] = metadata["reader_package_review"]
    if review:
        from core.review_observations import review_observations
        view = review_observations({"concerns": metadata.get("review_concerns"),
                                    "final_claim_checks": metadata.get("final_claim_checks")})
        review_summary.update(reported_findings=view["findings"], finding_count=view["finding_count"],
                              critique_id=review.get("artifact_id"))
    elif historical := (metadata.get("revision_context") or {}).get("prior_critique"):
        # Locatable historical scope for callers even when this export's PDF
        # or pagination changed. The current binding/observations stay distinct.
        review_summary["earlier_scientific_opinion"] = historical
    analysis_answers = [{k: a.get(k) for k in ("artifact_id", "version", "content_hash")} for a in assessments]
    prior_opinion = (prior_receipt.get("review_summary") or {}).get("critique_id")
    revision_observation = {
        "content_changed": metadata["content_changed_since_last_export"],
        "build_changed": metadata["build_id"] != prior_receipt.get("build_id") if "build_id" in prior_receipt else None,
        "new_opinion": review.get("artifact_id") if review.get("artifact_id") != prior_opinion else None,
        "new_analysis_answers": [row for row in analysis_answers if row not in prior_receipt.get("analysis_answers", [])],
        "assessed_prior_concerns": [
            {key: row.get(key) for key in ("prior_concern_id", "disposition")}
            for row in (metadata.get("revision_review") or {}).get("assessments") or []
            if isinstance(row, dict) and row.get("prior_concern_id") and row.get("references")
        ] if review.get("artifact_id") and review.get("artifact_id") != prior_opinion else [],
    }
    metadata["revision_observation"] = revision_observation
    metadata["handoff_fields"] = ["delivery_format", "source_bundle_path", "known_gaps", "review_summary", "content_revision",
                                  "build_id", "content_changed_since_last_export", "revision_observation"]
    if metadata.get("pdf_sha256"):
        metadata["handoff_fields"] += ["pdf_path", "pdf_sha256", "pages", "visual_review",
                                       "visual_pages_seen", "author_inspect_visual_source_pages"]
    if metadata.get("rebuild_verified"):
        metadata["handoff_fields"] += ["rebuild_verified", "verified_bundle_sha256"]
    from core.ledger import sha256_text
    previous_digest, conflict = _reading_copy_check(state, metadata.get("title"), content)
    if conflict:
        return conflict
    copy_changed = previous_digest != sha256_text(content) if previous_digest else None
    from core.artifact_capabilities import save_submitted_artifact
    rec = save_submitted_artifact(state, artifact_type="manuscript",
        name=metadata.get("title") or "manuscript", content=content, metadata=metadata,
        amendment_reason=reason or f"Writing resubmission of current source revision {metadata['source_revision']}")
    saved = state.read_artifact(rec["id"])
    receipt = _publish_delivery_receipt(state, rec["id"], saved)
    declaration = receipt["author_stage_reference"]
    state.append_transcript("writing_submitted", artifact_id=rec["id"], artifact_version=rec["version"],
                            reading_copy_changed=copy_changed,
                            reused=bool(rec.get("reused")), reason=reason, quality_status=quality_status,
                            quality_status_basis=metadata["quality_status_basis"], author_stage_reference=declaration,
                            content_revision=metadata["content_revision"], revision_observation=revision_observation,
                            source_revision=metadata["source_revision"], pdf=metadata.get("pdf_path"),
                            delivery_format=metadata["delivery_format"])
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    def visible_path(value):
        return str((root / value).resolve()) if value is not None else None
    note = ("沿用同一作者已登记的稿件版本，本次提交理由已记入运行记录。" if rec.get("reused") else "已导出实际文件。")
    if rec.get("deliverable_projected_to"):
        note += (
            "deliverable_projected_to 是派单指定的纯文本副本，"
            "即使扩展名是 .zip 或 .pdf 也一样。"
            "请交付 source_bundle_path 的真实 ZIP，有 PDF 时用 pdf_path。"
        )
    return {"status": "success", "artifact": rec, "delivery_format": metadata["delivery_format"],
            "source_bundle_path": visible_path(metadata["source_bundle_path"]),
            "note": (note + "reader_package.members 是已核对的 ZIP 目录，少于 member_count 时"
                     "按 full_list 查完整清单。不要用 read_file 读取二进制 ZIP。"
                     "质量阶段是作者标记；检查、未核实与科学缺口另列，不决定任务成功或结束。"),
            "reader_package": receipt["reader_package"], "submission_reason": reason,
            **({"scientific_assignment_responses": responses} if responses else {}),
            **({"unmatched_scientific_responses": unmatched,
                "response_note": "Some replies had no unique matching assigned version and were not attributed."} if unmatched else {}),
            "quality_status": quality_status, "quality_status_basis": metadata["quality_status_basis"],
            "rebuild_verified": receipt["rebuild_verified"],
            "content_revision": metadata["content_revision"], "build_id": metadata["build_id"],
            "reading_copy_changed": copy_changed,
            "content_changed_since_last_export": metadata["content_changed_since_last_export"],
            "revision_observation": revision_observation,
            "author_stage_reference": declaration, "author_stage_applies_to_export": bool(explicit or same),
            "review_status": metadata.get("review_status"), "review_summary": review_summary,
            "known_gaps": metadata["known_gaps"],
            "cited_identity_discrepancies": (metadata.get("cited_identity_discrepancies") or [])[:8],
            "pdf_path": visible_path(metadata.get("pdf_path")), "source_path": str(manuscript_dir(state)), "author_notes": visible_path(metadata["author_notes_path"]),
            "snapshot_root": metadata["delivery_snapshot"]["root"]}


register_tool(ToolDefinition(
    name="write_author_notes", description="写随稿作者备注：来源、作者补充、研究缺口、图表事项、未采纳意见与 AI 参与说明；不进入论文正文。",
    parameters_schema={"type": "object", "properties": {"markdown": {"type": "string"}}, "required": ["markdown"]},
    allowed_node_types=["writing"]), _write_author_notes)

register_tool(ToolDefinition(
    name="submit_manuscript",
    description=("导出实际稿件与可编辑源码包。请编辑 working_root 下的真实章节，"
                 "manuscript__*.tex 是生成的阅读副本。无需先补简报、备注或评分。"
                 "缺少PDF时交源稿，source_only=true可明确选择源码。质量阶段仅为作者标记，"
                 "真实审读/视觉/结构观察分开保存，不认证科研通过或任务成功。"
                 "已有PDF须与实际源码同版。"),
    parameters_schema={"type": "object", "properties": {
        "quality_status": {"type": "string", "description": "Optional author stage label, commonly draft/needs_research/ready; not scientific approval."},
        "scientific_responses": RESPONSE_SCHEMA,
        "reason": {"type": "string"}, "force": {"type": "boolean"},
        "source_only": {"type": "boolean", "description": (
            "直接生成并登记当前工程的可编辑 ZIP；无需手动打包或写脚本。"
            "只交源码、不编译 PDF 时用 true。")},
        "verified_pdf": {"type": "boolean", "description": "用户要正式 PDF 和可重编源码时选 true。复用当前匹配的 PDF（没有才编），从交付 ZIP 独立编译核对页面后正式登记；失败不降级为源码交付。"},
        "finish_author_segment": {"type": "boolean", "description": "Optional handoff after actually completing the current requested revision: saves the real files, then returns to the complete owner's next work phase. Ordinary exports remain checkpoints. This is not a paper-quality claim or a requirement for obtaining files."}}}, allowed_node_types=["writing"]), _author_submit_manuscript)

# Register the observation hook when Writing tools are loaded.
from nodes.writing import completion as _completion  # noqa: E402,F401
