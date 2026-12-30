"""In-process wakeups after a transcript append. Files remain authoritative."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

_lock = Lock()
_listeners: set[Callable[[Path], None]] = set()


@contextmanager
def listen(callback: Callable[[Path], None]) -> Iterator[None]:
    with _lock:
        _listeners.add(callback)
    try:
        yield
    finally:
        with _lock:
            _listeners.discard(callback)


def appended(path: Path) -> None:
    # Writes can originate in a child task or a thread. Never run callbacks
    # under the lock or turn a failed wakeup into a failed scientific write.
    with _lock:
        listeners = tuple(_listeners)
    for notify in listeners:
        try:
            notify(path)
        except Exception:
            continue  # The periodic reconciliation will see the committed bytes.
