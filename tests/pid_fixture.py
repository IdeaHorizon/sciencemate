"""Real test children publish their identity only after the write is complete."""
import asyncio
from pathlib import Path


def sleeping_child(marker: str | Path) -> str:
    """Return standalone Python for a sandbox. The sleep bounds an orphan's lifetime."""
    return (
        "import os,time;from pathlib import Path;"
        f"pid_path=Path({str(marker)!r});"
        "pending=pid_path.with_name(pid_path.name+'.tmp');"
        "pending.write_text(str(os.getpid()));pending.replace(pid_path);"
        "time.sleep(60)"
    )


async def started_pid(marker: Path, task: asyncio.Task) -> int:
    """The command already has its own timeout. Surface an early exit directly."""
    while not marker.exists():
        if task.done():
            raise AssertionError(f"Child exited before reporting its PID: {task.result()}")
        await asyncio.sleep(0.01)
    return int(marker.read_text())
