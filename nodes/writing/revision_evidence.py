"""Durable revision observations. An author's check is never an independent opinion."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path

from core.work_progress import REVISION_KEY

from .tools.w_claims import _resolve_source
from .tools.w_common import paper_dir, read_json
from .tools.w_project import project_spec

CLOSED = {"verified", "rebutted"}


def concern_ids(item):
    ids = item.get("concern_ids")
    if isinstance(ids, list):
        return list(dict.fromkeys(x.strip() for x in ids if isinstance(x, str) and x.strip()))
    # Old delegations sometimes have only a pointer such as "review C2/C6/C7".
    # Do not parse arbitrary manuscript text as reviewer identifiers.
    source = str(item.get("source", ""))
    match = re.match(r"(?i)^\s*(?:review|审稿意见)\s*([CR]\d+(?:\s*/\s*[CR]\d+)*)\b", source)
    return re.findall(r"[CR]\d+", match[1].upper()) if match else []


def initialise(ledger, items):
    if "issues" in ledger:
        return
    rows = ledger["issues"] = {}
    for index, item in enumerate(items, 1):
        for key in concern_ids(item) or [f"item-{index}"]:
            row = rows.setdefault(key, {"groups": [], "status": "pending"})
            row["groups"].append(index)


def outstanding(ledger):
    return {
        key: row for key, row in ledger.get("issues", {}).items() if row["status"] not in CLOSED
    }


def navigation(ledger):
    """Track open groups separately from the remaining wording edits.

    A literal hit retires a passage from the edit queue. The author still
    needs its check once the remaining passages have been revised.
    """
    pending = outstanding(ledger)
    groups = sorted({group for row in pending.values() for group in row["groups"]})
    matched = set(ledger["matched"])
    edits = [group for group in groups if group not in matched]
    active = edits or groups
    priority = {"edited": 0, "pending": 1, "blocked": 2}
    candidates = (key for key, row in pending.items() if any(i in active for i in row["groups"]))
    key = min(candidates, key=lambda k: priority[pending[k]["status"]], default=None)
    if key:
        active.sort(key=lambda i: i not in pending[key]["groups"])
    return key, groups, active


def snapshot(ledger, key):
    issues = ledger.get("issues", {})
    return {
        "focus": key,
        "issue_counts": dict(Counter(row["status"] for row in issues.values())),
        "issues": {k: row for k, row in issues.items() if k == key or row["status"] != "pending"},
        "groups": {k: row["groups"] for k, row in issues.items()},
        "build": ledger.get("build"),
        "last_changes": ledger.get("changes", {}),
    }


def _source(state, name):
    path = _resolve_source(state, name)
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("Use a short text source or a page of the current PDF.")
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest(), data


def _render(state):
    from .tools.w_deliver import render_freshness

    report = read_json(paper_dir(state) / "render_report.json") or {}
    if report and not render_freshness(state, report):
        return report
    return {}


def revalidate(state, ledger):
    """Only invalidate facts whose sources have changed, including after restore."""
    versions = {}
    build = ledger.get("build")
    if build:
        report = _render(state)
        build["current"] = all(report.get(k) == build[k] for k in ("source_revision", "pdf_sha256"))
    for row in ledger["issues"].values():
        if "proof" not in row:
            continue
        proof = row["proof"]
        valid = True
        for path, expected in proof.get("files", {}).items():
            if path not in versions:
                try:
                    versions[path] = _source(state, path)[0]
                except (ValueError, OSError, RuntimeError):
                    versions[path] = None
            valid &= versions[path] == expected
        if "pdf_sha256" in proof:
            valid &= bool(build and build["current"] and build["pdf_sha256"] == proof["pdf_sha256"])
        if "review_revision" in proof:
            from .tools.w_deliver import manuscript_revision

            valid &= manuscript_revision(state).get("revision") == proof["review_revision"]
        if not valid:
            groups = row["groups"]
            row.clear()
            row.update(groups=groups, status="pending", reopened="evidence_changed")


def observe_receipts(state, ledger, records, turn):
    for record in records:
        value = record.get("result")
        if not isinstance(value, dict) or value.get("status") != "success":
            continue
        if record["name"] == "render_manuscript" and value.get("pdf_sha256"):
            render = _render(state)
            if not render or any(
                render[k] != value.get(k) for k in ("source_revision", "pdf_sha256")
            ):
                continue
            ledger["build"] = {
                "turn": turn,
                "source_revision": render["source_revision"],
                "pdf_sha256": render["pdf_sha256"],
                "current": True,
                "pages": len(
                    (paper_dir(state) / "pages.txt").read_text(encoding="utf-8").split("\f")
                ),
            }
        if record["name"] != "referee_review" or not value.get("critique_artifact_id"):
            continue
        from .tools.w_deliver import manuscript_revision

        revision = value.get("source_revision")
        if not revision or revision != manuscript_revision(state).get("revision"):
            continue
        for entry in (value.get("revision_review") or {}).get("assessments", []):
            row = ledger["issues"].get(entry.get("prior_concern_id"))
            disposition = {"resolved": "verified", "withdrawn": "rebutted"}.get(
                entry.get("disposition")
            )
            if row and disposition and entry.get("references") and entry.get("prior_concern_hash"):
                row.update(
                    status=disposition,
                    turn=turn,
                    by="referee",
                    proof={
                        "review_revision": revision,
                        "review": value["critique_artifact_id"],
                        "concern_hash": entry["prior_concern_hash"],
                    },
                )


def observe_changes(state, ledger, items, current, changed, turn, *, literal_groups):
    root = Path(project_spec(state)["root"]).resolve()
    for path in changed:
        name = str(Path(path).relative_to(root))
        ledger.setdefault("changes", {})[name] = {"turn": turn, "revision": current[path]}
    for row in ledger["issues"].values():
        if row["status"] in CLOSED:
            continue
        dependencies = {}
        for i in row["groups"]:
            if i in literal_groups and i not in ledger["matched"]:
                continue
            name = items[i - 1].get("path")
            if isinstance(name, str) and name:
                path = str((root / name).resolve())
                if path in changed:
                    dependencies[path] = _source(state, path)[0]
            elif i in ledger["matched"]:
                dependencies.update({p: _source(state, p)[0] for p in changed})
        if dependencies:
            groups = row["groups"]
            row.clear()
            row.update(groups=groups, status="edited", turn=turn, proof={"files": dependencies})


async def record_check(state, issue, outcome, reason, evidence=None, page=None):
    """Bind a statement to exact bytes. Keep authorship distinct from peer review."""
    ledger = state.hook_state.get(REVISION_KEY, {})
    row = ledger.get("issues", {}).get(issue)
    if not row or outcome not in {"verified", "rebutted", "blocked"} or not reason.strip():
        return {"status": "error", "error": "Choose an active revision ID, outcome and reason."}
    if row.get("by") == "referee" and row["status"] in CLOSED:
        return {"status": "error", "error": "An independent observation already covers this ID."}
    proof = {"files": dict(row.get("proof", {}).get("files", {}))}
    cited_manuscript = False
    root = Path(project_spec(state)["root"]).resolve()
    try:
        for cite in evidence or []:
            path, quote = cite["path"], cite["quote"]
            sha, data = _source(state, path)
            if not quote.strip() or quote.encode() not in data:
                raise ValueError("Quote missing from the current source.")
            cited_manuscript |= _resolve_source(state, path).is_relative_to(root)
            proof["files"][path] = sha
            start = data.index(quote.encode())
            proof.setdefault("citations", []).append(
                {
                    "path": path,
                    "byte_range": [start, start + len(quote.encode())],
                }
            )
        if page is not None:
            report = _render(state)
            if not report:
                raise ValueError("Render the current version before checking a printed page.")
            pages = (paper_dir(state) / "pages.txt").read_text(encoding="utf-8").split("\f")
            index = page["number"] - 1
            if (
                not 0 <= index < len(pages)
                or not page["quote"].strip()
                or page["quote"] not in pages[index]
            ):
                raise ValueError("Page citation does not match this PDF.")
            proof.update(
                page=index + 1,
                pdf_sha256=report["pdf_sha256"],
                page_offset=pages[index].index(page["quote"]),
            )
            previous = ledger.get("build") or {}
            same_pdf = previous.get("pdf_sha256") == report["pdf_sha256"]
            ledger["build"] = {
                "source_revision": report["source_revision"],
                "current": True,
                "pdf_sha256": report["pdf_sha256"],
                "pages": len(pages),
                "turn": previous.get("turn") if same_pdf else None,
            }
        if outcome == "verified" and not (cited_manuscript or page):
            raise ValueError("Cite the checked passage in the current manuscript or PDF.")
        if outcome != "blocked" and not (proof.get("citations") or page):
            raise ValueError("Supply an exact source or page quotation.")
    except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
        return {"status": "error", "error": str(exc)}
    row.pop("reopened", None)
    row.update(
        status=outcome,
        reason=reason[:320],
        proof=proof,
        by="author",
        turn=state.hook_state.get("_current_turn"),
    )
    return {
        "status": "success",
        "issue": issue,
        "outcome": outcome,
        "proof": proof,
        "scope": "Author's check with matched citations. No independent approval.",
    }
