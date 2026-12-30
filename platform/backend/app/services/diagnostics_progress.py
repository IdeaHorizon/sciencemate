"""Content-free progress shared only by a diagnostics worker and its owner."""
from __future__ import annotations

import json
import stat
import time
from pathlib import Path

MEDIA_TYPE = "application/vnd.sciencemate.diagnostics-v1"
STAGES = ("preparing", "scanning", "reading", "redacting", "compressing", "logs", "finalizing")


def _window(path: Path, limit: int) -> int:
    try:
        info = path.lstat()
        return min(info.st_size, limit) if stat.S_ISREG(info.st_mode) else 0
    except OSError:
        return 0  # The collector records the actual read error.


class Progress:
    """Weight by bounded input size, not by file count or the passage of time.

    The JSONL cost is approximately 30% filtering, 60% redaction and 10%
    compression. Scanning log headers costs about 1/8 as much per byte.
    Reserve the last percent for writing the manifest and closing the ZIP.
    """

    def __init__(self, directory: Path):
        self.path = directory / "progress.json"
        self.next_write = 0.0
        self.percent = 0.0
        self.sizes: list[int] = []
        self.offset = self.weight = self.logs = 0
        self.total = 1

    def plan(self, paths: list[Path], cap: int, log: Path, scan: int) -> None:
        self.sizes = [_window(path, cap) for path in paths]
        self.logs = 0 if log.parent.is_symlink() else _window(log, scan) // 8
        self.total = max(1, sum(self.sizes) + self.logs)

    def start_file(self, index: int) -> None:
        self.offset += self.weight
        self.weight = self.sizes[index]
        self.reading(0)

    def reading(self, fraction: float) -> None:
        self._emit("reading", 0.30 * fraction)

    def redacting(self, fraction: float) -> None:
        self._emit("redacting", 0.30 + 0.60 * fraction)

    def compressing(self) -> None:
        self._emit("compressing", 0.90)

    def scanning_logs(self, fraction: float) -> None:
        self.offset = self.total - self.logs
        self.weight = self.logs
        self._emit("logs", 0.9 * fraction)

    def finalizing(self) -> None:
        self.offset, self.weight = self.total, 0
        self._emit("finalizing", 0, force=True)

    def _emit(self, stage: str, fraction: float, *, force: bool = False) -> None:
        now = time.monotonic()
        if now < self.next_write and not force:
            return
        self.next_write = now + 0.2
        done = self.offset + self.weight * fraction
        self.percent = max(self.percent, min(99, round(99 * done / self.total, 2)))
        # A replacement can race the parent's short read on Windows. Progress
        # is advisory, never fail the export or expose a partial JSON document.
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"stage": stage, "percent": self.percent}), encoding="ascii")
            tmp.replace(self.path)
        except OSError:
            pass


def read_progress(directory: Path) -> tuple[str, float] | None:
    """Never forward arbitrary worker JSON, filenames or exception text."""
    try:
        with (directory / "progress.json").open("rb") as handle:
            data = json.loads(handle.read(256))
        if isinstance(data, dict) and data.get("stage") in STAGES:
            percent = data.get("percent")
            if type(percent) in (int, float) and 0 <= percent <= 99:
                return data["stage"], percent
    except (OSError, ValueError):
        pass
    return None
