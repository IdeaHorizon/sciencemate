"""Read-only manuscript and study evidence. File integrity does not imply scientific approval."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from shared.lib.artifact_policy import research_evidence_role
from shared.lib.filesystem import open_regular_input
from shared.lib.scientific_assessments import pinned_assessment

from .artifact_delivery import SUBMISSION_FIELD, delivery_metadata, submission_status
from .artifact_provenance import true_producer
from .ledger import Head, RecordStore, indexed_ledger_reads, sha256_text, workspace_store
from .paths import project_run_path
from .review_observations import manuscript_review_history
from .review_reuse import _file_hash
from .review_revision import (
    _effective_concern_rows,
    _project_path,
    _record,
    native_critique,
    validate_review_references,
)
from .secrets import redact
from .study_history import _review_has_observations

_INVALID = (ValueError, TypeError, KeyError, OSError, AttributeError, RuntimeError)


def _short(value, size=240):
    return " ".join(str(value or "").split())[:size]


def _pin(head):
    return dict(artifact_id=head.artifact_id, version=head.version, content_hash=head.sha256)


def _cite(pin):
    return f"{pin['artifact_id']} v{pin['version']} sha256:{pin['content_hash'][:16]}"


def _digest(body):
    # Repeated deposits, formatting changes and reassignment do not add results.
    return sha256_text(" ".join(body.split()))


def _source(state, ref, excluded):
    """Only hash explicitly observed inputs. Do not discover progress by walking a project."""
    raw = ref.get("project_path") or ref.get("path")
    expected = str(ref.get("sha256") or "").removeprefix("sha256:")
    if not raw or not expected:
        return None
    try:
        path = _project_path(state, raw, allow_library=True)
        if (
            path in excluded
            or set(path.parts) & {".research", ".state", ".git", "deliveries", "review_snapshots"}
            or path.name
            in {
                "science_goal.json",
                "research_intake.json",
                "transcript.jsonl",
                "tool_results.jsonl",
                "events.jsonl",
                "ledger.jsonl",
                "referee_report.json",
                "delivery_report.json",
            }
            or path.suffix == ".log"
            or not path.stat().st_size
        ):
            return None
        label = f"{raw} sha256:{expected[:16]}"
        if path.suffix in {".csv", ".tsv", ".json", ".txt", ".md"} and path.stat().st_size <= 65536:
            with os.fdopen(open_regular_input(path), "rb") as f:
                data = f.read(65537)
            body = data.decode("utf-8")
            if not body.strip() or sha256_text(body) != expected:
                return None
            return _digest(body), label + " " + _short(body, 200)
        if _file_hash(path) != expected:
            return None
    except _INVALID:
        return None
    return expected, label


@dataclass
class _Inventory:
    """A single read of the current workspace, shared by study and manuscript checks."""

    state: Any
    store: RecordStore
    heads: dict[str, Head]
    progress: set[str] = field(default_factory=set)
    by_id: dict[str, tuple[dict, str]] = field(default_factory=dict)
    excluded: set[Path] = field(default_factory=set)
    files: dict[tuple[str, str], tuple[str, str] | None] = field(default_factory=dict)

    def observe(self, ref):
        if item := self.by_id.get(ref.get("artifact_id")):
            pin, digest = item
            if all(ref.get(k) == v for k, v in pin.items()):
                return digest, _cite(pin)
            return None
        key = ref.get("project_path") or ref.get("path"), ref.get("sha256")
        if not all(key):
            return None
        if key not in self.files:
            self.files[key] = _source(self.state, ref, self.excluded)
        return self.files[key]


def _inventory(view, ordered, result):
    """Expose the current plan and distinguish Analysis interpretations from measured inputs."""
    context, sources = [], {}
    # Legacy/native saves may coexist under different names despite the singleton policy.
    # The most recent save is authoritative even if its bytes later become unreadable.
    latest_plan = next((h for h in ordered if h.artifact_type == "research_plan"), None)
    for head in ordered:
        kind = head.artifact_type
        role = research_evidence_role(kind)
        if role != "result":
            view.excluded.add(view.store.abs_path(head).resolve())
            if role != "context":
                continue
            if kind == "research_plan" and head is not latest_plan:
                continue
        record = view.store.record(head.artifact_id)
        if (
            not record
            or not record["content"].strip()
            or sha256_text(record["content"]) != head.sha256
        ):
            if head is latest_plan:
                result["gaps"].append("当前正式研究计划无法核验 " + _cite(_pin(head)))
            continue
        body = record["content"]
        pin = _pin(head)
        line = f"{_cite(pin)} {_short(body, 360)}"
        if role == "context":
            if kind == "research_plan":
                revision = head.metadata.get("plan_revision") or {}
                result["plan"] = dict(
                    pin, path=head.path, kind=revision.get("kind", "unclassified")
                )
                reason = _short(revision.get("declared_reason"))
                line = f"正式计划 {line} 变动 {result['plan']['kind']} {reason}"
            if kind in {"pre_registration", "search_protocol"}:
                line = ("已冻结 " if head.frozen else "未冻结 ") + line
            if head is latest_plan:
                context.insert(0, line)
            else:
                context.append(line)
        else:
            digest = _digest(body)
            view.progress.add(digest)
            sources.setdefault(digest, line)
            view.by_id[head.artifact_id] = (pin, digest)
    for head in ordered:
        if (
            head.artifact_type != "analysis_report"
            or head.metadata.get("record") != "scientific_assessment"
        ):
            continue
        assessment = pinned_assessment(view.state, _pin(head))
        if not assessment:
            continue
        meta = assessment["metadata"]
        observed = []
        for ref in meta.get("evidence_observations") or []:
            if ref.get("status") != "available":
                continue
            if source := view.observe(ref):
                digest, label = source
                view.progress.add(digest)
                observed.append(label)
        context.append(
            f"方向判断 {_cite(_pin(head))} {_short(meta.get('question'))} "
            f"{_short(meta.get('finding') or meta.get('disposition'))} "
            f"可核对依据 {_short('、'.join(observed)) or '未找到'}"
        )
    from core.study_feedback import available_goal_digest, review_bindings
    comparisons = review_bindings(view.state)
    if comparisons:
        view.progress.add(sha256_text(json.dumps(comparisons, sort_keys=True)))
        result["study_comparisons"] = comparisons
        scope = available_goal_digest(view.state)
        unresolved = [row["dispatch_id"] for row in comparisons
                      if scope and row.get("goal_digest") == scope and row.get("owed_by") == "analysis"]
        if unresolved:
            result["gaps"].append("研究比较尚待 Analysis 处置，当前证据不足以认证整稿。" + "、".join(unresolved))
        for row in comparisons[-4:]:
            context.insert(0, f"检验 {row['test_id'] or '探索性诊断'} {row['dispatch_id']} {row['conformance']} "
                           f"Analysis {row['action'] or '待判断'} 可用范围 {row['evidence_use']} "
                           f"依据有效 {row['sources_current']} {_short(row['reason'])}")
    return context[:5] + list(sources.values())[:6]


def _whole_article(state, author, metadata):
    if metadata.get("genre") == "project_summary":
        return False
    root = project_run_path(state, author)
    if root:
        from nodes.writing.work_owner import effective_scope, load_owner

        scope = metadata["manuscript_scope"]
        child = SimpleNamespace(
            root=root,
            run_id=author,
            project_id=scope.get("project_id"),
            session_id=scope.get("session_id"),
            node_type="writing",
        )
        owner = load_owner(child)
        if owner:
            return effective_scope(child, owner) == "complete_manuscript"
    return metadata.get("genre") in {"sci_article_en", "sci_article_zh", "nature_article"}


def _current_review(view, paper, meta):
    state = view.state
    # Frozen Writing snapshots have their own id. The common history index joins
    # only matching author, scope, source and PDF. Older sessions may lack a session id.
    history = manuscript_review_history(view.store, view.heads)
    reviews = history.get((paper.artifact_id, paper.version, paper.sha256), [])
    receipt = meta.get("native_review") or {}
    if not reviews and meta.get("review_status") == "bound" and receipt:
        reviews = [dict(id=receipt["artifact_id"], version=receipt["version"], at="")]
    if not reviews:
        raise ValueError("未找到同版整稿独审记录")
    latest = max(reviews, key=lambda row: row["at"])
    if latest.get("status") in {"observations_only", "partial_opinion"}:
        raise ValueError("最新同版独审尚未完成，请核对阶段记录 " + latest["id"])
    record, opinion = native_critique(
        state, latest["id"], latest["version"], allow_project_manuscript=True
    )
    subject = opinion["review_subject"]
    reviewed = _record(state, subject["artifact_id"], subject["version"])
    snapshot = reviewed["metadata"]
    owner = paper.produced_by_run_id
    reviewed_pdf = (subject.get("pdf_variant_sha256") or {}).get("primary")
    if (
        true_producer(record)[1] in {None, "", owner}
        or true_producer(reviewed) != ("writing", owner)
        or snapshot.get("manuscript_scope") != meta["manuscript_scope"]
        or snapshot.get("source_revision") != meta["source_revision"]
        or snapshot.get("pdf_sha256") != meta["pdf_sha256"]
        or reviewed_pdf != meta["pdf_sha256"].removeprefix("sha256:")
        or (
            subject["artifact_id"] != paper.artifact_id
            and snapshot.get("snapshot_for_run_id") != owner
        )
        or (subject["artifact_id"] == paper.artifact_id and subject["version"] != paper.version)
    ):
        raise ValueError("审稿对象、作者、源码或 PDF 与本次交付不一致")
    if not latest["at"] and record["content_hash"] != receipt["content_hash"]:
        raise ValueError("独审凭据与原件不一致")
    return record, opinion, snapshot


def _review(view, paper, meta, result):
    from nodes.writing.tools.w_deliver import review_evidence_manifest

    state = view.state
    gaps = result["gaps"]
    record, opinion, snapshot = _current_review(view, paper, meta)
    result["review_id"] = record["id"]
    review_pin = {key: record[key] for key in ("version", "content_hash")}
    review_pin["artifact_id"] = record["id"]
    # Distinct from progress. During a model call an identifier may acquire a
    # new version with no new research results or even the same manuscript body.
    binding = [
        _pin(paper),
        review_pin,
        meta["source_revision"],
        meta["pdf_sha256"],
        meta[SUBMISSION_FIELD]["metadata_sha256"],
        snapshot.get("evidence_revision"),
        result["plan"],
    ]
    from core import manuscript_evidence, research_target
    if research_target.required(state):
        permit = manuscript_evidence._current_review(state, manuscript_evidence.session_evidence(state))
        proof = (state.hook_state.get(manuscript_evidence._REVIEW) or {}).get("research_target")
        if not permit or not proof:
            gaps.append("整稿缺少覆盖当前研究目标与原件的有效成文复核。")
        else:
            binding.extend([permit, proof])
            if missing := research_target.checked_claims(proof, permit, opinion.get("final_claim_checks") or []):
                gaps.append("整稿独审的已支持主张缺少核心检验的确认材料引用 " + "、".join(missing))
    result["binding"] = sha256_text(json.dumps(binding, sort_keys=True))
    coverage = opinion.get("final_claim_coverage") or {}
    revision = opinion.get("revision_review") or {}
    subject = opinion["review_subject"]
    scope = (opinion.get("review_request") or {}).get("kind")
    lines = [
        f"独审 {_cite(review_pin)} 对象 {_cite(subject)} "
        f"范围 {scope} 已核对 {len(coverage.get('checked') or [])} 项 "
        f"{opinion.get('verdict')} {_short(opinion.get('summary'), 420)}"
    ]
    if (
        scope != "full"
        or not _review_has_observations(opinion)
        or opinion.get("review_incomplete")
        or record["metadata"].get("review_incomplete")
        or opinion.get("unverified_checks")
        or opinion.get("unbound_observations")
        or coverage.get("incomplete")
        or coverage.get("unchecked")
        or coverage.get("unverified")
        or revision.get("missing_required")
        or revision.get("incomplete")
        or revision.get("unverified_previous_review")
    ):
        details = []
        if opinion.get("unbound_observations"):
            details.append("有核对记录未绑定，请查本版独审的 unbound_observations")
        if coverage.get("unchecked") or coverage.get("unverified"):
            details.append(f"主张核验需对照送审快照 {_cite(subject)} 的 final_claim_targets 原编号")
        if opinion.get("unverified_checks"):
            details.append("独审披露的限制见 unverified_checks")
        gaps.append("整稿独审未完成，仍有未核验的范围、主张或返修意见"
                    + ("（" + "，".join(details) + "）" if details else ""))
    if errors := validate_review_references(state, opinion):
        gaps.append("独审引用或回应无法复核 " + _short(errors[0]))
    concerns = _effective_concern_rows(state, record, opinion, include_contradictions=True)
    blocking = [c for c in concerns if c["severity"] in {"major", "critical", "blocker"}]
    result["review"] = dict(review_pin, scope=scope, verdict=opinion.get("verdict"),
                            unresolved=[c["concern_id"] for c in blocking])
    checks = opinion.get("final_claim_checks") or []
    if checks:
        sample = next((c for c in checks if c.get("status") != "supported"), checks[0])
        lines.append(
            f"主张核对 {sample.get('target_id')} {sample.get('status')} "
            f"{_short(sample.get('rationale'))} {_short(sample.get('references'))}"
        )
    if (
        blocking
        or opinion.get("verdict") in {"block", "major_concerns", "reject"}
        or any(c.get("status") == "contradicted" for c in checks)
    ):
        gaps.append("独审仍有重大异议或与证据矛盾的主张")
    for row in (blocking or concerns)[:4]:
        lines.append(
            f"异议 {row['concern_id']} {row['severity']} {_short(row.get('title'))} "
            f"{_short(row.get('description'))}"
        )
    if opinion.get("published_findings"):
        lines.append("独审过程提出的意见 " + _short(opinion["published_findings"], 420))
    assessments = revision.get("assessments") or []
    if assessments:
        lines.append("返修复核 " + _short(assessments, 420))
        if not errors:
            for row in assessments:
                if row.get("disposition") in {"resolved", "withdrawn"} and row.get("references"):
                    view.progress.add("resolved:" + row["prior_concern_hash"])
    manifest = snapshot.get("evidence_manifest") or {}
    if result.get("study_comparisons") and manifest.get("study_comparisons") != result["study_comparisons"]:
        gaps.append("整稿独审未覆盖当前正式检验与 Analysis 处置")
    if manifest:
        if (
            subject.get("evidence_revision") != manifest["revision"]
            or review_evidence_manifest(state, baseline=manifest)["revision"]
            != manifest["revision"]
        ):
            gaps.append("独审所据原件、计算结果或研究记录已变化，需重新核验")
    bound = {}
    protocols = set(manifest.get("protocol_source_candidates") or [])
    for ref in manifest.get("files") or []:
        if ref.get("path") not in protocols and (source := view.observe(ref)):
            bound[source[0]] = source[1]
    for check in [*checks, *assessments, *concerns]:
        for ref in check.get("references") or []:
            if source := view.observe(ref):
                bound[source[0]] = source[1]
    if not bound:
        gaps.append("同版独审未关联可核验的研究依据，请提供原始材料、结果表、推导或文献证据")
    lines.extend("独审依据 " + label for label in list(bound.values())[:6])
    view.progress.update(bound)
    # A new score, summary or reviewer id alone never counts as resolving an issue.
    if not gaps:
        view.progress.add("full-review-complete")
    return lines


def _manuscripts(state, ordered, manuscript_id=""):
    for head in ordered:
        scope = head.metadata.get("manuscript_scope") or {}
        if (
            head.artifact_type == "manuscript"
            and head.produced_by_node_type == "writing"
            and not head.metadata.get("snapshot_for_run_id")
            and scope.get("project_id") == state.project_id
            and (
                head.artifact_id == manuscript_id
                if manuscript_id
                else scope.get("session_id") == state.session_id
            )
        ):
            yield head


def uncompiled_article(state):
    """A single intact source-only submission can identify an existing author project."""
    if not (getattr(state, "project_id", None) and state.session_id and state.project_worktree):
        return None
    root = Path(state.project_worktree)
    try:
        with indexed_ledger_reads():
            store = workspace_store(root)
            papers = list(_manuscripts(state, store.heads().values()))
            if len(papers) != 1:
                return None
            paper = papers[0]
            record = store.record(paper.artifact_id)
            meta = delivery_metadata(record)
            if meta.get("delivery_format") != "source_only":
                return None
            status = submission_status(record, root)
            author = paper.produced_by_run_id
            directory = meta["manuscript_scope"]["manuscript_path"]
            if (status["registered"] and status["submitted_by_run_id"] == author
                    and status["working_copy_matches"] and _whole_article(state, author, meta)
                    and not Path(directory).is_absolute() and ".." not in Path(directory).parts
                    and directory == meta["manuscript_project"]["working_root"]
                    and (root / directory).resolve().is_relative_to(root.resolve())
                    and (root / directory).is_dir()):
                from shared.lib.pdf_toolchain import describe_failure

                return dict(manuscript=_pin(paper), author=author, edit_target=directory,
                            sources=[meta.get("source_path"), meta.get("source_bundle_path")],
                            diagnosis=describe_failure(meta.get("render_failure")))
    except _INVALID:
        return None


def _inspect(view, ordered, manuscript_id, result, expected):
    state = view.state
    gaps = result["gaps"]
    paper = next(_manuscripts(state, ordered, manuscript_id), None)
    if not paper:
        gaps.append("未找到指定整稿" if manuscript_id else "尚无本会话的整稿交付")
        return []
    if expected and _pin(paper) != expected:
        gaps.append("稿件版本已变更，请核对本次交付原件")
        return []
    record = view.store.record(paper.artifact_id)
    status = submission_status(record, Path(state.project_worktree))
    if not status["registered"] or status.get("submitted_by_run_id") != paper.produced_by_run_id:
        gaps.append("整稿未登记或交付文件校验失败 " + _short(status["errors"]))
        return []
    meta = delivery_metadata(record)
    if not _whole_article(state, paper.produced_by_run_id, meta):
        gaps.append("交付范围不是完整科研论文")
        return []
    result["manuscript_id"] = paper.artifact_id
    if meta.get("delivery_format") == "source_only":
        from shared.lib.pdf_toolchain import describe_failure
        if note := describe_failure(meta.get("render_failure")):
            result["pdf_diagnosis"] = note
    if (
        meta.get("delivery_format") != "pdf"
        or not meta.get("build_id")
        or not meta.get("source_revision")
        or not all(
            meta.get(f"{key}_{field}") for key in ("source", "pdf") for field in ("path", "sha256")
        )
    ):
        gaps.append("缺少同版可编辑稿或 PDF")
    elif status.get("working_copy_matches") is True:
        result["pdf_verified"] = True
        result["rebuild_verified"] = bool(
            meta.get("rebuild_verified") is True and meta.get("source_bundle_sha256")
            and meta.get("verified_bundle_sha256") == meta["source_bundle_sha256"])
    if status.get("working_copy_matches") is not True:
        gaps.append("工作区源码或 PDF 与已登记稿件不一致")
    if status["stage"] == "needs_research":
        gaps.append("作者标记仍需补充研究")
    body = record["content"]
    abstract = (
        body.partition("source: sections/abstract.tex ===")[2]
        or body.partition(r"\begin{abstract}")[2]
    )
    lines = [
        f"已登记整稿 {_cite(_pin(paper))} {_short(meta.get('title'))} 作者标记 {status['stage']}",
        f"可编辑稿 {meta.get('source_path')} PDF {meta.get('pdf_path')}",
        f"正文摘录 {_short(abstract or body, 650)}",
        f"作者记录的局限 {_short(meta.get('known_gaps'), 400) or '无'}",
    ]
    if meta.get("delivery_format") == "pdf":
        try:
            lines.extend(_review(view, paper, meta, result))
        except _INVALID as exc:
            gaps.append("同版独审无法核验 " + _short(exc))
    return lines


def collect_science_evidence(state: Any, *, manuscript_id: str = "", expected=None) -> dict:
    """Collect auditable facts. Only an explicit id may take over another session's paper."""
    result = dict(manuscript_id="", review_id="", plan={}, gaps=[], binding="")
    progress, lines = set(), []
    try:
        if not getattr(state, "project_worktree", None):
            raise ValueError("尚未绑定项目工作区")
        with indexed_ledger_reads():
            store = workspace_store(Path(state.project_worktree))
            heads = store.heads()
            ordered = sorted(heads.values(), key=lambda head: head.created_at, reverse=True)
            view = _Inventory(state, store, heads, progress)
            context = _inventory(view, ordered, result)
            lines = _inspect(view, ordered, manuscript_id, result, expected) + context
    except _INVALID as exc:
        result["gaps"].append("无法核验研究材料 " + _short(exc))
    result["gaps"] = redact(result["gaps"])
    result["summary"] = redact("\n".join(["缺口 " + g for g in result["gaps"]] + lines))[:6000]
    result["fingerprint"] = sha256_text("\n".join(sorted(progress)))
    result["ready"] = bool(result["binding"] and result["review_id"] and not result["gaps"])
    return result


def manuscript_evidence(state, author, record, pin):
    """Attach facts to the actual author return. Never select another paper by recency."""
    submission = submission_status(record)
    meta = delivery_metadata(record)
    scope = meta.get("manuscript_scope") or {}
    if (not author or not submission["registered"] or submission.get("submitted_by_run_id") != author
            or meta.get("snapshot_for_run_id") or scope.get("project_id") != state.project_id
            or scope.get("session_id") != state.session_id or not _whole_article(state, author, meta)):
        return None
    facts = collect_science_evidence(state, manuscript_id=pin["artifact_id"], expected=pin)
    receipt = dict(manuscript=pin, review=facts.get("review"), stage=submission.get("stage"),
                   checks_complete=facts["ready"], gaps=facts["gaps"], plan=facts["plan"])
    for check in ("pdf_verified", "rebuild_verified"):
        receipt[check] = facts.get(check, False)
    if facts.get("pdf_diagnosis"):
        receipt["pdf_diagnosis"] = facts["pdf_diagnosis"]
    if facts["binding"]:
        receipt.update(binding=facts["binding"], fingerprint=facts["fingerprint"])
    return receipt
