"""Small, attributable observations. Time, exit codes and file activity are not findings."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from core import secrets
from shared.lib.json_file import read_object, write_object

REVISION_KEY = "writing_revision_progress"


def _key(state):
    return [str(getattr(state, key, None) or "") for key in
            ("project_id", "session_id", "run_id", "parent_dispatch_id")]


def _path(state):
    return Path(state.root) / "work_progress.json"


def latest(state):
    path = _path(state)
    if not path.exists():
        return {}
    data = read_object(path)
    if data.get("owner") != _key(state):
        return {}
    return data


def _fact(value):
    if not isinstance(value, dict):
        return None
    seq = value.get("seq")
    if type(seq) is not int or seq < 1:
        return None
    facts = {"seq": seq}
    for field in ("unit", "outcome", "evidence", "issue", "next"):
        text = value.get(field)
        if isinstance(text, str) and text.strip():
            facts[field] = text.strip()[:512]
    if "unit" in facts and "outcome" in facts:
        return secrets.redact(facts)


def ingest(state, source, lines, *, offset=None):
    """A single writer per run. Sequence numbers belong to one bound physical job."""
    data = latest(state)
    if data.get("source") != source:
        data = {"owner": _key(state), "source": source, "seq": 0, "missing": 0,
                "latest": None, "issue": None}
    changed = 0
    for line in lines:
        if len(line) > 8192 or not line.lstrip().startswith("{"):
            continue
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            continue
        fact = _fact(item.get("research_progress") if isinstance(item, dict) else None)
        if not fact or fact["seq"] <= data["seq"]:
            continue
        data["missing"] += fact["seq"] - data["seq"] - 1
        data["seq"] = fact["seq"]
        data["latest"] = fact
        data["observed_at"] = datetime.now(UTC).isoformat()
        if fact.get("issue"):
            data["issue"] = fact
        changed += 1
    if changed or (offset is not None and offset != data.get("offset")):
        if offset is not None:
            data["offset"] = offset
        write_object(_path(state), data)
    if changed:
        state.append_transcript("work_progress", source=source, observed=changed,
                                latest=data["latest"], issue=data["issue"], missing=data["missing"])
    return data


def observe_file(state, source, path, *, terminal):
    """Read only supervisor-owned stdout. Commit bytes and facts together.

    Ignore unfinished records. Bound memory even for a binary blob or one enormous line.
    """
    data = latest(state)
    offset = data.get("offset", 0) if data.get("source") == source else 0
    if not path.exists():
        return data if data.get("source") == source else {}
    with path.open("rb") as stream:
        stream.seek(offset)
        end = path.stat().st_size
        while stream.tell() < end:
            lines = []
            start = stream.tell()
            while stream.tell() - start < 1024 * 1024 and stream.tell() < end:
                raw = stream.readline(8193)
                oversized = len(raw) > 8192
                while oversized and not raw.endswith(b"\n") and stream.tell() < end:
                    raw = stream.readline(8193)
                if not raw.endswith(b"\n") and not terminal:
                    break
                offset = stream.tell()
                if not oversized:
                    lines.append(raw.decode("utf-8", "replace"))
            data = ingest(state, source, lines, offset=offset)
            if offset != stream.tell():
                break
    return data if data.get("source") == source else {}


def report(data):
    if not data or not data.get("latest"):
        return {}
    return {"work_progress": {k: data[k] for k in ("source", "observed_at", "latest", "missing", "issue")}}


def revision_report(state):
    """Share only measured revision facts, never paths, drafts or cached receipts."""
    ledger = state.hook_state.get(REVISION_KEY)
    if not ledger:
        return {}
    from collections import Counter
    window = ledger["window"]
    counts = Counter(row["status"] for row in ledger.get("issues", {}).values())
    return {
        "issue_counts": dict(counts),
        "last_build_turn": (ledger.get("build") or {}).get("turn"),
        "build_current": (ledger.get("build") or {}).get("current"),
        "summary_turn": (state.hook_state.get("_summary_coverage") or {}).get("accepted_turn"),
        "read_rounds_since_change": ledger["rounds"],
        "recent_read_rounds": len(window),
        "mostly_repeated_rounds": sum(window),
        "last_source_change_turn": ledger.get("changed_at"),
        "last_receipt": ledger.get("last_receipt"),
        "refocused": ledger["intervened"],
    }
