"""Aggregate opt-in counts. Local imports use only Python 3.10+'s standard library.

Run python feedback.py --help. The optional write-only HTTP receiver requires
FastAPI/uvicorn and is intended for a restricted team gateway on the same host.
"""

import argparse
import datetime as dt
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

LIMIT = 32 * 1024
SYSTEMS = {"macOS", "Windows", "Linux", "Other"}
STAGES = {"chat", "artifact", "login", "update", "diagnostics", "summary", "frontend"}
REPORTED_STAGES = {
    "startup",
    "backend",
    "webview",
    "login",
    "diagnostics",
    "update",
    "other",
    "message",
    "artifact",
}
REPORTED_CODES = {
    "reported",
    "no_port",
    "config_failed",
    "launch_failed",
    "startup_exit",
    "startup_timeout",
    "backend_exit",
    "webview_failed",
}
RESULT = re.compile(
    r"ok|network|client_timeout|invalid_zip|save_failed|stream_closed|stream_error|uncaught|unhandled|http_[45][0-9]{2}"
    r"|diagnostics_(?:deadline|storage_full|storage_denied|temp_unavailable|worker_failed|input_limit"
    r"|cleanup_unconfirmed|interrupted_for_restart|output_invalid|completion_missing|completion_invalid|client_disconnected)"
)
VERSION = re.compile(r"unknown|[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}(?:-(?:alpha|beta|rc)\.?[0-9]{0,4})?")


def require(ok: bool) -> None:
    if not ok:
        raise ValueError("Invalid or unsupported report")


def parse(data: bytes, *, network: bool = False) -> list[tuple]:
    require(len(data) <= LIMIT)
    doc = json.loads(data.decode("utf-8-sig"))
    require(isinstance(doc, dict))
    manual = doc.get("schema") == "sciencemate.feedback.v1"
    if manual:
        require(not network)
        if doc.get("statistics_consent") is not True:
            return []
        sample = doc.get("report_id")
        entries = [{"stage": doc.get("stage"), "code": doc.get("code"), "count": 1}]
        require(isinstance(doc.get("created_at"), str))
        day = doc["created_at"][:10]
    else:
        require(doc.get("schema") == "sciencemate.metrics.v1")
        require(set(doc) == {"schema", "sample_id", "day", "version", "os", "counts"})
        sample, day, entries = doc["sample_id"], doc["day"], doc["counts"]
    require(isinstance(day, str) and dt.date.fromisoformat(day).isoformat() == day)
    require(isinstance(sample, str) and re.fullmatch("[0-9a-f]{32}", sample) is not None)
    require(isinstance(doc.get("version"), str) and VERSION.fullmatch(doc["version"]) is not None)
    require(isinstance(doc.get("os"), str) and doc["os"] in SYSTEMS)
    require(isinstance(entries, list) and 1 <= len(entries) <= 128)
    # Never store free text, IDs from the product, notes, files or request headers.
    key = hashlib.sha256(sample.encode("ascii")).hexdigest()
    rows = []
    for entry in entries:
        require(isinstance(entry, dict) and set(entry) == {"stage", "code", "count"})
        stage, code, count = entry["stage"], entry["code"], entry["count"]
        require(isinstance(stage, str) and isinstance(code, str))
        require(type(count) is int and 1 <= count <= 1_000_000)
        if manual:
            require(stage in REPORTED_STAGES)
            if stage == "diagnostics" and code != "reported":
                require(code != "ok" and RESULT.fullmatch(code) is not None)
            else:
                require(code in REPORTED_CODES)
        else:
            require(stage in STAGES and RESULT.fullmatch(code) is not None)
        rows.append(
            (
                "reports" if manual else "counts",
                key,
                day,
                doc["version"],
                doc["os"],
                stage,
                code,
                count,
            )
        )
    return rows


def database(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=5)
    db.execute("""CREATE TABLE IF NOT EXISTS observations (
        source TEXT, sample TEXT, day TEXT, version TEXT, os TEXT, stage TEXT, code TEXT, n INTEGER,
        PRIMARY KEY(source, sample, stage, code))""")
    return db


def save(db: sqlite3.Connection, rows: list[tuple]) -> None:
    # Snapshots are cumulative. A retry, older snapshot or manual import of an
    # uploaded snapshot must not add a second copy of the same operations.
    with db:
        db.executemany(
            """INSERT INTO observations VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(source,sample,stage,code) DO UPDATE SET n=max(observations.n,excluded.n)""",
            rows,
        )


def summary(db: sqlite3.Connection) -> list[dict]:
    cursor = db.execute("""
        WITH groups AS (
            SELECT source,version,os,stage, count(distinct sample) AS samples,
                   sum(n) AS attempts, sum(CASE WHEN code!='ok' THEN n ELSE 0 END) AS failures
            FROM observations GROUP BY source,version,os,stage
        )
        SELECT source, version, os, stage, code, sum(n) AS events,
               count(distinct sample) AS samples_with_code, samples,
               CASE WHEN source='counts' AND stage!='frontend' THEN attempts END AS attempts,
               CASE WHEN source='counts' AND stage!='frontend'
                    THEN round(100.0*failures/attempts,2) END AS failure_pct
        FROM observations JOIN groups USING (source,version,os,stage)
        GROUP BY source,version,os,stage,code ORDER BY source, events DESC,version,os,stage,code
    """)
    columns = [d[0] for d in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def ingest(path: Path, data: bytes) -> None:
    rows = parse(data, network=True)
    with closing(database(path)) as db:
        save(db, rows)


def receiver(path: Path):
    # Keep FastAPI optional for colleagues who only need local import.
    from fastapi import FastAPI, HTTPException, Request, Response
    from fastapi.middleware.cors import CORSMiddleware
    from starlette.concurrency import run_in_threadpool

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"http://(?:127\.0\.0\.1|localhost):[0-9]{1,5}",
        allow_methods=["POST"],
        allow_headers=["Content-Type"],
    )

    @app.post("/v1/counts")
    async def receive(request: Request) -> Response:
        if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
            raise HTTPException(415)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > LIMIT:
                raise HTTPException(413)
            data.extend(chunk)
        try:
            await run_in_threadpool(ingest, path, bytes(data))
        except (ValueError, RecursionError):
            raise HTTPException(400) from None
        except sqlite3.Error:
            raise HTTPException(503) from None
        return Response(status_code=204)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("feedback.sqlite3"))
    parser.add_argument(
        "--serve", type=int, metavar="PORT", help="Listen on 127.0.0.1 for counts only"
    )
    parser.add_argument(
        "inputs",
        type=Path,
        nargs="*",
        help="JSON reports or directories to import before summarising",
    )
    args = parser.parse_args()
    if args.serve is not None:
        import uvicorn

        uvicorn.run(
            receiver(args.db),
            host="127.0.0.1",
            port=args.serve,
            access_log=False,
            limit_concurrency=16,
            timeout_keep_alive=5,
        )
        return
    imported = skipped = invalid = 0
    with closing(database(args.db)) as db:
        for item in args.inputs:
            for file in sorted(item.glob("*.json")) if item.is_dir() else [item]:
                try:
                    if file.is_symlink() or not file.is_file():
                        raise ValueError
                    with file.open("rb") as stream:
                        rows = parse(stream.read(LIMIT + 1))
                    if rows:
                        save(db, rows)
                        imported += 1
                    else:
                        skipped += 1
                except (ValueError, OSError, RecursionError):
                    invalid += 1
        print(
            f"Read {imported}, no consent {skipped}, invalid {invalid}. Counts are deduplicated.",
            file=sys.stderr,
        )
        print(json.dumps(summary(db), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
