"""Build a read-only, bounded review packet from the exact returned records.

Never walk a shared worktree. In particular project_workspace.paths can be
the entire dirty tree, not the files generated for this assignment.
"""
from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

from core import secrets
from core.artifact_provenance import true_producer
from core.comparison_probe import late_factors
from core.project_workspace import resolve_tool_path
from core.review_revision import _record

MAX_TEXT = 48_000
MAX_SOURCES = 24


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _excerpt(text, n):
    if len(text) <= n:
        return text
    return text[:n // 2] + "\n[... excerpt ...]\n" + text[-(n // 2):]


def _source(state, name, expected, embedded=None):
    """A pinned sha256 permits a byte comparison, never a path bypass."""
    from nodes.experiment.tools import content_verification, report_support

    if not isinstance(name, str) or not expected or secrets.is_sensitive_path(Path(name)):
        return
    try:
        if embedded is not None:
            if not isinstance(embedded, str) or len(embedded) > content_verification.MAX_BYTES:
                return
            if sha256(embedded.encode()).hexdigest() != expected:
                return
            text = embedded
        else:
            root = Path(state.project_worktree or state.root).resolve()
            target = resolve_tool_path(state, name, write=False)
            if not target.is_relative_to(root) or target.resolve(strict=True) != target:
                return
            identity, data = content_verification.observe(target)
            if data is None or identity.get("sha256") != expected:
                return
            text = data.decode("utf-8")
        if ("\0" in text or secrets.contains_secret(text) or secrets.redact(text) != text
                or report_support._credential_assignment(text)):
            return
        return text
    except (OSError, ValueError, RuntimeError):
        return


def _delivery(raw, clean):
    checks = (clean.get("evaluation") or {}).get("checks") or []
    files = raw.get("declared_deliverables") or []
    for check in checks:
        if check.get("assessment_kind") != "delivery_object" or not check.get("passed"):
            continue
        evidence = check.get("evidence") or {}
        identity = evidence.get("identity_now") or {}
        if identity.get("kind") != "file" or not identity.get("sha256"):
            continue
        for i in check.get("declaration_indices") or []:
            if type(i) is int and 0 <= i < len(files):
                yield files[i].get("path"), identity["sha256"]


def _object(record):
    try:
        value = json.loads(record["content"])
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _typed(state, pin):
    record = _record(state, pin["id"], pin["version"])
    if record["content_hash"] != pin["content_hash"] or record["type"] != pin["type"]:
        raise ValueError("Review subject changed")
    return record


def packet(state, job):
    """Rebuild after a restart. Never substitute latest bytes for a missing input."""
    documents = []
    files = []
    missing = []
    raw, clean = {}, {}
    for pin in job["pins"]:
        record = _typed(state, pin)
        if true_producer(record) != (job["node"], job["run"]):
            raise ValueError("Not the dispatched producer")
        if pin["type"] == "raw_results":
            raw = _object(record)
        elif pin["type"] == "clean_results":
            clean = _object(record)
        else:
            documents.append((pin["id"], record["content"], pin["content_hash"]))
        if pin["type"] == "analysis_report":
            for row in (record.get("metadata") or {}).get("evidence_observations", [])[:MAX_SOURCES]:
                if row.get("status") != "available":
                    missing.append("unavailable observation")
                elif row.get("artifact_id"):
                    ref = row["artifact_id"]
                    source = _record(state, ref, row.get("version"))
                    if source["content_hash"] != row.get("content_hash"):
                        missing.append(ref)
                    elif source["type"] not in ("raw_results", "clean_results"):
                        documents.append((ref, source["content"], row["content_hash"]))
                    else:
                        missing.append(ref + " (measurement ledger, see cited experiment review)")
                else:
                    files.append((row.get("project_path") or row.get("path"), row.get("sha256")))
    files.extend(_delivery(raw, clean))
    # Preserve a source slot for implementation even in a large batch of tables.
    files.sort(key=lambda item: not str(item[0]).endswith((".py", ".R", ".jl", ".cpp")))
    leads = []
    sampled = []
    seen = set()
    for name, expected in files[:MAX_SOURCES]:
        if expected and expected in seen:
            continue
        text = _source(state, name, expected, (raw.get("support_files") or {}).get(expected))
        if not text:
            missing.append(name)
            continue
        seen.add(expected)
        hints = late_factors(text) if name.endswith(".py") else []
        if hints and job["use"] == "comparison":
            leads.extend(dict(path=name, sha256=expected, **row) for row in hints)
            documents.insert(0, (name, text, expected))
        else:
            sampled.append((name, text, expected))
    if len(files) > MAX_SOURCES:
        missing.append(f"{len(files) - MAX_SOURCES} additional files")
    if leads and job["use"] == "comparison":
        # A specific source-level doubt takes precedence over broad coverage.
        # Isolate the actual callee and its call site, before author commentary.
        lead = leads[0]
        text = next(body for name, body, _ in documents if name == lead["path"])
        lines = text.splitlines()
        start = lead["definition"] - 1
        stop = next((n for n in range(start + 1, len(lines))
                     if lines[n].strip() and not lines[n][0].isspace()), len(lines))
        snippet = "\n".join(lines[start:stop]) + "\n# ...\n" + "\n".join(
            lines[max(0, lead["table_line"] - 7):lead["call_line"] + 20])
        return secrets.redact(dict(
            use=job["use"], task=job["task"], comparison=job.get("comparison"),
            sources=[dict(ref=lead["path"], sha256=lead["sha256"],
                          excerpt=_excerpt(snippet, 14000), partial=True)],
            syntax_leads=leads[:1], upstream=[],
            unavailable=missing + ["Focused implementation check only. Other comparisons and outcomes unexamined."]))
    sources = []
    remaining = MAX_TEXT
    for name, body, stamp in [*documents, *sampled]:
        if remaining < 200:
            missing.append(name)
            continue
        cap = 8_000 if not sources else 4_000
        excerpt = _excerpt(body, min(cap, remaining))
        sources.append(dict(ref=name, sha256=stamp, excerpt=excerpt, partial=len(body) > min(cap, remaining)))
        remaining -= len(excerpt)
    return secrets.redact(dict(use=job["use"], task=job["task"], comparison=job.get("comparison"),
                               sources=sources, unavailable=missing, syntax_leads=leads,
                               upstream=job.get("upstream", [])))
