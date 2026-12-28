"""Short admission barrier for the single-process personal SSH runtime."""

from __future__ import annotations

import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.execution import TERMINAL_RUN_STATUSES, Command, Run, RunStatus


class RuntimeUpdateGate:
    def __init__(self):
        self.writers = 0
        self.generation = 0
        self.until = 0.0

    @property
    def switching(self) -> bool:
        return time.monotonic() < self.until

    def reserve_restart(self) -> bool:
        """Only the prepare POST may be writing when admission closes."""
        if self.switching or self.writers != 1:
            return False
        self.until = time.monotonic() + 60
        return True

    async def idle(self, db: AsyncSession, *, reserve: bool = False) -> bool:
        from app.services.harness_sessions import harness_session_manager
        from app.services.turn_inputs import PENDING

        # The authenticated prepare POST counts as one writer. Even a request
        # which begins *and finishes* during the database read invalidates it.
        generation = self.generation
        if self.switching or self.writers != int(reserve):
            return False
        # A lost turn can remain in history after the user continued this
        # session. Keep an unresolved last turn and all live work protected.
        later = aliased(Run)
        superseded = select(later.id).where(
            later.project_id == Run.project_id,
            later.session_id == Run.session_id,
            later.parent_run_id.is_(None),
            later.created_at > Run.created_at,
        ).correlate(Run).exists()
        unfinished = select(Run.id).where(
            Run.status.not_in(TERMINAL_RUN_STATUSES),
            ~((Run.status == RunStatus.STALE_UNKNOWN) & superseded),
        )
        queued = select(Command.id).where(Command.kind == PENDING)
        if await db.scalar(select(unfinished.exists() | queued.exists())):
            return False
        if self.generation != generation or harness_session_manager.is_anyone_working():
            return False
        # No await between final check and closing admission. If the installer
        # disappears before restarting the service, automatically reopen.
        if reserve:
            return self.reserve_restart()
        return True
