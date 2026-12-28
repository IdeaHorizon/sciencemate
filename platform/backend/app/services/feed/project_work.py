"""Per-user lifetime of automatic project work, independent of follows.

A worker must read committed preferences on entry. An opt-out also revokes
admitted batches in this process, including jobs queued on worker threads.
Re-enabling starts a new lifetime and cannot revive those old requests.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event

from sqlalchemy import inspect, update
from sqlalchemy.orm.attributes import set_committed_value

from app.models.user import User

_active: dict[str, set[Event]] = {}
_current: ContextVar[Event | None] = ContextVar("project_work", default=None)


@contextmanager
def batch(user_id):
    key = str(user_id)
    event = Event()
    events = _active.setdefault(key, set())
    events.add(event)
    token = _current.set(event)
    try:
        yield event
    finally:
        _current.reset(token)
        events.remove(event)
        if not events:
            del _active[key]


def revoke(user_id):
    for event in _active.get(str(user_id), ()):
        event.set()


def stopped():
    event = _current.get()
    return event is not None and event.is_set()


async def save_progress(db, user, previous):
    """A stale worker may drop its progress, never replace newer preferences."""
    event = _current.get()
    if event is None or not inspect(user).persistent:
        await db.flush()
        return
    updated = user.preferences
    set_committed_value(user, "preferences", previous)
    if event.is_set():
        return
    result = await db.execute(
        update(User).where(User.id == user.id, User.preferences == previous)
        .values(preferences=updated).execution_options(synchronize_session=False)
    )
    if result.rowcount == 1:
        set_committed_value(user, "preferences", updated)
    else:
        event.set()
        await db.refresh(user)
