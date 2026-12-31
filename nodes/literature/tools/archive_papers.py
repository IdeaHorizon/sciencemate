"""Archive literature search results and locally cache obtainable full text."""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from types import SimpleNamespace
import time
from concurrent.futures import ThreadPoolExecutor

from core.naming import canonical_artifact_name
from core.state import State, _slug
from core.tool_registry import ToolDefinition, register_tool

from .scihub_fetcher import get_full_text, paper_cache_dir, fulltext_capabilities
from .paper_images import extract_paper_image, fetch_paper_image_url, generate_title_card, materialize_image_url
from shared.contrib.paper_image_policy import image_record_needs_replacement, image_record_rejection_reason
from .literature_catalog import retry_asset_records, upsert_paper, upsert_papers
from shared.contrib.literature_provenance import selected_metadata_provenance
from shared.contrib.literature_status import abstract_processing_status
from shared.contrib.literature_identity import (PublicationIdentityIndex, arxiv_reference,
                                                content_key, normalize_title, publication_id)

# 全文获取涉及多个来源和浏览器回退；90 秒通常只够处理少量论文。
# 默认放宽到 10 分钟，仍可用 HARNESS_FULLTEXT_BUDGET_SECONDS 覆盖。
DEFAULT_FULLTEXT_BUDGET_SECONDS = 600.0
logger = logging.getLogger(__name__)


def _parse_papers_json(value: str) -> list[dict[str, Any]]:
    """解析模型传入的论文数组，并容忍一次可识别的尾部右括号。"""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        text = str(value or "").lstrip()
        try:
            parsed, end = json.JSONDecoder().raw_decode(text)
        except json.JSONDecodeError:
            raise exc
        trailing = text[end:].strip()
        # 某些模型工具调用会把合法数组错误地序列化成数组后多一个右括号。
        # 只容忍这一个明确模式，不能吞掉任意尾部垃圾。
        if trailing != "}" or not isinstance(parsed, list):
            raise exc
    if not isinstance(parsed, list):
        raise ValueError("papers_json 必须是论文数组")
    return parsed


def _restore_original_metadata(paper: dict[str, Any]) -> bool:
    """Restore a source abstract by DOI; never archive a model-written summary.

    The durable index is queried through its identity API. Versioned search
    caches supply papers that have not yet reached the index; pickle is ignored.
    """
    from .search_engines import Paper, read_search_cache
    from .local_index import INDEX_DB, LocalPaperIndex
    from core.paths import literature_cache_dir

    paper["abstract"] = ""
    paper.pop("abstract_source", None)
    original_provenance = paper.get("metadata_provenance")
    provenance = dict(original_provenance) if isinstance(original_provenance, dict) else {}
    provenance.pop("abstract", None)
    paper["metadata_provenance"] = provenance
    doi = publication_id(paper)
    if not doi:
        return False
    original = content_key(paper)

    def accept(candidate: Paper) -> bool:
        if content_key(candidate) != original:
            return False
        abstract = candidate.abstract
        if not isinstance(abstract, str) or not abstract.strip():
            return False
        paper["abstract"] = abstract.strip()
        if not paper.get("source") and candidate.source:
            paper["source"] = candidate.source
        origins = candidate.metadata_provenance or {}
        origin = origins.get("abstract") if isinstance(origins, dict) else None
        # A merged record's overall source need not be its abstract's source.
        # Legacy records without field provenance remain unknown.
        if origin:
            provenance["abstract"] = origin
            paper["abstract_source"] = origin
        return True

    # A populated index avoids scanning every query cache on each archive.
    # Missing/broken indexes must not prevent recovery from valid JSON caches.
    try:
        if Path(INDEX_DB).is_file():
            requested = Paper(title=str(paper.get("title") or ""), doi=str(paper.get("doi") or ""),
                              arxiv_id=arxiv_reference(paper).identifier)
            index = LocalPaperIndex(str(INDEX_DB))
            candidate = index.get_papers_by_identity([requested]).get(original)
            if candidate is not None and accept(candidate):
                return True
    except Exception as exc:
        logger.warning("literature source index lookup skipped: %s", exc)

    best = None
    try:
        for path in literature_cache_dir().glob("*.json"):
            for candidate in read_search_cache(path) or []:
                if content_key(candidate) != original:
                    continue
                abstract = candidate.abstract
                if isinstance(abstract, str) and abstract.strip():
                    if best is None or len(abstract.strip()) > len(best.abstract.strip()):
                        best = candidate
    except OSError as exc:
        logger.warning("literature source cache lookup skipped: %s", exc)
    return best is not None and accept(best)


def _text_sidecar(pdf_path: str, text: str) -> str:
    if not pdf_path or not text or not pdf_path.lower().endswith(".pdf"):
        return ""
    path = Path(pdf_path).with_suffix(".txt")
    path.write_text(text, encoding="utf-8")
    return str(path)


def _paper_key(paper: dict[str, Any]) -> tuple[str, str]:
    doi = content_key(paper)
    title = re.sub(r"\W+", "", str(paper.get("title") or "").lower())
    return doi, title


def _reconcile_classification(classification: Any, indexed: list[dict[str, Any]]) -> Any:
    """让分类统计与最终 literature_index 使用同一论文集合。"""
    if not isinstance(classification, dict):
        return classification
    allowed = {_paper_key(p) for p in indexed}
    allowed_dois = {k[0] for k in allowed if k[0]}
    allowed_titles = {k[1] for k in allowed if k[1]}
    clusters = classification.get("clusters")
    if isinstance(clusters, list):
        for cluster in clusters:
            if not isinstance(cluster, dict) or not isinstance(cluster.get("papers"), list):
                continue
            kept = []
            for paper in cluster["papers"]:
                if isinstance(paper, dict):
                    key = _paper_key(paper)
                    matches = (key[0] in allowed_dois if key[0] else key[1] in allowed_titles)
                    if matches:
                        kept.append(paper)
            cluster["papers"] = kept
            cluster["paper_count"] = len(kept)
        classification["total_papers"] = len(indexed)
    return classification


def _article_dir_name(paper: dict[str, Any]) -> str:
    """Return a stable, human-readable directory name for one paper."""
    import hashlib
    doi = content_key(paper)
    if doi:
        name = doi.replace("/", "__")
        name = re.sub(r"[^a-z0-9._-]+", "_", name).strip("._")
        return name or "doi-unknown"
    title = re.sub(r"\s+", " ", str(paper.get("title") or "").strip().lower())
    digest = hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
    return f"no-doi-{digest}"


def _article_directory(root: str | Path, paper: dict[str, Any]) -> Path:
    """Leave preprints archived under older title or journal keys in place."""
    article = Path(root) / _article_dir_name(paper)
    if arxiv_reference(paper).number:
        return article
    separate = article.with_name("publication-" + article.name)
    if separate.is_dir():
        return separate
    index = article / "index" / "index.json"
    if index.is_file():
        try:
            saved = json.loads(index.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return article
        if isinstance(saved, dict) and arxiv_reference(saved).number:
            return separate
    return article


def _article_layout(root: str, paper: dict[str, Any]) -> dict[str, Path]:
    """Create the shared cross-run layout for one paper."""
    article = _article_directory(root, paper)
    layout = {"article": article, "index": article / "index",
              "paper": article / "paper", "figure": article / "figure"}
    for path in layout.values():
        path.mkdir(parents=True, exist_ok=True)
    return layout


def _write_article_index(record: dict[str, Any], index_dir: Path) -> str:
    """Write per-paper metadata; the run artifact remains the audit manifest."""
    path = index_dir / "index.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    image = record.get("image") if isinstance(record.get("image"), dict) else {}
    figure_status = str(record.get("figure_status") or image.get("status") or "not_requested")
    manifest = {
        "schema_version": 1,
        "paper_id": index_dir.parent.name,
        "components": {
            "index": {
                "status": str(record.get("index_status") or "acquired"),
                "retry_eligible": str(record.get("index_status") or "acquired") != "acquired",
            },
            "paper": {
                "status": str(record.get("fulltext_status") or "not_requested"),
                "retry_eligible": str(record.get("fulltext_status") or "not_requested")
                in {"not_requested", "fetch_failed", "deferred", "oa_unknown", "unavailable"},
            },
            "figure": {
                "status": figure_status,
                "retry_eligible": figure_status in {"not_requested", "failed", "unavailable", "deferred"}
                or image.get("fallback") == "title_card",
            },
        },
        "updated_at": time.time(),
    }
    (index_dir.parent / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    # JSON is the auditable source of truth; SQLite is only a rebuildable lookup catalog.
    # A shared filesystem lock/permission problem must never block literature delivery.
    try:
        upsert_paper(index_dir.parent.parent, record)
    except Exception as exc:  # pragma: no cover - filesystem-specific failures
        logger.warning("literature catalog update skipped: %s", exc)
    return str(path.resolve())


def _has_figure(record):
    image = record.get("image") or {}
    return (isinstance(image, dict) and image.get("status") in {"available", "extracted"}
            and image.get("fallback") != "title_card" and image.get("method") != "title_card"
            and "_title_card" not in Path(str(image.get("path") or "")).name
            and Path(str(image.get("path") or "")).is_file()
            and not image_record_rejection_reason(image, paper_doi=record.get("doi") or ""))


def _defer_figure(record, reason="image_budget_exhausted"):
    record.update(figure_status="deferred", figure_failure_reason=reason,
                  image={"status": "deferred", "reason": reason})


def _complete_figure(record, deadline):
    def expired():
        return deadline is not None and time.monotonic() >= deadline

    if expired():
        return _defer_figure(record)
    article_dir = record["article_dir"]
    remote = fetch_paper_image_url(record, record["index_dir"], deadline=deadline)
    if expired() or remote.get("status") == "deferred":
        return _defer_figure(record)
    local_remote = (materialize_image_url(remote, article_dir, record, image_subdir="figure", deadline=deadline)
                    if remote.get("status") == "available" else remote)
    if expired() and local_remote.get("status") != "available":
        return _defer_figure(record)
    pdf_image = (extract_paper_image(record, article_dir, deadline=deadline, image_subdir="figure")
                 if not expired() else {"status": "deferred", "reason": "image_budget_exhausted"})
    if local_remote.get("status") == "available":
        record["image"] = {
            "schema_version": 1, "status": "available", "path": local_remote.get("path", ""), "url": local_remote.get("url", ""),
            "source": local_remote.get("source", "remote"), "method": local_remote.get("method", ""),
            "page": None, "figure_label": "", "score": None, "width": None, "height": None,
            "sha256": local_remote.get("sha256", ""), "reason": "", "pdf_fallback": pdf_image,
        }
    else:
        record["image"] = pdf_image
        record["image"]["remote_attempt"] = local_remote
        if expired():
            return _defer_figure(record)
        if pdf_image.get("status") == "unavailable":
            # Always leave a visible, explicitly labelled card when neither
            # remote nor PDF extraction produced a real paper image.
            record["image"] = generate_title_card(record, str(article_dir), image_subdir="figure")
            record["image"]["remote_attempt"] = local_remote
            record["image"]["pdf_attempt"] = pdf_image
    record["figure_status"] = record["image"].get("status", "unavailable")
    record["figure_failure_reason"] = record["image"].get("reason", "")


def _try_figure(record, deadline):
    try:
        _complete_figure(record, deadline)
    except Exception as exc:
        logger.warning("Optional literature figure failed: %s", type(exc).__name__)
        record.update(figure_status="failed", figure_failure_reason="image_processing_failed",
                      image={"status": "failed", "reason": "image_processing_failed"})


def _archive_one(
    paper: dict[str, Any],
    output_dir: str,
    deadline: float | None = None,
    *,
    defer_figure: bool = False,
    restore_original_metadata: bool = True,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from .reading import reading_state
    record = dict(paper)
    # Computed fields never come from the caller's summary or a previous review.
    for key in ("reading_state", "claim_checks", "fulltext_url", "doi_source", "pdf_sha256",
                "public_copy_attempts", "fulltext_reason", "fetch_failure_reasons", "verified_arxiv_id",
                "article_dir", "index_dir", "index_path", "figure_dir", "paper_dir", "identifier_fields"):
        record.pop(key, None)
    public_sources = record.pop("public_sources", None)
    if restore_original_metadata:
        abstract_restored = _restore_original_metadata(record)
        record["abstract_provenance"] = "source_cache" if abstract_restored else "unavailable"
    else:
        record["abstract_provenance"] = str(
            record.get("abstract_provenance")
            or ("source_index" if record.get("abstract") else "unavailable")
        )
    record.update({
        "fulltext_status": "unavailable", "fulltext_source": "",
        "pdf_path": "", "text_path": "", "fulltext_chars": 0,
        "fetch_attempted": [],
        "is_oa": bool(paper.get("is_oa", False)),
        "oa_status": paper.get("oa_status", ""),
        "oa_url": paper.get("oa_url", ""),
        "image": {
            "schema_version": 1, "status": "unavailable", "path": "", "url": "",
            "source": "", "method": "", "page": None, "figure_label": "",
            "score": None, "width": None, "height": None,
            "sha256": "", "reason": "not_processed",
        },
    })
    ref = arxiv_reference(record)
    if ref.error or (not ref.number and str(record.get("source")).lower() == "arxiv"
                     and not any(record.get(k) for k in ("doi", "url", "pdf_url")) and not public_sources):
        record.update(fulltext_reason=ref.error or "missing_arxiv_id", identifier_fields=list(ref.fields))
        record["reading_state"] = reading_state(record)
        return record
    if ref.number:
        record["arxiv_id"] = ref.identifier
    layout = _article_layout(output_dir, record)
    article_dir, index_dir, paper_dir, figure_dir = (layout["article"], layout["index"], layout["paper"], layout["figure"])
    # Reuse the real figure from disk even across runs. A model-supplied
    # path is not an archive record and must not mark the figure complete.
    try:
        saved = json.loads((index_dir / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if (isinstance(saved, dict) and _has_figure(saved)
            and _article_directory(output_dir, saved) == article_dir):
        _retain_archived_figure(record, saved)
    if deadline is not None and time.monotonic() >= deadline:
        record["fulltext_status"] = "deferred"
        record["fulltext_reason"] = "fulltext_budget_exhausted"
        if not _has_figure(record):
            _defer_figure(record)
        record.update({"article_dir": str(article_dir.resolve()), "index_dir": str(index_dir.resolve()),
                       "paper_dir": str(paper_dir.resolve()), "figure_dir": str(figure_dir.resolve())})
        record["reading_state"] = reading_state(record)
        record["index_path"] = _write_article_index(record, index_dir)
        return record

    # archive_papers and get_full_text now share one legal-first strategy chain.
    result = get_full_text(SimpleNamespace(**record, public_sources=public_sources), output_dir=str(paper_dir),
                           deadline=deadline, previous=previous)
    pdf_path = str(result.get("pdf_path", "") or "")
    text = str(result.get("text", "") or "")
    # 将 OA 判定写回最终 index，即使没有成功下载 PDF。
    if "is_oa" in result:
        record["is_oa"] = bool(result.get("is_oa"))
    if result.get("oa_status"):
        record["oa_status"] = result.get("oa_status")
    if result.get("oa_url"):
        record["oa_url"] = result.get("oa_url")
    attempts = ((previous or {}).get("public_copy_attempts") or []) + result.get("public_copy_attempts", [])
    if attempts:
        record["public_copy_attempts"] = attempts
    if result.get("fulltext_url"):
        record["fulltext_url"] = result["fulltext_url"]
    if result.get("doi_source"):
        record["doi_source"] = result["doi_source"]
    if result.get("pdf_sha256"):
        record["pdf_sha256"] = result["pdf_sha256"]
    if result.get("verified_arxiv_id"):
        record["verified_arxiv_id"] = result["verified_arxiv_id"]
    record["fetch_attempted"] = list(result.get("attempted_strategies", []))
    record["fetch_failure_reasons"] = dict(result.get("failure_reasons", {}))
    # A PDF may exist even when text extraction is incomplete; image enrichment
    # can still use it without changing fulltext semantics.
    if pdf_path.lower().endswith(".pdf") and Path(pdf_path).exists():
        record["pdf_path"] = str(Path(pdf_path).resolve())
    record.update({"article_dir": str(article_dir.resolve()), "index_dir": str(index_dir.resolve()),
                   "paper_dir": str(paper_dir.resolve()), "figure_dir": str(figure_dir.resolve())})
    if result.get("source") == "not_oa":
        record["fulltext_status"] = "not_oa"
        record["fulltext_reason"] = "unpaywall_reports_not_oa"
    elif result.get("source") == "oa_unknown":
        record["fulltext_status"] = "oa_unknown"
        record["fulltext_reason"] = result.get("oa_reason", "oa_status_unavailable")
    elif pdf_path.lower().endswith(".pdf") and text and len(text) > 500:
        text_path = _text_sidecar(pdf_path, text)
        if text_path:
            record.update({
                "fulltext_status": "downloaded",
                "fulltext_source": result.get("source", ""),
                "pdf_path": str(Path(pdf_path).resolve()),
                "text_path": str(Path(text_path).resolve()),
                "fulltext_chars": len(text),
            })
    elif paper.get("url") or paper.get("pdf_url") or paper.get("doi") or attempts or record["fetch_attempted"]:
        record["fulltext_status"] = "fetch_failed"
    if not _has_figure(record):
        if defer_figure:
            _defer_figure(record, "awaiting_image_stage")
        else:
            _try_figure(record, deadline)
    # Save the full-text result before the next paper starts.
    record["reading_state"] = reading_state(record)
    record["index_path"] = str((index_dir / "index.json").resolve())
    _write_article_index(record, index_dir)
    return record


def complete_missing_assets(
    output_dir: str,
    *,
    limit: int = 20,
    budget_seconds: float = DEFAULT_FULLTEXT_BUDGET_SECONDS,
) -> dict[str, int]:
    """补齐统一 catalog 中尚未尝试或抓取失败的 paper/figure。

    调用方负责七天调度；本函数有批量上限和总时间预算，单篇失败不会阻断
    后续记录。已有 Index 摘要被视为来源元数据，不经过模型也不会被清空。
    """
    candidates = retry_asset_records(output_dir, limit=limit)
    deadline = time.monotonic() + max(1.0, float(budget_seconds))
    totals = {"candidates": len(candidates), "completed": 0, "failed": 0, "deferred": 0}
    for record in candidates:
        if time.monotonic() >= deadline:
            totals["deferred"] += 1
            continue
        try:
            _archive_one(
                record,
                output_dir,
                deadline=deadline,
                restore_original_metadata=False,
            )
            totals["completed"] += 1
        except Exception:
            totals["failed"] += 1
            logger.warning(
                "Periodic literature asset completion failed for %r",
                record.get("title", ""),
                exc_info=True,
            )
    return totals


def complete_missing_figures(
    output_dir: str,
    *,
    limit: int = 20,
    budget_seconds: float = DEFAULT_FULLTEXT_BUDGET_SECONDS,
    profile_user_id: str | None = None,
    journal_names: list[str] | None = None,
    project_only: bool = False,
    catalog_keys: list[str] | None = None,
    completed_keys: list[str] | None = None,
    concurrency: int = 3,
    cancelled=None,
) -> dict[str, int]:
    """Retry only real figures for feed papers; never enter the PDF chain."""
    from .publication_types import is_journal_notice_title
    scanned = retry_asset_records(
        output_dir,
        limit=max(10000, len(catalog_keys or [])) if journal_names or project_only or catalog_keys is not None else max(20, int(limit) * 5),
        profile_user_id=profile_user_id, catalog_keys=catalog_keys, skip_replaced_figures=True,
    )
    from .journal_scope import journal_key as venue_key

    wanted = {venue_key(name) for name in journal_names or []}
    if catalog_keys is not None:
        priority = {key: index for index, key in enumerate(catalog_keys)}
        scanned = [record for record in scanned if str(record.get("doi") or "").lower() in priority]
        scanned.sort(key=lambda record: priority[str(record.get("doi") or "").lower()])
    elif wanted:
        # Publish substantive papers with source abstracts before corrections
        # and empty indexes from the same subscription batch.
        scanned.sort(key=lambda record: not bool(str(record.get("abstract") or "").strip()))
    candidates: list[dict[str, Any]] = []
    for record in scanned:
        if is_journal_notice_title(record.get("title") or ""):
            continue
        if project_only and "project_profile" not in (record.get("feed_acquisition_routes") or []):
            continue
        if wanted and venue_key(record.get("venue")) not in wanted:
            continue
        image = record.get("image") if isinstance(record.get("image"), dict) else {}
        status = str(record.get("figure_status") or image.get("status") or "not_requested")
        if (
            image_record_rejection_reason(image, paper_doi=record.get("doi"))
            or record.get("literature_preparation") != "ready"
            or status in {"", "not_requested", "failed", "unavailable"}
            or image.get("fallback") == "title_card"
        ):
            candidates.append(record)
        if len(candidates) >= max(1, int(limit)):
            break

    deadline = time.monotonic() + max(1.0, float(budget_seconds))
    totals = {"candidates": len(candidates), "completed": 0, "failed": 0, "deferred": 0}
    def complete(record):
        if (cancelled and cancelled()) or time.monotonic() >= deadline:
            return "deferred", None
        record["abstract_enrichment_attempted"] = True
        record["literature_preparation"] = "pending"
        try:
            image = record.get("image") if isinstance(record.get("image"), dict) else {}
            # Existing assets already satisfy the attempted-enrichment contract.
            # Repair their gate without fetching the same image again.
            if (
                (record.get("abstract") or record.get("abstract_lookup_completed"))
                and image.get("status") in {"available", "generated"}
                and not image_record_rejection_reason(image, paper_doi=record.get("doi"))
            ):
                record["literature_preparation"] = "ready"
                archive_indexes_only([record], output_dir)
            else:
                archive_index_and_figure(record, output_dir)
            return "completed", str(record.get("doi") or "").lower()
        except Exception:
            logger.warning("Periodic literature figure completion failed for %r", record.get("title", ""), exc_info=True)
            return "failed", None
    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, 6))) as workers:
        for status, key in workers.map(complete, candidates):
            totals[status] += 1
            if key and completed_keys is not None:
                completed_keys.append(key)
    return totals



def _merge_index_metadata(existing: dict, incoming: dict) -> dict:
    """A partial refresh must retain completed fields and their original sources."""
    record = dict(existing)
    for key, value in incoming.items():
        if value not in (None, "", [], {}):
            if key == "abstract" and len(str(value).strip()) < len(str(record.get(key) or "").strip()):
                continue
            record[key] = value
        elif key not in record:
            record[key] = value
    record["metadata_provenance"] = selected_metadata_provenance(existing, incoming, record)
    record["abstract_status"] = abstract_processing_status(record)
    return record


def _retain_archived_figure(record: dict, existing: dict) -> None:
    for field in ("image", "figure_status", "figure_attempted", "figure_failure_reason"):
        if field in existing:
            record[field] = existing[field]


def archive_indexes_only(
    papers: list[dict[str, Any]], output_dir: str
) -> list[dict[str, Any]]:
    """保存学术搜索 Index，不进行 PDF 或图片网络请求。

    三个资产目录仍会同时创建；未尝试的 paper/figure 用结构化状态记录，供
    后台补齐任务识别，不能与真实抓取失败混为一谈。
    """
    archived: list[dict[str, Any]] = []
    for paper in papers:
        incoming = dict(paper)
        layout = _article_layout(output_dir, incoming)
        article_dir, index_dir = layout["article"], layout["index"]
        index_path = index_dir / "index.json"
        existing: dict[str, Any] = {}
        if index_path.is_file():
            try:
                parsed = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    existing = parsed
            except (OSError, ValueError):
                pass

        record = _merge_index_metadata(existing, incoming)
        # An older index may contain a website decoration or another paper's
        # thumbnail. Queue it on refresh, unless another worker already fixed it.
        doi = record.get("doi")
        if image_record_needs_replacement(record.get("image"), paper_doi=doi):
            prior = existing.get("image")
            if (
                isinstance(prior, dict) and prior.get("status") in {"available", "generated", "extracted"}
                and not image_record_rejection_reason(prior, paper_doi=doi)
            ):
                _retain_archived_figure(record, existing)
                if existing.get("literature_preparation") == "ready" and record["abstract_status"] in {"available", "not_found"}:
                    record["literature_preparation"] = "ready"
            else:
                record["literature_preparation"] = "pending"
                record["figure_status"] = "failed"
                record["figure_failure_reason"] = image_record_rejection_reason(record["image"], paper_doi=doi)
        # The same DOI can be discovered by multiple users and source routes.
        # Index-first acquisition must retain them just like figure archival does.
        for field in ("feed_acquisition_routes", "profile_user_ids", "second_level_domains"):
            if field in existing or field in incoming:
                record[field] = list(dict.fromkeys([*(existing.get(field) or []), *(incoming.get(field) or [])]))
        record["author_identities"] = list({str(row.get("author_id")): row for row in [*(existing.get("author_identities") or []), *(incoming.get("author_identities") or [])] if isinstance(row, dict) and row.get("author_id")}.values())
        record.setdefault("abstract", "")
        record.setdefault("authors", [])
        record.update({
            "article_dir": str(article_dir.resolve()),
            "index_dir": str(index_dir.resolve()),
            "paper_dir": str(layout["paper"].resolve()),
            "figure_dir": str(layout["figure"].resolve()),
            "index_path": str(index_path.resolve()),
            "index_status": "acquired" if record.get("title") else "partial",
            "index_failure_reason": "" if record.get("title") else "missing_title",
            "index_attempted_at": time.time(),
        })
        record.setdefault("fulltext_status", "not_requested")
        record.setdefault("fulltext_reason", "academic_search_index_only")
        record.setdefault("pdf_path", "")
        record.setdefault("text_path", "")
        record.setdefault("figure_status", "not_requested")
        record.setdefault("figure_failure_reason", "academic_search_index_only")
        record.setdefault("image", {
            "schema_version": 1,
            "status": "not_requested",
            "path": "",
            "url": "",
            "source": "",
            "method": "",
            "reason": "academic_search_index_only",
        })
        index_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        manifest = {
            "schema_version": 1,
            "paper_id": article_dir.name,
            "components": {
                "index": {
                    "status": record["index_status"],
                    "retry_eligible": record["index_status"] != "acquired",
                },
                "paper": {
                    "status": record["fulltext_status"],
                    "retry_eligible": record["fulltext_status"]
                    in {"not_requested", "fetch_failed", "deferred", "oa_unknown"},
                },
                "figure": {
                    "status": record["figure_status"],
                    "retry_eligible": record["figure_status"]
                    in {"not_requested", "failed", "unavailable"},
                },
            },
            "updated_at": time.time(),
        }
        (article_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        archived.append(record)
    upsert_papers(output_dir, archived)
    return archived


def archive_index_and_figure(paper: dict[str, Any], output_dir: str) -> dict[str, Any]:
    """归档后台增量采集所需的两项资产，不触发全文下载。

    E2E 的 ``_archive_one`` 仍负责 PDF/全文；后台 harvester 使用本函数，避免
    用户并不需要的全文下载占满网络和来源配额。figure 优先走公开落地页/图像
    URL，失败后生成明确标注的标题卡片；所有尝试和失败原因写入 index.json。
    """
    incoming = dict(paper)
    layout = _article_layout(output_dir, incoming)
    article_dir, index_dir, paper_dir, figure_dir = (layout["article"], layout["index"], layout["paper"], layout["figure"])
    existing: dict[str, Any] = {}
    old_index = index_dir / "index.json"
    if old_index.is_file():
        try:
            parsed = json.loads(old_index.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except (OSError, ValueError):
            existing = {}

    # 已完成的真实插图下轮直接跳过；标题卡只是明确标注的临时兜底，下一轮
    # 仍要重试远程插图。否则一次网络抖动会把兜底永久固化。
    existing_image = existing.get("image") if isinstance(existing.get("image"), dict) else {}
    doi = incoming.get("doi") or existing.get("doi")
    existing_real_figure = (
        existing_image.get("status") == "available"
        and existing_image.get("fallback") != "title_card"
        and "_title_card" not in Path(str(existing_image.get("path") or "")).name
        and not image_record_rejection_reason(existing_image, paper_doi=doi)
    )
    record = {**existing, **incoming}
    retained = _merge_index_metadata(existing, incoming)
    # Preserve completed bibliographic fields, while letting retry/status fields
    # (including an explicitly cleared error) follow the current attempt.
    for field in (
        "title", "authors", "abstract", "year", "venue", "doi", "url", "pub_date",
        "pdf_url", "keywords", "subjects", "fields_of_study",
    ):
        if field in retained:
            record[field] = retained[field]
    record["metadata_provenance"] = selected_metadata_provenance(existing, incoming, record)
    record["abstract_status"] = abstract_processing_status(record)
    if record["abstract_status"] in {"retry_pending", "access_blocked"}:
        record["literature_preparation"] = "pending"
    # 同一论文可能由期刊采集和项目画像检索同时发现。来源路线取并集，
    # 不能由后到的一条覆盖先到的一条，否则资讯分栏会随机变化。
    record["feed_acquisition_routes"] = list(dict.fromkeys([
        *list(existing.get("feed_acquisition_routes") or []),
        *list(incoming.get("feed_acquisition_routes") or []),
    ]))
    record["profile_user_ids"] = list(dict.fromkeys([
        *list(existing.get("profile_user_ids") or []),
        *list(incoming.get("profile_user_ids") or []),
    ]))
    record["second_level_domains"] = list(dict.fromkeys([
        *list(existing.get("second_level_domains") or []),
        *list(incoming.get("second_level_domains") or []),
    ]))
    record["author_identities"] = list({str(row.get("author_id")): row for row in [*(existing.get("author_identities") or []), *(incoming.get("author_identities") or [])] if isinstance(row, dict) and row.get("author_id")}.values())
    stale_repair = (
        existing.get("literature_preparation") == "ready"
        and existing_image.get("replaced_figure_reason")
        and image_record_needs_replacement(incoming.get("image"), paper_doi=doi)
    )
    if existing.get("index_status") == "acquired" and (existing_real_figure or stale_repair):
        # 资产可以跳过，但新发现路线、用户归属和学科映射仍必须持久化。
        # 否则一篇先被期刊路线发现的论文，之后命中Project画像时会被提前
        # return 掉，永远进不了该用户的小红书候选池。
        record["harvest_skip_reason"] = "rejected_figure_already_replaced" if stale_repair else "index_and_figure_already_acquired"
        _retain_archived_figure(record, existing)
        if abstract_processing_status(record) in {"available", "not_found"}:
            record["literature_preparation"] = "ready"
        record["index_path"] = str((index_dir / "index.json").resolve())
        _write_article_index(record, index_dir)
        return record
    record.setdefault("abstract", "")
    record.setdefault("authors", [])
    record["index_status"] = "acquired" if record.get("title") or record.get("doi") else "failed"
    record["index_failure_reason"] = "" if record["index_status"] == "acquired" else "source_returned_incomplete_metadata"
    record["index_attempted_at"] = time.time()
    record["fulltext_status"] = existing.get("fulltext_status", "not_requested")
    record["fulltext_reason"] = existing.get("fulltext_reason", "periodic_harvest_does_not_fetch_fulltext")
    record.setdefault("pdf_path", existing.get("pdf_path", ""))
    record.setdefault("text_path", existing.get("text_path", ""))
    record.setdefault("fetch_attempted", existing.get("fetch_attempted", []))

    # 首先复用既有 figure；没有才做一次轻量网页图像尝试。
    figure_attempted: list[str] = []
    if existing_real_figure and existing_image.get("path"):
        image = existing_image
    else:
        remote = fetch_paper_image_url(record, str(index_dir))
        figure_attempted.append(str(remote.get("method") or remote.get("source") or "publisher_landing"))
        image = materialize_image_url(remote, str(article_dir), record, image_subdir="figure") if remote.get("status") == "available" else remote
        if image.get("status") != "available":
            failure = str(image.get("reason") or "image_not_found")
            failures = {failure, *(image.get("failure_reasons") or [])}
            image = generate_title_card(record, str(article_dir), image_subdir="figure")
            image["fallback"] = "title_card"
            image["failure_reason"] = failure
            # Do not finish a repair on a timeout, access challenge or an
            # unclassified error, even when another source had no article figure.
            if failures <= {"no_image_metadata", "foreign_article_image", "website_brand_asset",
                            "website_ui_asset", "website_advertisement"}:
                replaced_reason = existing_image.get("replaced_figure_reason")
                for previous in (existing_image, incoming.get("image")):
                    if image_record_needs_replacement(previous, paper_doi=doi):
                        replaced_reason = image_record_rejection_reason(previous, paper_doi=doi)
                        break
                if replaced_reason and image.get("status") in {"available", "generated"}:
                    image["replaced_figure_reason"] = replaced_reason
    record["figure_attempted"] = figure_attempted
    record["figure_status"] = "acquired" if image.get("status") == "available" else "failed"
    if abstract_processing_status(record) in {"available", "not_found"}:
        record["literature_preparation"] = "ready"
    record["figure_failure_reason"] = str(image.get("failure_reason") or "") if record["figure_status"] == "acquired" else str(image.get("reason") or "image_not_found")
    record["image"] = image
    record.update({"article_dir": str(article_dir.resolve()), "index_dir": str(index_dir.resolve()),
                   "paper_dir": str(paper_dir.resolve()), "figure_dir": str(figure_dir.resolve())})
    # Set the path before writing so the SQLite catalog receives the complete
    # index location in the same operation.
    record["index_path"] = str((index_dir / "index.json").resolve())
    _write_article_index(record, index_dir)
    return record


async def _archive_papers(
    state: State,
    papers_json: str,
    name: str,
    classification_json: str = "",
    **_: Any,
) -> dict:
    """Persist a project literature index and cache arXiv/Sci-Hub full text locally."""
    try:
        papers = _parse_papers_json(papers_json)
    except Exception as exc:
        return {"status": "error", "error": f"papers_json 解析失败: {exc}"}
    # 零篇论文是如实的空结果（判决拆除三波，archive_papers:382 D 删）：
    # manifest/metadata 的 paper_count=0 就是这份账，不逼模型硬塞论文。

    classification: Any = None
    if classification_json:
        try:
            classification = json.loads(classification_json)
        except Exception as exc:
            return {"status": "error", "error": f"classification_json 解析失败: {exc}"}

    output_dir = paper_cache_dir()
    budget_env = os.environ.get("HARNESS_FULLTEXT_BUDGET_SECONDS")
    budget = float(budget_env) if budget_env is not None else DEFAULT_FULLTEXT_BUDGET_SECONDS
    deadline = time.monotonic() + budget if budget > 0 else None
    # One run may archive batches for the same survey. Cited paper_index values
    # are positions in that survey, so follow-up batches must not reorder it.
    from .reading import _check, _manifest, _pdf_path, public_attempts, reading_state, standard_attempts, synchronize_review
    from .candidate_review import CandidatePool

    index_id = "literature_index__" + _slug(canonical_artifact_name("literature_index", name))
    previous = state.read_artifact(index_id)
    manifest = {}
    review_meta = {}
    if previous and (previous.get("provenance") or {}).get("by_run_id") == state.run_id:
        review_meta = {k: v for k, v in previous["metadata"].items()
                       if k in ("managed_review", "source_index", "survey_draft", "alternate_drafts")}
        try:
            manifest = _manifest(state, index_id)
        except (TypeError, ValueError):
            return {"status": "error", "error": "同名索引格式不同，已保留原件。请使用新的索引名称。"}
    indexed = manifest.get("papers", [])
    identities = PublicationIdentityIndex()
    for record in indexed:
        record.setdefault("fulltext_status", "unavailable")
        record["reading_state"] = reading_state(record)
        identities.remember(record)
    pool = None
    figures = {}
    attempted = set()

    def queue_figure(row):
        if not row.get("article_dir") or not row.get("index_dir") or _has_figure(row):
            return
        # Only revisit this batch and its canonical archive, never write
        # through a legacy location or a caller-supplied directory.
        article = _article_directory(Path(output_dir).resolve(), row)
        if Path(row["index_dir"]) == article / "index" and Path(row["article_dir"]) == article:
            figures[article] = row

    for paper in papers:
        if not isinstance(paper, dict):
            continue
        paper.pop("identifier_receipt", None)
        if not paper.get("doi") and paper.get("authors") and paper.get("year"):
            pool = pool or CandidatePool(state)
            pool.restore_identifier(paper)
        attempt = (_article_dir_name(paper), str(paper.get("year")), str(paper.get("url")), str(paper.get("pdf_url")),
                   str(paper.get("oa_url")), str(paper.get("public_sources")))
        if attempt in attempted and not arxiv_reference(paper).error:
            continue
        attempted.add(attempt)
        existing = identities.find(paper)
        if (existing is None and paper.get("public_sources") and paper.get("title")
                and not paper.get("year") and not publication_id(paper) and not arxiv_reference(paper).error):
            # A follow-up may supply only a title and URL. Retain the original
            # identifier only when the title is unambiguous in this survey.
            title = normalize_title(paper["title"])
            matches = [row for row in indexed if normalize_title(row.get("title")) == title]
            if len(matches) == 1:
                existing = matches[0]
        if existing and existing.get("fulltext_status") == "downloaded":
            try:
                if _pdf_path(existing).is_file():
                    queue_figure(existing)
                    continue
            except (OSError, ValueError):
                pass  # Unverified or replaced file. Reacquire and recheck citations below.
        if existing is None:
            fresh = _archive_one(dict(paper), output_dir, deadline, defer_figure=True)
            indexed.append(fresh)
            identities.remember(fresh)
        else:
            # A follow-up can supply just a new URL. A missing field must not
            # discard the known DOI and silently turn off the identity check.
            retry = dict(paper)
            for key in ("title", "doi", "year", "authors", "venue", "url", "source", "is_oa", "oa_url",
                        "pdf_url", "arxiv_id", "arxiv_url"):
                if not retry.get(key) and existing.get(key):
                    retry[key] = existing[key]
            fresh = _archive_one(retry, output_dir, deadline, previous=existing, defer_figure=True)
            notes = existing.get("claim_checks") or []
            for key in ("fulltext_reason", "fulltext_url", "doi_source", "pdf_sha256", "public_sources", "verified_arxiv_id"):
                existing.pop(key, None)
            existing.update(fresh)
            existing["claim_checks"] = [_check(existing, note) for note in notes]
            existing["reading_state"] = reading_state(existing)
            identities.remember(existing)
        queue_figure(existing if existing is not None else fresh)
    downloaded_count = sum(p["fulltext_status"] == "downloaded" for p in indexed)
    deferred_count = sum(p["fulltext_status"] == "deferred" for p in indexed)
    classification = _reconcile_classification(
        classification if classification is not None else manifest.get("classification"), indexed)
    manifest = {
        **manifest,
        "schema_version": 1,
        "paper_count": len(indexed),
        "classification": classification,
        "papers": indexed,
        "storage": {
            "paper_cache_dir": str(Path(output_dir).resolve()),
            "layout": "<doi>/{index,paper,figure}",
            "catalog": str((Path(output_dir) / "literature_catalog.sqlite3").resolve()),
            "scope": "cross_project_local_cache",
        },
        "fulltext_budget_seconds": budget,
        "fulltext_capabilities": fulltext_capabilities(),
    }
    def checkpoint():
        manifest["figure_deferred_count"] = sum(row.get("figure_status") == "deferred" for row in indexed)
        return state.save_artifact(
            artifact_type="literature_index",
            name=name,
            content=json.dumps(manifest, ensure_ascii=False, indent=2),
            metadata={
                **review_meta,
                "paper_count": len(indexed),
                "downloaded_count": downloaded_count,
                "deferred_count": deferred_count,
                "classified": classification is not None,
            },
        )

    if figures:
        # A cancelled figure pass must not lose the survey, positions or
        # reading notes. Each completed figure also has its per-paper index.
        checkpoint()
        try:
            for article, row in figures.items():
                _try_figure(row, deadline)
                try:
                    _write_article_index(row, article / "index")
                except OSError as exc:
                    # The text and its index were already saved. Keep them
                    # usable and let a later pass retry just this figure.
                    logger.warning("Optional figure index update failed: %s", type(exc).__name__)
                    _defer_figure(row, "image_index_update_failed")
        finally:
            artifact = checkpoint()
    else:
        artifact = checkpoint()
    if review_meta.get("managed_review"):
        if not synchronize_review(state, artifact["id"], manifest):
            from .finalize_evidence_package import refresh_bound_packages
            refresh_bound_packages(state, artifact["id"], manifest)
    return {
        "status": "success", "artifact_id": artifact["id"], "reading": [
            {"paper_index": i, "title": p.get("title"), "state": p["reading_state"],
             "standard_attempts": standard_attempts(p),
             **{k: p[k] for k in ("arxiv_id", "verified_arxiv_id", "identifier_fields") if p.get(k)},
             "text_path": p.get("text_path"), "attempts": public_attempts(p)}
            for i, p in enumerate(indexed)
        ],
        "paper_count": len(indexed),
        "downloaded_count": downloaded_count,
        "fetch_failed_count": sum(p["fulltext_status"] == "fetch_failed" for p in indexed),
        "not_oa_count": sum(p["fulltext_status"] == "not_oa" for p in indexed),
        "oa_unknown_count": sum(p["fulltext_status"] == "oa_unknown" for p in indexed),
        "deferred_count": deferred_count,
        "figure_deferred_count": manifest["figure_deferred_count"],
        "paper_cache_dir": str(Path(output_dir).resolve()),
        "fulltext_capabilities": fulltext_capabilities(),
    }


register_tool(
    ToolDefinition(
        name="archive_papers",
        description=(
            "把纳入调研的论文保存为 literature_index artifact，并将可获得的全文"
            "保存到本地 literature/papers/<doi>/{index,paper,figure}/。保留每篇论文的 source 来源字段。"
            "先查缓存和已配置的常规全文渠道，失败后才访问提供的公开链接。仅为影响结论或关键实验判断且仍缺全文的论文补找作者主页。"
            "PDF 成功后同时保存抽取文本 .txt，并从本地 PDF 提取代表性图片到"
            "literature/papers/<doi>/figure/；每篇的 index/index.json 记录全部元数据和文件路径。图片失败只记录在 image 元数据中，不阻断索引或全文状态。每篇都会记录"
            "元数据、全文状态、来源和本地路径。分类过的论文必须把 classify_papers "
            "完整返回作为 classification_json 传入。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "papers_json": {"type": "string", "description": "最终纳入调研的完整论文 JSON 数组；保留 source。补查关键论文时提供题名、DOI 和 public_sources（已检索到的作者主页、机构库或直接 PDF 的 HTTPS URL 数组），支持仅传一篇。"},
                "name": {"type": "string", "description": "同一次运行内，同名索引保留原篇目和序号并追加新论文。另建独立清单时使用新名称。"},
                "classification_json": {
                    "type": "string",
                    "description": "classify_papers 的完整 JSON 返回；未分类时留空。",
                    "default": "",
                },
            },
            "required": ["papers_json", "name"],
        },
        allowed_node_types=["literature"],
        risk_level="low",
    ),
    _archive_papers,
)
