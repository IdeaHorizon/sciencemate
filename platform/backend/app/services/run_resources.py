"""Live observations for one worker. These are never permissions or cancellation requests."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import psutil

from app.services.harness_contract import sandbox_module
from app.services.harness_imports import harness_module
from app.services.say import readable_size, say

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Usage:
    rss: int
    processes: int
    total: int
    available: int | None

    def pressure(self) -> str | None:
        if self.processes >= 128:
            return "processes"
        if self.total and (
            self.rss >= self.total * 0.70
            or (
                self.available is not None
                and self.available <= self.total * 0.10
                and self.rss >= self.total * 0.25
            )
        ):
            return "memory"
        return None


def measure(pid: int, run_id: str, attempt_id: str) -> Usage | None:
    """Read only the bound worker and its jobs. No command lines or process IDs go to clients."""
    worker = psutil.Process(pid)
    roots = [pid]
    if attempt_id:
        try:
            roots.extend(
                sandbox_module().live_job_pids(run_id, attempt_id, since=worker.create_time())
            )
        except (OSError, AttributeError, RuntimeError, psutil.Error):
            log.debug("Detached jobs unavailable for %s", run_id, exc_info=True)
    seen = set()
    rss = 0
    for root in roots:
        try:
            process = psutil.Process(root)
            children = process.children(recursive=True)
        except psutil.Error:
            continue
        for item in [process, *children]:
            if item.pid in seen:
                continue
            seen.add(item.pid)
            try:
                rss += item.memory_info().rss
            except psutil.Error:
                continue
    if not worker.is_running():
        return None
    memory = harness_module("shared.lib.hostinfo").memory()
    return Usage(rss, len(seen), memory.total_bytes or 0, memory.available_bytes)


class ResourceWatch:
    """Sample at most once per second, regardless of SSE refreshes or open tabs."""

    def __init__(self) -> None:
        self._notice: tuple[str, float] | None = None
        self._sample: tuple[tuple[int, str, str], float, Usage | None] | None = None
        self._warning: str | None = None
        self._lock = asyncio.Lock()

    def before_experiment(self, run_id: str, until: float) -> None:
        self._notice = (run_id, until)

    def observe(self, owner: tuple[int, str, str], now: float, usage: Usage | None) -> None:
        # Require consecutive independent observations, except at critical levels.
        last = self._sample
        self._sample = (owner, now, usage)
        self._warning = None
        if not usage or not (kind := usage.pressure()):
            return
        if (
            usage.processes >= 256
            or (usage.total and usage.rss >= usage.total * 0.85)
            or (
                last
                and last[0] == owner
                and 1 <= now - last[1] <= 10
                and last[2]
                and last[2].pressure() == kind
            )
        ):
            self._warning = kind

    async def notice(self, pid: int, run_id: str, attempt_id: str, lang: str) -> dict | None:
        async with self._lock:
            now = time.monotonic()
            last = self._sample
            owner = (pid, run_id, attempt_id)
            if not last or last[0] != owner or now - last[1] >= 1:
                try:
                    usage = await asyncio.wait_for(
                        asyncio.to_thread(measure, pid, run_id, attempt_id), timeout=1
                    )
                except Exception:
                    # Process exit, a missing probe or a slow host must not break the session.
                    log.debug("Resource sample unavailable for %s", run_id, exc_info=True)
                    usage = None
                self.observe(owner, now, usage)
            usage = self._sample[2]
            if self._warning == "processes" and usage:
                return {
                    "kind": "pressure",
                    "message": say(
                        {
                            "zh": "本轮进程较多，目前有 {count} 个。",
                            "en": "This run has a high process count ({count}).",
                        },
                        lang,
                        count=usage.processes,
                    ),
                }
            if self._warning == "memory" and usage:
                return {
                    "kind": "pressure",
                    "message": say(
                        {
                            "zh": "本轮内存占用偏高，约 {used}（共 {total}）。",
                            "en": "Memory use is high at about {used} of {total}.",
                        },
                        lang,
                        used=readable_size(usage.rss),
                        total=readable_size(usage.total),
                    ),
                }
            if self._notice and self._notice[0] == run_id and time.time() < self._notice[1]:
                return {
                    "kind": "experiment",
                    "message": say(
                        {
                            "zh": "这次实验可能会占用较多计算资源。",
                            "en": "This experiment may use more resources than usual.",
                        },
                        lang,
                    ),
                }
        return None
