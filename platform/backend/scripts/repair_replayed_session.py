"""Offline SQLite repair of 0.6.1 replay damage (#1721). Read-only unless --apply."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

SCOPE = "tenant_id=? AND workspace_id=? AND project_id=? AND session_id=?"
PHYSICAL = re.compile(r"[0-9a-f]+:[0-9a-f]+(?:#.*)?")


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def backup_database(path: Path, target: Path):
    # The caller already holds the writer reservation. A second, read-only
    # connection can copy a consistent snapshot including committed WAL pages.
    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
            if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Backup integrity check failed")


def duplicate_children(db, scope, root, cutoff):
    children, review = [], []
    prefix = root["id"] + "::"
    for child in db.execute(
        f"SELECT * FROM runs WHERE {SCOPE} AND parent_run_id=?", (*scope, root["id"])
    ):
        key = child["id"]
        if not child["started_at"] or timestamp(child["started_at"]) >= cutoff:
            continue
        # Runtime ids can be reusable slots. Require the exact same original
        # start under an older parent as well as the same suffix and node type.
        suffix = key[len(prefix) :]
        twin = db.execute(
            f"""SELECT id FROM runs WHERE {SCOPE} AND parent_run_id IS NOT NULL
                AND parent_run_id != ? AND id = parent_run_id || '::' || ?
                AND node_type IS ? AND started_at = ? AND created_at < ? LIMIT 1""",
            (
                *scope,
                root["id"],
                suffix,
                child["node_type"],
                child["started_at"],
                root["created_at"],
            ),
        ).fetchone()
        referenced = any(
            db.execute(f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (key,)).fetchone()
            for table, column in (
                ("commands", "run_id"),
                ("decisions", "run_id"),
                ("session_messages", "run_id"),
                ("runs", "parent_run_id"),
            )
        )
        recent = db.execute(
            f"""SELECT 1 FROM execution_events WHERE {SCOPE} AND run_id=?
                AND julianday(occurred_at) >= julianday(?) LIMIT 1""",
            (*scope, key, cutoff.isoformat()),
        ).fetchone()
        if (
            not key.startswith(prefix)
            or not suffix
            or not twin
            or referenced
            or recent
            or timestamp(child["created_at"]) < timestamp(root["created_at"])
        ):
            review.append(key)
        else:
            children.append(key)
    return children, review


def plan(db, root, scope):
    cutoff = timestamp(root["created_at"]) - timedelta(minutes=1)
    children, review = duplicate_children(db, scope, root, cutoff)
    summary = json.loads(root["summary"] or "null") or {}
    logs = summary.get("statusLog", [])
    bad, derived, cancellations = {}, {}, set()
    other_cancel = False
    owned = {f"turn-{root['id']}", f"unattended-{root['id']}"}
    rows = db.execute(
        f"""SELECT id,sequence,kind,occurred_at,file_identity,source,
                   json_extract(payload,'$.submissionId') AS assignment
            FROM execution_events WHERE {SCOPE} AND run_id=?""",
        (*scope, root["id"]),
    )
    for row in rows:
        key, seq = row["id"], row["sequence"]
        old = timestamp(row["occurred_at"]) < cutoff
        if (
            old
            and PHYSICAL.fullmatch(row["file_identity"] or "")
            and row["assignment"] not in owned
        ):
            if not row["kind"].startswith("decision."):
                bad[key] = seq
            if row["kind"] == "run.cancelled":
                if str(row["assignment"]).startswith(("turn-run_", "unattended-run_")):
                    cancellations.add(key)
        elif row["kind"] == "run.cancelled":
            other_cancel = True
        elif old and not row["file_identity"]:
            refs = json.loads(row["source"] or "{}").get("derivedFrom")
            if refs:
                derived[key] = (seq, refs)

    def matches(evidence, keys):
        event_id = evidence.get("eventId")
        if event_id:
            return event_id in keys
        return any(evidence.get("sequence") == bad[key] for key in keys)

    # Without a foreign assignment and its actual recorded cancellation, a
    # timestamp alone is insufficient to rewrite any root or accounting data.
    confirmed = any(
        entry.get("to") == "cancelled" and matches(entry.get("evidence", {}), cancellations)
        for entry in logs
    )
    if not confirmed:
        bad.clear()
    else:
        for key, (seq, refs) in derived.items():
            if all(ref in bad for ref in refs):
                bad[key] = seq
    kept = [entry for entry in logs if not matches(entry.get("evidence", {}), bad)]
    status = root["status"]
    if (
        confirmed
        and status == "cancelled"
        and not other_cancel
        and not summary.get("interruptionRequestedAt")
    ):
        status = "stale_unknown"
    report = {
        "session": root["session_id"],
        "run": root["id"],
        "duplicateChildren": children,
        "childrenNeedingReview": review,
        "oldRootEvents": len(bad),
        "removedStatusEntries": len(logs) - len(kept),
        "statusBefore": root["status"],
        "statusAfter": status,
    }
    if bad:
        summary["statusLog"] = kept
        summary["refusedProjections"] = [
            item for item in summary.get("refusedProjections", []) if not matches(item, bad)
        ]
        summary["replayRepair"] = {
            "at": datetime.now(UTC).isoformat(),
            "oldRootEvents": len(bad),
            "previousStatus": root["status"],
            "status": status,
        }
    return report, bad, summary


def apply_plan(db, scope, report, bad, summary):
    for child in report["duplicateChildren"]:
        for table, column in (
            ("execution_events", "run_id"),
            ("run_attempts", "run_id"),
            ("runs", "id"),
        ):
            db.execute(f"DELETE FROM {table} WHERE {SCOPE} AND {column}=?", (*scope, child))
    if not bad:
        return
    key = report["run"]
    db.executemany(
        f"DELETE FROM execution_events WHERE id=? AND run_id=? AND {SCOPE}",
        ((event, key, *scope) for event in bad),
    )
    prompt = completion = total = retries = 0
    cost, currencies, partial = None, set(), False
    for kind, payload in db.execute(
        f"""SELECT kind,payload FROM execution_events WHERE {SCOPE} AND run_id=?
            AND kind IN ('usage.updated','run.retrying','tool.retrying')""",
        (*scope, key),
    ):
        if kind != "usage.updated":
            retries += 1
            continue
        usage = json.loads(payload)
        prompt += int(usage.get("promptTokens") or 0)
        completion += int(usage.get("completionTokens") or 0)
        total += int(usage.get("totalTokens") or 0)
        partial |= usage.get("coverage") != "complete"
        if usage.get("cost") is not None:
            cost = (cost or Decimal(0)) + Decimal(str(usage["cost"]))
            if usage.get("currency"):
                currencies.add(usage["currency"].upper())
    changed = report["statusBefore"] != report["statusAfter"]
    db.execute(
        f"""UPDATE runs SET status=?, summary=?, retry_count=?,
            prompt_tokens=?, completion_tokens=?,
            total_tokens=?, cost=?, cost_currency=?, usage_coverage=?,
            ended_at=CASE WHEN ? THEN NULL ELSE ended_at END WHERE id=? AND {SCOPE}""",
        (
            report["statusAfter"],
            json.dumps(summary, ensure_ascii=False),
            retries,
            prompt,
            completion,
            total,
            str(cost) if cost is not None else None,
            next(iter(currencies)) if len(currencies) == 1 else None,
            "partial" if partial or not total or len(currencies) > 1 else "complete",
            changed,
            key,
            *scope,
        ),
    )
    if changed:
        db.execute(
            f"""UPDATE run_attempts SET status='stale_unknown', ended_at=NULL
                       WHERE {SCOPE} AND run_id=? AND status='cancelled' AND attempt_no=(
                       SELECT MAX(attempt_no) FROM run_attempts WHERE run_id=?)""",
            (*scope, key, key),
        )


def repair(
    database: Path, session_id: str, run_id: str, *, apply=False, backup: Path | None = None
):
    path = database.resolve(strict=True)
    if apply and not backup:
        raise ValueError("--apply requires a new --backup path")
    uri = path.as_uri() + ("?mode=rw" if apply else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        root = db.execute(
            "SELECT * FROM runs WHERE id=? AND session_id=? AND parent_run_id IS NULL",
            (run_id, session_id),
        ).fetchone()
        if not root or root["status"] not in {
            "cancelled",
            "completed",
            "completed_with_warning",
            "incomplete",
            "failed",
            "stale_unknown",
        }:
            raise ValueError("Expected an inactive root run in this session")
        scope = (root["tenant_id"], root["workspace_id"], root["project_id"], session_id)
        report, bad, summary = plan(db, root, scope)
        report["applied"] = False
        if apply and (bad or report["duplicateChildren"]):
            backup_database(path, backup)
            apply_plan(db, scope, report, bad, summary)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Foreign key check failed, rolling back")
            db.commit()
            report["applied"] = True
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup", type=Path)
    args = parser.parse_args()
    print(json.dumps(repair(**vars(args)), indent=2, ensure_ascii=False))
