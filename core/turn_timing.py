"""Non-overlapping wall times for one agent loop, including interrupted turns."""

from __future__ import annotations

import logging
from time import monotonic

log = logging.getLogger(__name__)


class TurnTiming:
    def __init__(self, state):
        self.state = state
        self.turn = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.flush(interrupted=exc_type is not None)

    def begin(self, turn):
        self.flush()
        self.turn = turn
        self.start = self.last = monotonic()
        self.phase = "other"
        self.times = dict(workspace=0.0, context=0.0, model=0.0, tools=0.0, child=0.0, other=0.0)

    def switch(self, phase):
        now = monotonic()
        self.times[self.phase] += now - self.last
        self.phase, self.last = phase, now

    def flush(self, *, interrupted=False):
        if self.turn is None:
            return
        self.switch("other")
        try:
            self.state.append_transcript(
                "turn_timing",
                turn=self.turn,
                interrupted=interrupted,
                elapsed_ms=round((self.last - self.start) * 1000, 3),
                **{f"{phase}_ms": round(value * 1000, 3) for phase, value in self.times.items()},
            )
        except Exception:
            # A diagnostic must never replace a tool error or interfere with cancellation.
            log.warning("Unable to record turn timing", exc_info=True)
        self.turn = None
