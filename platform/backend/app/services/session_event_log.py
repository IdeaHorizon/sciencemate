"""worker 事件文件的**断点续读**（RFC 异步运行时 P0-3）。

## 为什么事件要落文件

事件原来只走 stdout 管道 —— 读者不在就等于没发生。后端重启/崩溃的窗口里
worker 照样在干活、照样在产生进度与转录事件，而这些事件全部蒸发；恢复之后
谁都说不清那段时间发生了什么（「事实不送达」PR#472 的同款形状）。

worker 侧 `platform_runtime.JsonlEmitter` 现在把每条事件先 append 进
`<session_state_root>/events.jsonl`，再往管道写。本模块是读的那一半：从一个
字节偏移接着读，把新事件交出去，并给出新的偏移。

## 两条必须守住的性质

1. **半行不消费**。worker 是活的写者，读者随时可能读到只写了一半的行。
   碰到不以 `\\n` 结尾的尾巴就**留在原地**，偏移停在它前面 —— 下一次读它
   已经完整了。把半行当成"坏记录"跳过，就是在正常写入时随机丢事件。
2. **偏移单调、不猜**。返回的偏移永远指向"已完整消费的最后一个换行之后"。
   调用方拿它当断点，重连不丢不重。

回放器只在完整前缀已提交后保存读取位置。事件源键仍负责幂等，不能用
实时事件的最大 offset 代替回放断点，前面可能有尚未写入的缺口。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVENT_BATCH_BYTES = 8 * 1024 * 1024


def names_another_run(request_id: object, run_id: str) -> bool:
    """Only turn/run_unattended RPCs encode a platform run. Answers use fresh UUIDs."""
    return (
        isinstance(request_id, str)
        and request_id.startswith(("turn-run_", "unattended-run_"))
        and request_id not in (f"turn-{run_id}", f"unattended-{run_id}")
    )


def emitted_since(value: object, created: datetime | None) -> bool:
    """Compare the worker envelope time with a run's creation time (legacy naive UTC)."""
    try:
        emitted_at = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return False
    if emitted_at.tzinfo is None:
        emitted_at = emitted_at.replace(tzinfo=UTC)
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return created is None or emitted_at >= created


@dataclass(frozen=True)
class EventBatch:
    """一次续读的结果。"""

    #: 完整读到的事件（坏行已跳过，见 `malformed`）。
    events: list[dict[str, Any]]
    #: 下次从这里接着读。永远指向最后一个完整换行之后。
    offset: int
    #: 跳过的坏行数（JSON 解析失败 / 不是对象）。是**见证**，不是故障：
    #: 一条坏行不该让整个恢复瘫掉，但也不能悄悄咽下去。
    malformed: int = 0
    #: 文件当前是否比给的起始偏移还短 —— 说明它被换过（新 worker 重建了
    #: 会话目录）。调用方据此决定是从头读还是判成新会话，本模块不替它猜。
    truncated: bool = False
    ends: list[int] = field(default_factory=list)  # absolute byte ends of parsed records


def read_events(path: Path, *, offset: int = 0, max_bytes: int = EVENT_BATCH_BYTES) -> EventBatch:
    """从 `offset` 续读 `path`。文件不存在 → 空批次，偏移原样返回。

    `max_bytes` 是单次读取上限：恢复一个跑了几小时的 session 时，事件文件
    可能很大，一次全读进内存会把后端顶爆。够不完的部分下次接着读 ——
    偏移是断点，多读几次没有副作用。
    """
    path = Path(path)
    if not path.is_file():
        return EventBatch(events=[], offset=offset)

    size = path.stat().st_size
    if size < offset:
        # 文件比断点还短：它被换过（不是"回退了"——append-only 的文件不会缩）。
        return EventBatch(events=[], offset=0, truncated=True)

    with path.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read(max(0, max_bytes))

    # 半行不消费：只吃到最后一个换行为止。
    cut = chunk.rfind(b"\n")
    if cut < 0:
        return EventBatch(events=[], offset=offset)
    complete, consumed = chunk[: cut + 1], cut + 1

    events: list[dict[str, Any]] = []
    malformed = 0
    ends: list[int] = []
    position = offset
    for raw in complete.split(b"\n"):
        position += len(raw) + 1
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(record, dict):
            malformed += 1
            continue
        events.append(record)
        ends.append(position)
    return EventBatch(events=events, offset=offset + consumed, malformed=malformed, ends=ends)


def registry_row(lock_path: Path) -> dict[str, Any]:
    """读 worker 的注册表行（`.chat.lock`）。读不到 → 空字典。

    字段（P0-1 起逐步加）：pid / acquired_at / state_root / spawn_token /
    code_version / protocol_version / events_path。**缺字段必须容忍** ——
    注册表是增量演进的，老 worker 写的记录只有前三个，而它可能正跑着一个
    几小时的研究，不能因为记录"不够新"就判它无效。
    """
    try:
        record = json.loads(Path(lock_path).read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def journal_cursor(path: Path, request_id: str, offset: int) -> dict | None:
    """Bind a consumed prefix to this RPC and file, including copy-truncate detection."""
    try:
        with path.open("rb") as source:
            stat = os.fstat(source.fileno())
            if not 0 < offset <= stat.st_size:
                return None
            digest = hashlib.sha256(source.read(min(4096, offset)))
            source.seek(max(0, offset - 4096))
            tail = source.read(min(4096, offset))
            if not tail.endswith(b"\n"):
                return None
            digest.update(tail)
            return {
                "request": request_id,
                "file": f"{stat.st_dev:x}:{stat.st_ino:x}",
                "offset": offset,
                "anchor": digest.hexdigest(),
            }
    except OSError:
        return None


def resume_offset(path: Path, request_id: str, saved: object) -> int:
    if not request_id or not isinstance(saved, dict) or saved.get("request") != request_id:
        return 0
    offset = saved.get("offset")
    if type(offset) is int and saved == journal_cursor(path, request_id, offset):
        return offset
    return 0


def reverse_control_events(path: Path):
    """Read complete RPC boundaries newest first without decoding transcript payloads."""
    with path.open("rb") as source:
        end = source.seek(0, os.SEEK_END)
        carry = b""
        incomplete = True
        while end:
            start = max(end - 256 * 1024, 0)
            source.seek(start)
            parts = source.read(end - start).split(b"\n")
            position = end + len(carry)
            parts[-1] += carry
            carry = parts[0] if start else b""
            if len(carry) > EVENT_BATCH_BYTES:
                raise ValueError("Worker journal line exceeds the protocol budget")
            for line in reversed(parts[1:] if start else parts):
                if incomplete:
                    incomplete = False
                elif any(key in line for key in (b'"started"', b'"result"', b'"error"')):
                    try:
                        event = json.loads(line)
                    except ValueError:
                        event = None
                    if isinstance(event, dict) and event.get("type") in {
                        "started",
                        "result",
                        "error",
                    }:
                        yield position + 1, event
                position -= len(line) + 1
            end = start


def previous_turn_end(path: Path, request_id: str, created: datetime | None) -> int:
    """For legacy unrotated logs, seek behind the current serial conversation.

    Inner unattended operations emit multiple 'started' records with the same
    RPC. Only a different turn's terminal before this run is a safe boundary.
    """
    if not request_id or not created or path.stat().st_size <= EVENT_BATCH_BYTES:
        return 0
    for end, event in reverse_control_events(path):
        if event["type"] != "result" or event.get("request_id") == request_id:
            continue
        if emitted_since(event.get("at"), None) and not emitted_since(event.get("at"), created):
            return end
    return 0
