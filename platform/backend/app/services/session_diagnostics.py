"""会话诊断导出。摘要仅含有限的状态、标识、环境告警码和时间线。

详细包额外收调度器和各子 run 的指定记录、与本会话关联的后端日志和环境信息。
不遍历 scratch、外置大附件、快照或缓存。个人版只在权限告警时附权限记录。
只有能操作这个会话的人能下载。内容和文件名经过密钥过滤，详细包仍可能含
完整对话、工具输入输出和路径，需要分享者先检查。
"""
from __future__ import annotations

import io
import json
import os
import platform
import re
import stat
import sys
import tempfile
import zipfile
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.diagnostics_progress import Progress

#: 日志目录在数据根下的名字。壳（`platform/desktop/*`）把后端输出接到这里。
LOGS_DIRNAME = "logs"
BACKEND_LOG_NAME = "backend.log"
#: 环境报告在包里的文件名（logs/ 下）。
ENVIRONMENT_FILENAME = "environment.json"

#: 单个文件进包的上限。超过的文本日志留尾巴（出事的地方通常在最后），别的跳过。
FILE_CAP_BYTES = 64 * 1024 * 1024
#: 整包（未压缩）的上限。到顶就停，剩下的记进 manifest 的 skipped。
TOTAL_CAP_BYTES = 512 * 1024 * 1024
#: 后端日志截出来的那一段最多多大（留最新的）。
BACKEND_LOG_CAP_BYTES = 32 * 1024 * 1024
#: 后端日志最多往回扫多少字节。一台开了几个月的机器，日志可以很大。
BACKEND_LOG_SCAN_BYTES = 256 * 1024 * 1024
#: 日志目录里别的日志各收多少尾巴。
OTHER_LOG_TAIL_BYTES = 4 * 1024 * 1024
#: 时间窗往会话创建时刻之前多留一点：建会话那一刻前后的启动日志也有用。
LOG_WINDOW_LEAD = timedelta(minutes=10)

#: 超过上限时可以只留尾巴的文件：按行写的日志，截掉开头仍然每一行都读得懂。
_TAIL_READABLE_SUFFIXES = frozenset({".jsonl", ".log", ".txt"})

REDACTED = b"[REDACTED]"
#: 结构化日志每条记录的开头（`app.core.logging.StructuredFormatter`，本地时间）。
_LOG_TIMESTAMP = re.compile(rb"^timestamp=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


class Redactor:
    """把密钥从字节里抹掉：先按库里的原值，再按后端统一的「什么算密钥」。

    按原值抹是必须的：不长成 `sk-…` 的 key（各家形状不一）只有原值认得出。统一判断
    （``app.services.redaction.scrub_secrets_in_text``）管其余的 —— 口令、令牌、连接串、
    私钥，以及名字像密钥的 JSON 字段（运行目录里的 ``spawn_token`` 就是这么抹掉的）。
    二进制也过：按 ``surrogateescape`` 解码再编码，不是 UTF-8 的字节原样往返。
    """

    def __init__(self, secrets: Iterable[str]) -> None:
        # 哪些值算密钥：和 worker、会话同一条规则（`shared.lib.secret_values`，#1228）——
        # 太短的不算（`none`、`test`、一个字母会把正文抹花），长的先替。这里按字节替，所以编码一次。
        from app.services.harness_imports import harness_module

        self._rule = harness_module("shared.lib.secret_values")
        self._values = self._rule.secret_values(secrets)

    def __call__(
        self, data: bytes, progress: Callable[[float], None] | None = None,
    ) -> tuple[bytes, int]:
        from app.services.redaction import scrub_secrets_in_text

        text, hits = scrub_secrets_in_text(
            data.decode("utf-8", errors="surrogateescape"),
            known_secrets=self._values, progress=progress,
        )
        if hits:
            data = text.encode("utf-8", errors="surrogateescape")
        return data, hits


async def known_secret_values(db: AsyncSession) -> list[str]:
    """这台后端握着的每一个模型凭据的原值 —— 抹的时候按值抹，新加的后端自动在列。"""
    from app.models.model_backend import ModelBackendConfig
    from app.services.model_backends import resolved_api_key

    values: list[str] = []
    for config in (await db.execute(select(ModelBackendConfig))).scalars().all():
        try:
            value = resolved_api_key(config)
        except Exception:  # 解不开的 key（换过加密钥匙）不影响打包
            continue
        if value:
            values.append(value)
    return values


def _code(value: object) -> str | None:
    """Only display single bounded identifiers, never free-form errors or paths."""
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,127}", value)
        else None
    )


def _read_error(exc: OSError) -> str:
    # str(exc) usually contains the full path including the user's login name.
    return f"读不到：{type(exc).__name__} (errno={exc.errno})"


async def recent_activity(db: AsyncSession, session) -> dict:
    """Bounded index of what the server saw, even if a worker never wrote a file.

    Never load event payloads, prompts or whole run summaries for this index.
    Sequence numbers are shared with chat messages, so gaps are expected.
    """
    from app.models.execution import ExecutionEvent, Run, SessionMessage

    def scope(model):
        return (
            model.tenant_id == session.tenant_id,
            model.workspace_id == session.workspace_id,
            model.project_id == session.project_id,
            model.session_id == session.session_id,
        )

    async def newest(statement, limit: int) -> dict:
        rows = (await db.execute(statement.limit(limit + 1))).mappings().all()
        items = [
            {key: _code(value) if isinstance(value, str) else value for key, value in row.items()}
            for row in reversed(rows[:limit])
        ]
        return {"items": items, "has_older": len(rows) > limit}

    runs = select(
        Run.id, Run.parent_run_id, Run.node_type, Run.status, Run.retry_count,
        Run.created_at, Run.started_at, Run.updated_at, Run.ended_at,
        func.substr(Run.summary["failure"]["code"].as_string(), 1, 96).label("failure_code"),
    ).where(*scope(Run)).order_by(Run.created_at.desc(), Run.id.desc())
    events = (
        select(
            ExecutionEvent.sequence,
            ExecutionEvent.occurred_at,
            ExecutionEvent.ingested_at,
            ExecutionEvent.run_id,
            ExecutionEvent.attempt_no,
            ExecutionEvent.kind,
            ExecutionEvent.origin,
        )
        .where(*scope(ExecutionEvent))
        .order_by(ExecutionEvent.sequence.desc())
    )
    # SessionMessage references the authorized session's globally unique PK.
    # Include only headers, to distinguish missing input from a failed reply.
    messages = (
        select(
            SessionMessage.sequence,
            SessionMessage.created_at,
            SessionMessage.role,
            SessionMessage.run_id,
            SessionMessage.command_id,
        )
        .where(SessionMessage.session_id == session.session_id)
        .order_by(SessionMessage.sequence.desc())
    )
    return {
        "runs": await newest(runs, 20),
        "events": await newest(events, 100),
        "messages": await newest(messages, 20),
    }


@dataclass
class _Ledger:
    """manifest 里「收了什么、没收什么」的那两张表，和整包的体积账。"""

    included: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    total_bytes: int = 0
    redactions: int = 0


@dataclass(frozen=True)
class DiagnosticsBundle:
    path: Path
    filename: str
    manifest: dict


def _zip_time(moment: datetime) -> tuple[int, int, int, int, int, int]:
    local = moment.astimezone() if moment.tzinfo else moment
    if local.year < 1980:  # zip 的时间从 1980 年算起
        local = datetime(1980, 1, 1)
    if local.year > 2107:
        local = datetime(2107, 12, 31, 23, 59, 58)
    return (local.year, local.month, local.day, local.hour, local.minute, local.second)


def _add(
    archive: zipfile.ZipFile,
    ledger: _Ledger,
    redact: Redactor,
    arcname: str,
    data: bytes,
    *,
    original_bytes: int,
    modified: datetime,
    note: str | None = None,
    progress: Progress | None = None,
) -> bool:
    """放进包里并记账。整包到了上限就不放、记进 skipped，返回 False。

    上限只在这里判：运行记录和日志都经这一处，谁都不会绕过它（日志曾经不计入）。
    """
    if ledger.total_bytes + len(data) > TOTAL_CAP_BYTES:
        ledger.skipped.append(
            {"path": arcname, "reason": "整包到了上限", "bytes": original_bytes})
        return False
    # ZIP member names are visible separately from the redacted manifest.
    try:
        name_bytes = arcname.encode("utf-8")
    except UnicodeEncodeError:
        ledger.skipped.append({"path": "[UNENCODABLE]", "reason": "文件名无法编码为 UTF-8"})
        return False
    if redact(name_bytes)[1]:
        ledger.skipped.append({"path": "[REDACTED]", "reason": "文件名含敏感信息"})
        return False
    if progress:
        progress.redacting(0)
    data, hits = redact(data, progress.redacting if progress else None)
    if progress:
        progress.compressing()
    info = zipfile.ZipInfo(arcname, date_time=_zip_time(modified))
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)
    ledger.total_bytes += len(data)
    ledger.redactions += hits
    entry: dict = {"path": arcname, "bytes": len(data), "original_bytes": original_bytes}
    if note:
        entry["note"] = note
    if hits:
        entry["redactions"] = hits
    ledger.included.append(entry)
    return True


def _read_tail(path: Path, size: int, cap: int) -> bytes:
    """最后 `cap` 字节，从下一个完整行开始。"""
    with path.open("rb") as handle:
        handle.seek(max(0, size - cap))
        data = handle.read(cap)
    if size > cap:
        newline = data.find(b"\n")
        if 0 <= newline < len(data) - 1:
            data = data[newline + 1:]
    return data


def _run_files(runs_root: Path) -> tuple[list[Path], list[tuple[Path, OSError]]]:
    """Only known evidence files at the root or directly inside each run."""
    allowed = {"events.jsonl", "transcript.jsonl", "activity.json", "execution.json"}
    found: list[Path] = []
    unreadable: list[tuple[Path, OSError]] = []

    def _note(exc: OSError) -> None:
        # `os.walk` 默认把进不去的目录静默跳过 —— 于是「读不到」和「本来就没有」在包里
        # 长得一样（lujy 10-15 的包：runs/ 零文件、skipped 空）。记下来，让 manifest 说话。
        unreadable.append((Path(exc.filename or runs_root), exc))

    for directory, subdirectories, names in os.walk(runs_root, followlinks=False, onerror=_note):
        here = Path(directory)
        if here == runs_root:
            subdirectories[:] = sorted(
                name for name in subdirectories
                if not name.startswith(".") and name not in {"scratch", "event_blobs", "cache"}
            )
        else:
            subdirectories.clear()
        found.extend(here / name for name in names if name in allowed)

    return sorted(
        found, key=lambda path: (not path.parent.name.startswith("orchestrator__"), path)
    ), unreadable


_RUNTIME_METADATA = frozenset({
    "transcript_path", "state_dir", "runtime_root", "workspace_dir", "project_root",
    "runtime_identity", "durable_sink", "conversation_path", "pause_pending_path",
    "system_prompt", "reasoning_content", "base_url",
})


def _trim_record(line: bytes, *, session_id: str, activity: bool = False) -> bytes:
    """Keep the event and its measurements, not the entire injected model context."""
    def omitted(reason: str) -> bytes:
        return json.dumps({"diagnostics_omitted": reason, "bytes": len(line)}).encode() + b"\n"

    # Never expand an unbounded JSON value in the collector. The event store
    # normally externalizes large values, but older transcripts may not.
    if len(line) > 2 * 1024 * 1024:
        return omitted("record_too_large")
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        # Older runs also contain plain-text trace lines. Keep them subject
        # to the same secret scrubber, but never pass through broken objects.
        if activity or line.lstrip().startswith((b"{", b"[")):
            return omitted("invalid_json")
        return line
    if not isinstance(row, dict):
        return omitted("unexpected_record")
    changed = False
    for item in (row, row.get("event"), row.get("data")):
        if not isinstance(item, dict):
            continue
        if item.get("session_id") and item["session_id"] != session_id:
            return omitted("different_session")
        if not _RUNTIME_METADATA.isdisjoint(item):
            for key in _RUNTIME_METADATA.intersection(item):
                del item[key]
            changed = True
        binding = item.get("model_binding")
        if isinstance(binding, dict) and "base_url" in binding:
            del binding["base_url"]
            changed = True
        kind = item.get("event")
        if kind == "loop_seed":
            # Each turn repeats all history. Keep only the current user text
            # in the original transcript, not again in its transport wrapper.
            messages = item.pop("messages", None)
            if item is row and isinstance(messages, list) and messages:
                last = messages[-1]
                if (isinstance(last, dict) and last.get("role") == "user"
                        and isinstance(last.get("content"), str)):
                    item["messages"] = [{"role": "user", "content": last["content"]}]
            changed = True
        elif kind == "hook_injection":
            for key in ("messages", "contents", "previews"):
                item.pop(key, None)
            changed = True
    if activity:
        row.pop("command", None)
        row.pop("app_binding", None)
        changed = True
    if not changed:
        return line
    try:
        return json.dumps(row, ensure_ascii=False).encode() + b"\n"
    except (ValueError, RecursionError):
        return omitted("invalid_record")


def _read_jsonl(
    path: Path, size: int, session_id: str, remaining: int, progress: Progress | None = None,
) -> tuple[bytes | None, int]:
    """Read the original file window only, even if a running session appends data."""
    limit = min(size, FILE_CAP_BYTES)
    filtered = io.BytesIO()
    with path.open("rb") as handle:
        handle.seek(size - limit)
        line = handle.readline(limit)
        if size > limit and len(line) < limit and line.endswith(b"\n"):
            # As in _read_tail, skip the first partial line when another follows.
            limit -= len(line)
            line = handle.readline(limit)
        left = limit
        next_report = limit - 512 * 1024
        while line:
            filtered.write(_trim_record(line, session_id=session_id))
            # Even a very large tail may shrink enough to fit after removing
            # injected context. Once the retained prefix is too big, stop I/O.
            if filtered.tell() > remaining:
                return None, limit
            left -= len(line)
            if left <= next_report and progress:
                progress.reading(1 - left / limit)
                next_report = left - 512 * 1024
            line = handle.readline(left)
    return filtered.getvalue(), limit - left


def _collect_runs(
    archive: zipfile.ZipFile, ledger: _Ledger, redact: Redactor, runs_root: Path | None,
    *, session_id: str, progress: Progress | None, logs_dir: Path,
) -> None:
    if runs_root is None or runs_root.is_symlink() or not runs_root.is_dir():
        if progress:
            progress.plan([], FILE_CAP_BYTES, logs_dir / BACKEND_LOG_NAME,
                          BACKEND_LOG_SCAN_BYTES)
        ledger.skipped.append({"path": "runs/", "reason": "这个会话在这台机器上没有运行记录目录"})
        return
    files, unreadable = _run_files(runs_root)
    for directory, exc in unreadable:
        try:
            relative = directory.relative_to(runs_root).as_posix()
        except ValueError:
            relative = "[unknown]"
        ledger.skipped.append(
            {"path": f"runs/{relative}".rstrip("/") + "/", "reason": _read_error(exc)}
        )
    if not files and not unreadable:
        # Absence of files alone does not prove that no run was ever started.
        ledger.skipped.append(
            {"path": "runs/", "reason": "可收集的记录为空，没有任何 run 文件符合收集范围"}
        )
    if progress:
        progress.plan(files, FILE_CAP_BYTES, logs_dir / BACKEND_LOG_NAME,
                      BACKEND_LOG_SCAN_BYTES)
    for index, path in enumerate(files):
        if progress:
            progress.start_file(index)
        arcname = "runs/" + path.relative_to(runs_root).as_posix()
        try:
            info = os.lstat(path)
        except OSError as exc:
            ledger.skipped.append({"path": arcname, "reason": _read_error(exc)})
            continue
        if not stat.S_ISREG(info.st_mode):
            # 套接字（worker.sock）、符号链接这类不是记录，打不进包，也不该跟过去。
            ledger.skipped.append({"path": arcname, "reason": "不是普通文件"})
            continue
        size = info.st_size
        note = None
        remaining = TOTAL_CAP_BYTES - ledger.total_bytes
        if size > FILE_CAP_BYTES and path.suffix not in _TAIL_READABLE_SUFFIXES:
            ledger.skipped.append({"path": arcname, "reason": "超过单文件上限", "bytes": size})
            continue
        data = None
        try:
            if size <= remaining or (size > FILE_CAP_BYTES and remaining > 0):
                if path.suffix == ".jsonl":
                    data, retained = _read_jsonl(path, size, session_id, remaining, progress)
                    if size > FILE_CAP_BYTES:
                        note = f"只留了最后 {retained} 字节"
                elif size > FILE_CAP_BYTES:
                    data = _read_tail(path, size, FILE_CAP_BYTES)
                    note = f"只留了最后 {len(data)} 字节"
                else:
                    with path.open("rb") as handle:
                        data = handle.read(size)
        except OSError as exc:
            ledger.skipped.append({"path": arcname, "reason": _read_error(exc)})
            continue
        if data is None:
            ledger.skipped.append({"path": arcname, "reason": "整包到了上限", "bytes": size})
            continue
        if path.name == "activity.json":
            data = _trim_record(data, session_id=session_id, activity=True)
        _add(
            archive, ledger, redact, arcname, data,
            original_bytes=size,
            modified=datetime.fromtimestamp(info.st_mtime),
            note=note, progress=progress,
        )


def slice_backend_log(
    path: Path,
    *,
    since_local: datetime,
    naming: tuple[str, ...] | None,
    cap_bytes: int = BACKEND_LOG_CAP_BYTES,
    scan_bytes: int = BACKEND_LOG_SCAN_BYTES,
    progress: Progress | None = None,
) -> tuple[bytes, dict]:
    """从后端日志里截出 `since_local` 之后的记录。

    一条记录 = 带 `timestamp=` 的那一行 + 它后面不带时间戳的续行（traceback、
    uvicorn 自己打的行）。续行跟着它前面那条走，时间窗和点名都按整条判。
    `naming` 给了就只留提到其中任何一个的记录（两种部署都用）。
    """
    size = path.stat().st_size
    start = max(0, size - scan_bytes)
    kept: deque[bytes] = deque()
    kept_bytes = 0
    dropped_for_cap = 0
    records_in_window = 0
    named = None
    if naming:
        identifiers = b"|".join(re.escape(name.encode()) for name in naming)
        named = re.compile(rb"(?<![a-zA-Z0-9_-])(?:" + identifiers + rb")(?![a-zA-Z0-9_-])")

    session_route = re.compile(rb"(?:/sessions/|\bsession_id=)([a-zA-Z0-9_-]+)")
    target = naming[0].encode() if naming else None
    single_id = target if naming and len(naming) == 1 else None

    def settle(record: list[bytes] | None) -> None:
        nonlocal kept_bytes, dropped_for_cap, records_in_window
        if not record:
            return
        text = b"".join(record)
        if target and any(match[1] != target for match in session_route.finditer(text)):
            return
        records_in_window += 1
        if len(text) > cap_bytes:
            # 一条记录自己就比上限大（巨大的 traceback / 一整段请求体）：留它的尾巴。
            text = text[-cap_bytes:]
        kept.append(text)
        kept_bytes += len(text)
        while kept_bytes > cap_bytes and len(kept) > 1:
            kept_bytes -= len(kept.popleft())
            dropped_for_cap += 1

    record: list[bytes] | None = None
    with path.open("rb") as handle:
        handle.seek(start)
        if start:
            handle.readline()  # 从中间开始读，第一行多半是半截
        scanned = 0
        next_report = 1024 * 1024
        for line in handle:
            if progress:
                scanned += len(line)
                if scanned >= next_report:
                    progress.scanning_logs(min(1, scanned / max(1, size - start)))
                    next_report = scanned + 1024 * 1024
            match = _LOG_TIMESTAMP.match(line)
            if match:
                settle(record)
                record = None
                # Most headers belong to other sessions. Discard those before
                # parsing dates or retaining their traceback continuations.
                if named is not None:
                    if single_id is not None and single_id not in line:
                        continue
                    if not named.search(line):
                        continue
                try:
                    moment = datetime.fromisoformat(match.group(1).decode())
                except ValueError:
                    moment = since_local
                if moment >= since_local:
                    record = [line]
            elif record is not None:
                record.append(line)
    settle(record)
    facts = {
        "window_start_local": since_local.isoformat(sep=" ", timespec="seconds"),
        "records": records_in_window,
        "dropped_oldest_for_size": dropped_for_cap,
        "scanned_from_byte": start,
        "file_bytes": size,
        "filter": "records naming this session" if naming else "all records in window",
    }
    return b"".join(kept), facts


def _collect_logs(
    archive: zipfile.ZipFile,
    ledger: _Ledger,
    redact: Redactor,
    logs_dir: Path,
    *,
    since_local: datetime,
    naming: tuple[str, ...],
    include_permissions: bool,
    progress: Progress | None,
) -> dict:
    facts: dict = {}
    if logs_dir.is_symlink():
        ledger.skipped.append({"path": "logs/", "reason": "不读取链接目录"})
        return facts
    backend_log = logs_dir / BACKEND_LOG_NAME
    try:
        info = backend_log.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Not a regular file")
        modified = datetime.fromtimestamp(info.st_mtime)
        if progress:
            progress.scanning_logs(0)
        data, slice_facts = slice_backend_log(
            backend_log, since_local=since_local, naming=naming, progress=progress,
        )
        if progress:
            progress.scanning_logs(1)
    except FileNotFoundError:
        ledger.skipped.append({
            "path": f"logs/{BACKEND_LOG_NAME}",
            "reason": "这台机器的数据根里没有后端日志（组织服务器的日志通常在系统日志里）",
        })
    except OSError as exc:
        ledger.skipped.append({"path": f"logs/{BACKEND_LOG_NAME}", "reason": _read_error(exc)})
    else:
        facts[BACKEND_LOG_NAME] = slice_facts
        if data:
            _add(
                archive, ledger, redact, f"logs/{BACKEND_LOG_NAME}", data,
                original_bytes=slice_facts["file_bytes"], modified=modified,
                note="仅收录关联到本会话的日志",
            )
        else:
            ledger.skipped.append(
                {"path": f"logs/{BACKEND_LOG_NAME}", "reason": "没有匹配本会话的记录"}
            )
    if not include_permissions:
        return facts
    for name in ("permissions.jsonl", "permissions-snapshot.json"):
        path = logs_dir / name
        if not path.is_file():
            continue
        arcname = f"logs/{path.name}"
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                continue
            data = _read_tail(path, info.st_size, OTHER_LOG_TAIL_BYTES)
        except OSError as exc:
            ledger.skipped.append({"path": arcname, "reason": _read_error(exc)})
            continue
        _add(
            archive, ledger, redact, arcname, data,
            original_bytes=info.st_size,
            modified=datetime.fromtimestamp(info.st_mtime),
            note=None if len(data) == info.st_size else f"只留了最后 {len(data)} 字节",
        )
    return facts


def _as_utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _overview(manifest: dict) -> str:
    timeline = manifest["timeline"]
    app = manifest["app"]
    lines = [
        f"版本 / Version  {app['version'] or '—'}  ·  {app['profile']}  ·  {app['os']}",
        f"生成时间 / Generated  {manifest['generated_at']}",
        f"会话 / Session  {manifest['session']['id']}",
        f"导出请求 / Export request  {manifest['request_id'] or '—'}",
    ]
    if timeline.get("unavailable"):
        lines.append("无法读取运行时间线 / Timeline unavailable")
    else:
        runs = timeline.get("runs", {}).get("items", [])
        events = timeline.get("events", {}).get("items", [])
        if runs:
            run = runs[-1]
            lines.append(f"最近启动 / Latest run  {run.get('id')}  ·  {run.get('node_type') or '—'}"
                         f"  ·  {run.get('status')}  ·  重试 / Retries {run.get('retry_count')}")
            failure = next(
                (r for r in reversed(runs) if r.get("failure_code") or r.get("status") == "failed"),
                None,
            )
            if failure:
                lines.append(f"最近失败的运行 / Failed run  "
                             f"{failure.get('id')}  ·  {failure.get('failure_code') or '—'}"
                             f"  ·  {failure.get('ended_at') or failure.get('updated_at') or '—'}")
        else:
            lines.append("未找到运行记录 / No recorded runs")
        if events:
            event = events[-1]
            lines.append(f"最后事件 / Last event  #{event.get('sequence')}  "
                         f"{event.get('kind') or '—'}"
                         f"  ·  {event.get('occurred_at')}")
        if any(timeline.get(key, {}).get("has_older") for key in ("runs", "events", "messages")):
            lines.append("只显示近期记录 / Earlier records omitted")
    environment = manifest["environment"]
    if environment.get("unavailable"):
        lines.append("未取得环境状态 / Environment unavailable")
    elif environment.get("warnings"):
        codes = [w["code"] for w in environment["warnings"] if w.get("code")]
        lines.append("环境告警 / Warnings  " + ", ".join(codes[:5]))
    if manifest["skipped"]:
        lines.append(f"未收集项 / Skipped  {len(manifest['skipped'])}  ·  详见 / See manifest.json")
    return "\n".join(lines) + "\n\n"


def _readme(manifest: dict) -> str:
    summary_only = manifest["scope"] == "summary"
    overview = _overview(manifest)
    feedback = (
        "\n反馈时请注明出错时间和时区、当时的操作、预期结果、实际现象和能否复现。请勿附上密码或密钥。\n"
        "When reporting an issue, include the time and time zone, action, expected "
        "and actual results, "
        "and whether it happens again. Omit passwords and credentials.\n"
    )
    if summary_only:
        return (
            "ScienceMate 会话诊断摘要 / Session diagnostics summary\n\n"
            f"{overview}"
            "请先看 manifest.json 的 timeline。"
            "它列出最近 20 次运行、100 条事件和 20 条消息的索引。\n"
            "has_older 表示还有更早记录。摘要含项目、会话和运行标识，请在分享前检查。\n"
            "未收集对话、工具输入输出、运行文件或机器日志。\n\n"
            "See timeline in manifest.json for the latest 20 runs, "
            "100 event headers and 20 message headers.\n"
            "has_older indicates earlier records. "
            "Check project, session and run IDs before sharing.\n"
            "No conversation, tool inputs or outputs, run files or machine logs are included.\n"
        ) + feedback
    return (
        "ScienceMate 会话诊断包\n"
        "======================\n\n"
        f"{overview}"
        "里面有什么：\n"
        "  manifest.json  版本、平台、近期运行和事件索引（timeline）、文件清单和缺失原因。\n"
        "  runs/          运行记录，可能含完整对话、工具调用和输出。\n"
        "  logs/          环境状态与本会话的后端日志。个人版有权限变更告警时另附权限记录。\n\n"
        "不附外置大附件、缓存或整机日志。重复的上下文已精简，diagnostics_omitted 标明跳过的记录。\n"
        "检测到的密钥已替换为 [REDACTED]。分享前请检查对话、研究内容、路径和日志。\n\n"
        "---\n\n"
        "ScienceMate session diagnostics\n\n"
        "Start with timeline, included and skipped in manifest.json. Detected secrets were\n"
        "replaced with [REDACTED]. Check conversations, research content, tool output, paths\n"
        "and logs before sharing. Large external event attachments are omitted.\n"
    ) + feedback


def _environment_summary(environment: dict) -> dict:
    """环境来源、能力位和警告摘要。原文在 logs/。"""
    if "unavailable" in environment:
        return {"unavailable": environment["unavailable"], "file": f"logs/{ENVIRONMENT_FILENAME}"}
    warnings = environment.get("warnings") if isinstance(environment.get("warnings"), list) else []
    return {
        "source": environment.get("source"),
        "capabilities": environment.get("capabilities"),
        "warnings": [
            {k: w.get(k) for k in ("code", "severity", "path")}
            for w in warnings if isinstance(w, dict)
        ],
        "escalated": environment.get("escalated"),
        "file": f"logs/{ENVIRONMENT_FILENAME}",
    }


def write_diagnostics_bundle(
    *,
    project_id: str,
    session_id: str,
    session_facts: dict,
    session_created_at: datetime | None,
    runs_root: Path | None,
    logs_dir: Path,
    secrets: Iterable[str],
    shared_log: bool,
    profile_label: str,
    app_version: str | None,
    destination_dir: Path | None = None,
    now: datetime | None = None,
    environment: dict | None = None,
    timeline: dict | None = None,
    request_id: str | None = None,
    summary_only: bool = False,
    progress: Progress | None = None,
) -> DiagnosticsBundle:
    """Write a redacted temporary ZIP; HTTP runs this inside its owned process."""
    generated = now or datetime.now(UTC)
    created = _as_utc(session_created_at) or generated
    since_local = created.astimezone().replace(tzinfo=None) - LOG_WINDOW_LEAD
    # A project can contain sessions belonging to different people.
    naming = (session_id,)
    redact = Redactor(secrets)
    ledger = _Ledger()

    stamp = generated.astimezone().strftime("%Y%m%d-%H%M%S")
    prefix = "session-diagnostics-summary" if summary_only else "session-diagnostics"
    filename = f"{prefix}-{session_id[:8]}-{stamp}.zip"
    handle = tempfile.NamedTemporaryFile(
        prefix="session-diagnostics-", suffix=".zip", delete=False,
        dir=str(destination_dir) if destination_dir else None,
    )
    path = Path(handle.name)
    try:
        with handle, zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            sources = {}
            if summary_only:
                environment_facts = _summary_environment(environment)
            else:
                _collect_runs(
                    archive, ledger, redact, runs_root, session_id=session_id,
                    progress=progress, logs_dir=logs_dir,
                )
                if environment is None:
                    environment = {"unavailable": "这次打包没有拿到环境报告"}
                environment = _detailed_environment(environment)
                sources["logs"] = _collect_logs(
                    archive,
                    ledger,
                    redact,
                    logs_dir,
                    since_local=since_local,
                    naming=naming, progress=progress,
                    include_permissions=not shared_log
                    and any(
                        w["code"] == "data_root_permissions_changed"
                        for w in environment.get("warnings", [])
                    ),
                )
                environment_bytes = json.dumps(
                    environment, ensure_ascii=False, indent=2, default=str
                ).encode()
                environment_facts = _environment_summary(environment)
                if not _add(
                    archive, ledger, redact, f"logs/{ENVIRONMENT_FILENAME}", environment_bytes,
                    original_bytes=len(environment_bytes), modified=generated,
                    note="会话环境告警与能力状态",
                ):
                    environment_facts.pop("file", None)
            if progress:
                progress.finalizing()
            manifest = {
                "format": 1,
                "scope": "summary" if summary_only else "detailed",
                "request_id": request_id,
                "generated_at": generated.isoformat(),
                "app": {
                    "version": app_version,
                    "profile": profile_label,
                    "platform": sys.platform,
                    "os": platform.platform(),
                    "python": platform.python_version(),
                },
                "session": {
                    "id": session_id,
                    "project_id": project_id,
                    **_summary_facts(session_facts),
                },
                "timeline": timeline if timeline is not None else {"unavailable": True},
                "environment": environment_facts,
                "sources": sources,
                "limits": {
                    "file_cap_bytes": FILE_CAP_BYTES,
                    "total_cap_bytes": TOTAL_CAP_BYTES,
                    "backend_log_cap_bytes": BACKEND_LOG_CAP_BYTES,
                },
                "redactions": ledger.redactions,
                "included": ledger.included,
                "skipped": ledger.skipped,
            }
            # 文件清单和人读的概览也必须经过脱敏。
            manifest_bytes, _ = redact(
                json.dumps(manifest, ensure_ascii=False, indent=2, default=str).encode()
            )
            archive.writestr(
                zipfile.ZipInfo("manifest.json", date_time=_zip_time(generated)), manifest_bytes,
                compress_type=zipfile.ZIP_DEFLATED,
            )
            archive.writestr(
                zipfile.ZipInfo("README.txt", date_time=_zip_time(generated)),
                redact(_readme(manifest).encode())[0],
                compress_type=zipfile.ZIP_DEFLATED,
            )
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return DiagnosticsBundle(path=path, filename=filename, manifest=manifest)


def session_runs_root(project_id: str, session_id: str) -> Path | None:
    """Resolve the same run directory used to start and ingest this session."""
    from app.services.project_repository import get_project_repository

    try:
        return get_project_repository().session_runtime_path(project_id, session_id)
    except Exception:  # 仓库还没初始化：这个会话在这里没有记录
        return None


def _summary_facts(facts: dict) -> dict:
    return {key: facts.get(key) for key in (
        "lifecycle_status", "created_at", "updated_at", "model_backend_id",
    )}


def _summary_environment(report: dict | None) -> dict:
    if report is None or "unavailable" in report:
        return {"unavailable": True}
    warnings = report.get("warnings")
    return {
        "source": _code(report.get("source")),
        "warnings": [
            {k: _code(item.get(k)) for k in ("code", "severity")} for item in warnings[:50]
            if isinstance(item, dict)
        ] if isinstance(warnings, list) else [],
    }


def _detailed_environment(report: dict | None) -> dict:
    if not report or "unavailable" in report:
        return {"unavailable": True}
    data = _summary_environment(report)
    warnings = report.get("warnings")
    if isinstance(warnings, list):
        originals = (w for w in warnings[:50] if isinstance(w, dict))
        for item, original in zip(data["warnings"], originals):
            for key in ("path", "changed_by_us", "errno", "winerror"):
                if isinstance(original.get(key), (str, bool, int)):
                    item[key] = original[key]
    capabilities = report.get("capabilities")
    if isinstance(capabilities, dict):
        data["capabilities"] = {
            k: v for k, v in capabilities.items() if _code(k) and isinstance(v, bool)
        }
    for key in ("repeated", "escalated"):
        if isinstance(report.get(key), int):
            data[key] = report[key]
    return data


def arguments_for_session(
    *,
    project_id: str,
    session_id: str,
    session_facts: dict,
    session_created_at: datetime | None,
    secrets: Iterable[str],
    environment: dict | None = None,
    timeline: dict | None = None,
    request_id: str | None = None,
    summary_only: bool = False,
) -> dict:
    """Resolve host configuration for the isolated collector; do not collect here."""
    from app.assembly import profile_name, the_backend_log_is_shared
    from app.config import the_data_root
    from app.version import installed_version

    try:
        version = installed_version()
    except Exception:  # 版本号读不到不该让人拿不到诊断包
        version = None
    return dict(
        project_id=project_id,
        session_id=session_id,
        session_facts=_summary_facts(session_facts),
        session_created_at=session_created_at,
        runs_root=None if summary_only else session_runs_root(project_id, session_id),
        logs_dir=the_data_root() / LOGS_DIRNAME,
        secrets=secrets,
        shared_log=the_backend_log_is_shared(),
        profile_label=profile_name(),
        app_version=version,
        environment=_summary_environment(environment)
        if summary_only
        else _detailed_environment(environment),
        timeline=timeline,
        request_id=request_id,
        summary_only=summary_only,
    )


def build_for_session(**kwargs) -> DiagnosticsBundle:
    """Synchronous library entry point; HTTP uses an independently owned process."""
    return write_diagnostics_bundle(**arguments_for_session(**kwargs))
