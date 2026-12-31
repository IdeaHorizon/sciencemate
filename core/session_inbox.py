"""FIFO for unread input to one worker. Taking an item transfers ownership to its handler."""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class _Interjection:
    state: object
    version: int
    message_id: str
    text: str


current_interjection = ContextVar("current_interjection", default=None)


@asynccontextmanager
async def interjection_turn(state, message_id=None, text=None):
    """Let a returning child hand control back after the current reply settles.

    This is an in-process handoff, not a persisted task or another work queue.
    """
    version = state.hook_state.get("_supervision_user_version", 0) + 1
    state.hook_state["_supervision_user_version"] = version
    settled = state.hook_state.setdefault("_interjection_settled", asyncio.Event())
    settled.clear()
    # CLI messages may have no platform row. Retain a local delivery identity
    # without asking the model to invent one or infer authorship from prose.
    if not message_id and text:
        message_id = f"local-{uuid.uuid4().hex}"
    origin = _Interjection(state, version, message_id, text) if message_id and text else None
    token = current_interjection.set(origin)
    try:
        yield
    finally:
        current_interjection.reset(token)
        settled.set()


def interjection_source(state):
    """Only the worker's inbox supplies a user's ID and exact words."""
    origin = current_interjection.get()
    if not origin or origin.state is not state:
        return {}
    active = state.hook_state.get("_interjection_settled")
    # An asyncio task can retain the caller's ContextVar after the turn has
    # ended, including when the next turn clears the same settlement event.
    if active is None or active.is_set() or origin.version != state.hook_state["_supervision_user_version"]:
        return {}
    return {"user_message_id": origin.message_id, "user_text": origin.text}


def _user_slot(state, key):
    identity = f"{state.session_id}\0{state.parent_dispatch_id}\0{key}"
    return "forwarded_user:" + hashlib.sha256(identity.encode()).hexdigest()


def _current_dispatch(state, item):
    return ("target_dispatch_id" not in item
            or item["target_dispatch_id"] == state.parent_dispatch_id)


def awaiting_direction(state):
    """Do not dispatch stale model effects while a human amendment is pending.

    Only the concurrent reply itself may act on its own input. A model-supplied
    source label, a progress report or a background delivery carries no authority.
    """
    if interjection_source(state):
        return False
    hooks = getattr(state, "hook_state", {})
    reply = hooks.get("_interjection_settled")
    return (reply is not None and not reply.is_set()) or any(
        n.get("user_message_id") and n.get("user_text") and _current_dispatch(state, n)
        for n in (hooks.get("injected_messages") or ())
    )


def consume_notices(state, messages, turn):
    """Append scheduler reports separately from authenticated, verbatim input.

    The reports may be summarized. User words have a protected origin but
    cannot serve as a new grant, approval, or source for writing project laws.
    """
    from core.conversation_store import msg_to_jsonable
    from core.llm import LLMMessage, framework_notice

    injected = state.hook_state.pop("injected_messages", None) or []
    if not injected:
        return
    notices, inputs = [], []
    slots = {m.context_slot for m in messages if m.origin == "forwarded_user"}
    for item in injected:
        if not _current_dispatch(state, item):
            continue
        content = item.get("content") or ""
        key, text = item.get("user_message_id"), item.get("user_text")
        if key and text:
            slot = _user_slot(state, key)
            if slot not in slots:
                slots.add(slot)
                inputs.append(LLMMessage(role="user", origin="forwarded_user", context_slot=slot,
                                         content=text))
            if state.parent_dispatch_id or item.get("injected_by_run_id"):
                state.hook_state.setdefault("delivered_research_messages", {})[key] = {
                    "dispatch_id": state.parent_dispatch_id, "text": text,
                    "delivered_at": item.get("injected_at", ""),
                }
        if content.strip():
            source = item.get("source") or "external"
            notice = f"📨 调度器中途注入（source={source}, turn {turn}）：\n{content}"
            if key and text and item.get("injected_by_run_id"):
                notice += f"\n关联用户消息 [{key}]。调度说明不扩大原任务的授权。"
            notices.append(notice)
            messages.append(framework_notice(notice))
        if item.get("pending_input_id"):
            state.append_transcript("inbox_item_consumed", message_id=item["pending_input_id"])
    if notices:
        state.append_transcript(
            "user_message_injected", turn=turn, count=len(notices),
            previews=[(x.get("content") or "")[:200] for x in injected],
            sources=[x.get("source") or "external" for x in injected],
            notice_texts=notices,
        )
    if inputs:
        # Reuse the replayable message journal. An append needs no full-history diff.
        state.append_transcript("context_rendered", turn=turn, source="forwarded_user",
                                splices=[{"start": len(messages), "delete": 0,
                                          "messages": [msg_to_jsonable(m) for m in inputs]}])
        messages.extend(inputs)


def restore_forwarded_messages(state, messages=None):
    """Recover accepted child notices newer than the restored conversation checkpoint."""
    from core.node_events import forwarded_messages

    delivered = state.hook_state.get("delivered_research_messages") or {}
    queue = state.hook_state.get("injected_messages") or []
    queue[:] = [item for item in queue if _current_dispatch(state, item)]
    seen = {(item.get("user_message_id"), item.get("injected_at")) for item in queue}
    present = {m.context_slot for m in messages or () if m.origin == "forwarded_user"}
    for row in forwarded_messages(state):
        notice = row.get("notice") or {}
        if (row.get("session_id") != state.session_id
                or row.get("tenant_id") not in (None, state.tenant_id)
                or row.get("dispatch_id") != state.parent_dispatch_id or not isinstance(notice, dict)):
            continue
        key = notice.get("user_message_id")
        stamp = notice.get("injected_at", "")
        ack = delivered.get(key)
        acknowledged = (
            ack.get("dispatch_id") == state.parent_dispatch_id and ack.get("delivered_at", "") >= stamp
            if isinstance(ack, dict) else key in delivered and ack == state.parent_dispatch_id
        )
        if acknowledged:
            # An older snapshot may contain only a delivery receipt. Recover
            # the original words, never the scheduler's old interpretation.
            if (messages is None or not key or not notice.get("user_text")
                    or _user_slot(state, key) in present):
                continue
            notice = {**notice, "content": ""}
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
