"""Offline repair operates on a copy of the real SQLite execution schema."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models.execution import (
    EXECUTION_TABLES,
    ExecutionEvent,
    Run,
    RunAttempt,
    SessionMessage,
    SessionProjection,
)
from scripts.repair_replayed_session import repair


@pytest.fixture
def damaged(tmp_path):
    file = tmp_path / "database.sqlite"
    engine = create_engine(f"sqlite:///{file}")
    Base.metadata.create_all(engine, tables=[*EXECUTION_TABLES, SessionMessage.__table__])
    scope = dict(tenant_id="t", workspace_id="w", project_id="p", session_id="s")
    now = datetime.now(UTC)
    old = now - timedelta(days=5)
    with Session(engine) as db:
        db.add(SessionProjection(**scope, next_sequence=98))
        db.add(Run(**scope, id="run_old", created_at=old, status="completed"))
        db.add(
            Run(
                **scope,
                id="run_new",
                created_at=now,
                status="cancelled",
                total_tokens=50,
                retry_count=1,
                summary={
                    "statusLog": [
                        {"to": "running", "evidence": {"sequence": 1}},
                        {"to": "retrying", "evidence": {"sequence": 2}},
                        {"to": "cancelled", "evidence": {"eventId": "e3", "sequence": 3}},
                    ],
                    "refusedProjections": [{"eventId": "e3"}],
                    "existing": "keep",
                },
            )
        )
        db.add(RunAttempt(**scope, run_id="run_new", attempt_no=1, status="cancelled"))
        for i in range(27):
            for parent, created in (("run_old", old), ("run_new", now)):
                db.add(
                    Run(
                        **scope,
                        id=f"{parent}::{i}",
                        parent_run_id=parent,
                        node_type="analysis",
                        status="completed",
                        created_at=created,
                        started_at=old,
                    )
                )
        db.add(
            Run(
                **scope,
                id="run_new::real",
                parent_run_id="run_new",
                created_at=now,
                started_at=now,
                status="completed",
            )
        )
        db.add(
            SessionMessage(
                session_id="s",
                sequence=1,
                role="assistant",
                content="legitimate",
                run_id="run_new::26",
            )
        )
        for n, kind, when, run_id, payload in [
            (1, "run.started", now, "run_new", {}),
            (2, "run.retrying", old, "run_new", {}),
            (3, "run.cancelled", old, "run_new", {"submissionId": "unattended-run_old"}),
            (4, "usage.updated", old, "run_new", {"totalTokens": 42}),
            (5, "usage.updated", now, "run_new", {"totalTokens": 8}),
            (6, "run.started", old, "run_new::1", {}),
            (7, "run.completed", old, "run_old::1", {}),
        ]:
            db.add(
                ExecutionEvent(
                    **scope,
                    id=f"e{n}",
                    run_id=run_id,
                    sequence=n,
                    kind=kind,
                    occurred_at=when,
                    file_identity="f:ac",
                    byte_offset=n,
                    origin="raw_transcript",
                    payload=payload,
                    visibility="standard",
                    adapter_version="1",
                )
            )
        db.commit()
    engine.dispose()
    return file


def test_repairs_only_confirmed_duplicates_with_backup_and_no_sequence_reuse(damaged, tmp_path):
    before = damaged.read_bytes()
    plan = repair(damaged, "s", "run_new")
    assert not plan["applied"] and damaged.read_bytes() == before
    assert len(plan["duplicateChildren"]) == 26
    assert plan["childrenNeedingReview"] == ["run_new::26"]
    assert plan["oldRootEvents"] == 3 and plan["removedStatusEntries"] == 2
    backup = tmp_path / "before.sqlite"
    assert repair(damaged, "s", "run_new", apply=True, backup=backup)["applied"]
    with closing(sqlite3.connect(backup)) as original:
        assert original.execute("SELECT COUNT(*) FROM execution_events").fetchone() == (7,)
    with closing(sqlite3.connect(damaged)) as db:
        status, summary, tokens, retry = db.execute(
            "SELECT status,summary,total_tokens,retry_count FROM runs WHERE id='run_new'"
        ).fetchone()
        assert (status, tokens, retry) == ("stale_unknown", 8, 0)
        summary = json.loads(summary)
        assert summary["existing"] == "keep" and len(summary["statusLog"]) == 1
        assert not summary["refusedProjections"]
        assert db.execute("SELECT status FROM run_attempts").fetchone() == ("stale_unknown",)
        assert db.execute("SELECT next_sequence FROM sessions").fetchone() == (98,)
        assert sorted(x[0] for x in db.execute("SELECT sequence FROM execution_events")) == [
            1,
            5,
            7,
        ]
        assert db.execute("SELECT COUNT(*) FROM runs WHERE parent_run_id='run_old'").fetchone() == (
            27,
        )
        assert db.execute("SELECT COUNT(*) FROM runs WHERE parent_run_id='run_new'").fetchone() == (
            2,
        )
    assert not repair(damaged, "s", "run_new", apply=True, backup=backup)["applied"]


def test_cannot_clobber_backup_or_rewrite_a_real_cancellation(damaged, tmp_path):
    with pytest.raises(ValueError):
        repair(damaged, "s", "run_new", apply=True)
    with pytest.raises(ValueError):
        repair(damaged, "another-session", "run_new")
    with pytest.raises(FileExistsError):
        repair(damaged, "s", "run_new", apply=True, backup=damaged)
    with closing(sqlite3.connect(damaged)) as db:
        db.execute(
            "UPDATE execution_events SET payload=? WHERE id='e3'",
            (json.dumps({"submissionId": "turn-run_new"}),),
        )
        db.commit()
    report = repair(damaged, "s", "run_new", apply=True, backup=tmp_path / "backup.db")
    assert report["statusAfter"] == "cancelled" and not report["oldRootEvents"]
