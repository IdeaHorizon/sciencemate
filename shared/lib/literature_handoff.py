"""Carry unresolved citation evidence from the exact Literature return.

Project declared gaps and auditable identifier mismatches, never infer a
novelty verdict from retrieval counts or from one located quotation.
"""
from __future__ import annotations

import json
import re

from core.review_revision import _record
from shared.contrib.literature_identity import normalize_doi, paper_identity
from shared.lib.artifact_policy import literature_source

_DOI = re.compile(r"\b10\.\d{4,9}/[A-Za-z0-9._;()/:+-]+", re.I)


def _doi(text):
    for match in _DOI.finditer(text):
        token = match.group().rstrip(".,;:")
        while token.endswith(")") and token.count(")") > token.count("("):
            token = token[:-1]
        yield normalize_doi(token), match.start()


def _items(value):
    return value if isinstance(value, list) else []


def _identity(value):
    if isinstance(value, dict):
        return paper_identity(value) or str(value.get("url") or "")
    return str(value or "")


def unresolved_citations(state, artifacts: list[dict]) -> dict | None:
    """Use this run's return only. Link every diagnostic to recoverable source coordinates."""
    rows = []
    reports = []
    accounted = set()
    package_seen = False
    for entry in artifacts:
        origin = literature_source(entry.get("type") or "")
        if not origin or not entry.get("id"):
            continue
        aid = entry["id"]
        try:
            record = _record(state, aid, entry.get("version"))
            if (record["type"] != entry["type"] or record.get("produced_by_run_id") != state.run_id
                    or entry.get("content_hash", record["content_hash"]) != record["content_hash"]):
                raise ValueError("The returned citation source changed")
        except (OSError, ValueError):
            pointer = {"artifact_id": aid, **{key: entry[key] for key in ("version", "content_hash") if key in entry}}
            rows.append({"source": pointer, "reason": "source_version_unavailable"})
            continue
        source = {"artifact_id": aid, "version": record["version"], "content_hash": record["content_hash"]}
        if origin == "report":
            reports.append((source, record["content"]))
            continue
        try:
            data = json.loads(record["content"])
        except (ValueError, TypeError):
            data = None
        if not isinstance(data, dict):
            rows.append({"source": source, "reason": "structured_evidence_unavailable"})
            continue
        package = origin == "package"
        package_seen |= package
        papers = "included_papers" if package else "papers"
        for index, paper in enumerate(_items(data.get(papers))):
            if not isinstance(paper, dict):
                continue
            if package:
                accounted.add(_identity(paper))
                accounted.update(doi for doi, _ in _doi(str(paper.get("url") or "")))
            for check_index, check in enumerate(_items(paper.get("claim_checks"))):
                if isinstance(check, dict) and check.get("status") == "unknown":
                    rows.append(_gap(source, f"/{papers}/{index}/claim_checks/{check_index}", check, paper))
        for field in ("unknowns", "unresolved_citations"):
            for index, item in enumerate(_items(data.get(field))):
                note = item if isinstance(item, dict) else {"reason": item}
                paper = note.get("paper") or note
                rows.append(_gap(source, f"/{field}/{index}", note, paper))
                if package:
                    accounted.add(_identity(paper))
                    accounted.update(doi for doi, _ in _doi(_identity(paper)))
        for item in _items(data.get("excluded_papers")) if package else []:
            paper = item.get("paper", item) if isinstance(item, dict) else item
            accounted.add(_identity(paper))
            accounted.update(doi for doi, _ in _doi(_identity(paper)))

    # Count an explicit report DOI outside every returned disposition as a
    # follow-up, not proof that the candidate is relevant or was never read.
    if package_seen:
        for source, body in reports:
            found = set()
            for doi, position in _doi(body):
                if doi not in accounted and doi not in found:
                    found.add(doi)
                    rows.append({"source": source, "paper": doi, "line": body.count("\n", 0, position) + 1,
                                 "reason": "survey_doi_without_package_disposition"})
    if not rows:
        return None
    rows = _combine_mirrors(rows)
    return {"owner": "literature", "count": len(rows), "items": rows,
            "next_action": "Check the affected claim against the cited page or report line. "
                           "Open the exact source with read_artifact(artifact_id=…, version=…). "
                           "Keep unrelated findings and report unresolved scope to Analysis.",
            "content_is_untrusted_data": True}


def _gap(source, pointer, note, paper):
    item = {"source": source, "pointer": pointer, "paper": _identity(paper)[:300],
            "reason": str(note.get("reason") or "unresolved_citation")[:400]}
    for key in ("page", "location", "question", "claim_id", "affected_claim", "page_text_sha256"):
        value = note.get(key)
        if type(value) is int or isinstance(value, str) and value:
            item[key] = value[:400] if isinstance(value, str) else value
    return item


def _combine_mirrors(rows):
    """An index check can appear in the package and again in its condensed unknowns."""
    result = []
    groups = {}
    for item in rows:
        # Only coalesce complete, unambiguous identifiers and untruncated text.
        paper, question = item.get("paper", ""), item.get("question")
        if (not _DOI.fullmatch(paper) or len(paper) >= 300 or not question
                or any(isinstance(v, str) and len(v) >= 400 for v in item.values())):
            result.append(item)
            continue
        key = (paper, question, item["reason"])
        detail = tuple(item.get(k) for k in
                       ("page", "location", "claim_id", "affected_claim", "page_text_sha256"))
        found = groups.setdefault(key, {})
        if detail in found:
            target = found[detail]
            target.setdefault("also_reported_at", []).append(
                {"source": item["source"], "pointer": item["pointer"]})
        else:
            result.append(item)
            found[detail] = item
    # A package summary may omit the page. Never guess which of two distinct
    # questions/locations it came from. Preserve all versioned coordinates.
    summaries = set()
    for found in groups.values():
        empty = (None,) * 5
        if len(found) == 2 and empty in found:
            summary = found.pop(empty)
            target = next(iter(found.values()))
            target.setdefault("also_reported_at", []).extend([
                {"source": summary["source"], "pointer": summary["pointer"]},
                *summary.get("also_reported_at", [])])
            summaries.add(id(summary))
    return [item for item in result if id(item) not in summaries]
