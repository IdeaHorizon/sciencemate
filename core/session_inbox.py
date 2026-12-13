"""FIFO for unread input to one worker. Taking an item transfers ownership to its handler."""
from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


current_interjection = ContextVar("current_interjection", default=None)


@asynccontextmanager
async def interjection_turn(state, message_id=None, text=None):
    """Let a returning child hand control back after the current reply settles.

    This is an in-process handoff, not a persisted task or another work queue.
    """
    state.hook_state["_supervision_user_version"] = state.hook_state.get("_supervision_user_version", 0) + 1
    settled = state.hook_state.setdefault("_interjection_settled", asyncio.Event())
    settled.clear()
    token = current_interjection.set((state, message_id, text) if message_id else None)
    try:
        yield
    finally:
        current_interjection.reset(token)
        settled.set()


def restore_forwarded_messages(state):
    """Recover accepted child notices newer than the restored conversation checkpoint."""
    import json
    delivered = state.hook_state.get("delivered_research_messages") or {}
    queue = state.hook_state.get("injected_messages") or []
    seen = {(item.get("user_message_id"), item.get("injected_at")) for item in queue}
    path = state.transcript_path
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if '"research_message_forwarded"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            notice = row.get("notice") or {}
            if (row.get("event") != "research_message_forwarded" or row.get("session_id") != state.session_id
                    or row.get("dispatch_id") != state.parent_dispatch_id or not isinstance(notice, dict)):
                continue
            key = notice.get("user_message_id")
            stamp = notice.get("injected_at", "")
            ack = delivered.get(key)
            if isinstance(ack, dict):
                if ack.get("dispatch_id") == state.parent_dispatch_id and ack.get("delivered_at", "") >= stamp:
                    continue
            elif key in delivered and ack == state.parent_dispatch_id:
                continue
            if key and (key, stamp) not in seen:
                state.hook_state.setdefault("injected_messages", []).append(notice)
                seen.add((key, stamp))


async def wait_for_interjection(state):
    settled = state.hook_state.get("_interjection_settled")
    if settled is not None:
        await settled.wait()


KIND_MESSAGE = "message"

KINDS = (KIND_MESSAGE,)

#: 单条的字数上限。人手打的话不会很长；给个界防止误粘一整个文件。
MAX_TEXT_CHARS = 8_000

_ids = itertools.count(1)


@dataclass(frozen=True)
class Item:
    """一条已经收下的消息。"""

    kind: str
    text: str
    author: str = "user"
    #: 这句话对应的会话消息 id（App Server 先落 user 消息行再投递）。
    #: 回执和答复靠它锚回"用户问的那一条" —— 没有它，答复只能挂在 run 的活动
    #: 窗口里，渲染在提问上面（2026-08-18 实测）。
    message_id: str = ""
    #: Identifier used in worker transcript receipts.
    item_id: str = field(default_factory=lambda: f"in-{next(_ids)}-{uuid.uuid4().hex[:6]}")
    at: float = field(default_factory=time.time)

    def truncated(self) -> "Item":
        if len(self.text) <= MAX_TEXT_CHARS:
            return self
        return Item(
            kind=self.kind,
            text=self.text[:MAX_TEXT_CHARS] + "\n…（超出长度上限，已截断）",
            author=self.author,
            message_id=self.message_id,
            item_id=self.item_id,
            at=self.at,
        )


def make(kind: str, text: str, *, author: str = "user", message_id: str = "") -> Item:
    """Validate a message before admitting it to the inbox."""
    if kind not in KINDS:
        raise ValueError(f"unknown inbox kind: {kind!r}（合法取值：{KINDS}）")
    body = (text or "").strip()
    if not body:
        raise ValueError("inbox text must not be empty")
    return Item(kind=kind, text=body, author=author or "user", message_id=message_id).truncated()


class Inbox:
    def __init__(self) -> None:
        self._pending: deque[Item] = deque()

    def __len__(self) -> int:
        return len(self._pending)

    def put(self, item: Item) -> None:
        self._pending.append(item)

    def take(self) -> Item | None:
        return self._pending.popleft() if self._pending else None

    def drain_pending(self) -> list[Item]:
        unread = list(self._pending)
        self._pending.clear()
        return unread


def discard_unread_notices(state):
    """Remove inputs transferred to the main loop but never read by it."""
    notices = state.hook_state.get("injected_messages", [])
    unread = [n for n in notices if n.get("pending_input_id")]
    if unread:
        state.hook_state["injected_messages"] = [n for n in notices if not n.get("pending_input_id")]
        for notice in unread:
            state.append_transcript("inbox_item_superseded", message_id=notice["pending_input_id"])
