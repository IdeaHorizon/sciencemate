"""API reads preserve their response contracts during a real SQLite lock."""

import asyncio
from contextlib import closing
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event

from app.auth import get_current_user, implicit_local_user
from app.main import app


@pytest.fixture
def worker_database_url(tmp_path):
    # Exercise rollback journaling on a fresh database for each lock test.
    return f"sqlite+aiosqlite:///{tmp_path / 'rollback.sqlite'}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("url", "busy_key"), [
    ("/api/v1/runs", "message"),
    ("/api/v1/feed/folders", "detail"),
])
async def test_sqlite_reads_recover_after_a_short_or_sustained_lock(
    db_engine, monkeypatch, url, busy_key,
):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, implicit_local_user)
    with closing(sqlite3.connect(db_engine.url.database)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    @event.listens_for(db_engine.sync_engine, "checkout")
    def bounded_timeout(connection, *_):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout = 300")
        finally:
            cursor.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(url)).status_code == 200
        with closing(sqlite3.connect(db_engine.url.database)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            short_read = asyncio.create_task(client.get(url))
            await asyncio.sleep(0.05)
            writer.rollback()
            assert (await short_read).status_code == 200

            writer.execute("BEGIN EXCLUSIVE")
            blocked = await client.get(url, headers={"X-Interface-Language": "en"})
            assert blocked.status_code == 503
            assert blocked.headers["Retry-After"] == "1"
            assert blocked.json()[busy_key] == "The local database is busy. Try reading again shortly."
            if busy_key == "message":
                assert blocked.json()["code"] == "database_busy"
            writer.rollback()
            assert (await client.get(url)).status_code == 200
