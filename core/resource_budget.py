"""Run-level resource budget accounting (RFC §3.8 & D10, #1181).

A class-A boundary companion to capability grants:
- Budgets live strictly in memory for the current run tree (never written to
  environment variables or global host config).
- Tracks three scheduler-agnostic resource dimensions:
    * concurrent_jobs: maximum number of simultaneously active jobs
    * core_hours: cumulative CPU-core-hours across jobs in the run tree
    * disk_bytes: cumulative storage growth budget across jobs in the run tree
- Reservations happen atomically right at job-identity creation. Exhaustion
  returns a factual `budget_exhausted` tool result with exact usage numbers and
  zero side effects; it is neither a blocker nor a scientific verdict.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping

_BUDGET_ATTR = "_resource_budget_ledger"


class ResourceBudgetExhaustedError(RuntimeError):
    """Raised by low-level launch primitives when a run budget rejects a job."""

    def __init__(self, payload: dict[str, Any]):
        super().__init__(str(payload.get("error") or "run resource budget exhausted"))
        self.payload = dict(payload)


def _positive_int(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError("budget limit must be a positive number, not bool")
    value = int(raw)
    if value <= 0:
        raise ValueError(f"budget limit must be positive, got {raw!r}")
    return value


def _positive_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError("budget limit must be a positive number, not bool")
    value = float(raw)
    if value <= 0:
        raise ValueError(f"budget limit must be positive, got {raw!r}")
    return value


@dataclass(frozen=True)
class RunBudget:
    """Declarative run-level resource envelope."""

    concurrent_jobs: int | None = None
    core_hours: float | None = None
    disk_bytes: int | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | RunBudget | None) -> RunBudget | None:
        if raw is None:
            return None
        if isinstance(raw, cls):
            return None if raw.is_empty() else raw
        if not isinstance(raw, Mapping):
            raise ValueError(f"resource_budget must be a mapping, got {type(raw).__name__}")
        disk = raw.get("disk_bytes")
        if disk is None and raw.get("disk_gb") is not None:
            disk = int(round(_positive_float(raw.get("disk_gb")) * (1024 ** 3)))
        budget = cls(
            concurrent_jobs=_positive_int(raw.get("concurrent_jobs")),
            core_hours=_positive_float(raw.get("core_hours")),
            disk_bytes=_positive_int(disk),
        )
        return None if budget.is_empty() else budget

    def is_empty(self) -> bool:
        return (
            self.concurrent_jobs is None
            and self.core_hours is None
            and self.disk_bytes is None
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "concurrent_jobs": self.concurrent_jobs,
            "core_hours": self.core_hours,
            "disk_bytes": self.disk_bytes,
        }

    def narrowed(self, other: RunBudget | None) -> RunBudget:
        if other is None:
            return self

        def _min_opt(a: Any, b: Any) -> Any:
            if a is None:
                return b
            if b is None:
                return a
            return min(a, b)

        return RunBudget(
            concurrent_jobs=_min_opt(self.concurrent_jobs, other.concurrent_jobs),
            core_hours=_min_opt(self.core_hours, other.core_hours),
            disk_bytes=_min_opt(self.disk_bytes, other.disk_bytes),
        )


@dataclass
class _JobCharge:
    job_key: str
    cores: float
    estimated_core_hours: float
    estimated_disk_bytes: int
    source: str
    started_at: float


class _BudgetLedger:
    def __init__(self, budget: RunBudget):
        self.budget = budget
        self._lock = threading.Lock()
        self._active: dict[str, _JobCharge] = {}
        self._used_core_hours: float = 0.0
        self._used_disk_bytes: int = 0
        self._completed_jobs: int = 0

    def narrow(self, requested: RunBudget) -> RunBudget:
        # A policy refresh and a child's reservation can arrive concurrently.
        with self._lock:
            self.budget = self.budget.narrowed(requested)
            return self.budget

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "limits": self.budget.as_dict(),
                "active_jobs": len(self._active),
                "active_job_keys": sorted(self._active.keys()),
                "used_core_hours": round(self._used_core_hours, 6),
                "used_disk_bytes": int(self._used_disk_bytes),
                "completed_jobs": self._completed_jobs,
            }

    def reserve(
        self,
        *,
        job_key: str,
        cores: float,
        walltime_hours: float,
        disk_bytes: int,
        source: str,
    ) -> tuple[bool, dict[str, Any]]:
        est_core_hours = max(0.0, float(cores or 0.0) * float(walltime_hours or 0.0))
        est_disk_bytes = max(0, int(disk_bytes or 0))
        with self._lock:
            if job_key in self._active:
                return True, {
                    "already_reserved": True,
                    "active_jobs": len(self._active),
                    "core_hours": self._active[job_key].estimated_core_hours,
                    "disk_bytes": self._active[job_key].estimated_disk_bytes,
                }
            if (
                self.budget.concurrent_jobs is not None
                and len(self._active) + 1 > self.budget.concurrent_jobs
            ):
                return False, {
                    "kind": "concurrent_jobs",
                    "limit": self.budget.concurrent_jobs,
                    "used": len(self._active),
                    "requested": 1,
                    "active_jobs": len(self._active),
                }
            if (
                self.budget.core_hours is not None
                and self._used_core_hours + est_core_hours > self.budget.core_hours + 1e-9
            ):
                return False, {
                    "kind": "core_hours",
                    "limit": self.budget.core_hours,
                    "used": round(self._used_core_hours, 6),
                    "requested": round(est_core_hours, 6),
                    "active_jobs": len(self._active),
                }
            if (
                self.budget.disk_bytes is not None
                and self._used_disk_bytes + est_disk_bytes > self.budget.disk_bytes
            ):
                return False, {
                    "kind": "disk_bytes",
                    "limit": self.budget.disk_bytes,
                    "used": int(self._used_disk_bytes),
                    "requested": est_disk_bytes,
                    "active_jobs": len(self._active),
                }
            self._active[job_key] = _JobCharge(
                job_key=job_key,
                cores=max(0.0, float(cores or 0.0)),
                estimated_core_hours=est_core_hours,
                estimated_disk_bytes=est_disk_bytes,
                source=source,
                started_at=time.time(),
            )
            self._used_core_hours += est_core_hours
            self._used_disk_bytes += est_disk_bytes
            return True, {
                "already_reserved": False,
                "active_jobs": len(self._active),
                "core_hours": round(est_core_hours, 6),
                "disk_bytes": est_disk_bytes,
                "used_core_hours": round(self._used_core_hours, 6),
                "used_disk_bytes": int(self._used_disk_bytes),
            }

    def release(
        self,
        *,
        job_key: str,
        actual_core_hours: float | None = None,
        actual_disk_bytes: int | None = None,
        aborted: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            charge = self._active.pop(job_key, None)
            if charge is None:
                return None
            if aborted:
                self._used_core_hours = max(0.0, self._used_core_hours - charge.estimated_core_hours)
                self._used_disk_bytes = max(0, self._used_disk_bytes - charge.estimated_disk_bytes)
            else:
                self._completed_jobs += 1
                if actual_core_hours is not None:
                    delta = max(0.0, float(actual_core_hours)) - charge.estimated_core_hours
                    self._used_core_hours = max(0.0, self._used_core_hours + delta)
                if actual_disk_bytes is not None:
                    delta_disk = max(0, int(actual_disk_bytes)) - charge.estimated_disk_bytes
                    self._used_disk_bytes = max(0, self._used_disk_bytes + delta_disk)
            return {
                "job": job_key,
                "aborted": aborted,
                "active_jobs": len(self._active),
                "used_core_hours": round(self._used_core_hours, 6),
                "used_disk_bytes": int(self._used_disk_bytes),
            }


def _ledger(state: Any) -> _BudgetLedger | None:
    if state is None:
        return None
    ledger = getattr(state, _BUDGET_ATTR, None)
    return ledger if isinstance(ledger, _BudgetLedger) else None


def _append_transcript(state: Any, event: str, **payload: Any) -> None:
    append = getattr(state, "append_transcript", None)
    if callable(append):
        try:
            append(event, **payload)
        except Exception:
            pass


def declare(
    state: Any,
    budget: Mapping[str, Any] | RunBudget | None,
    *,
    declared_by: str = "dispatch",
) -> RunBudget | None:
    """Attach an in-memory run-level resource budget to ``state``."""
    parsed = RunBudget.from_mapping(budget)
    if parsed is None:
        return None
    existing = _ledger(state)
    if existing is not None:
        merged = existing.narrow(parsed)
        _append_transcript(
            state,
            "budget_declared",
            budget=merged.as_dict(),
            declared_by=declared_by,
        )
        return merged
    ledger = _BudgetLedger(parsed)
    setattr(state, _BUDGET_ATTR, ledger)
    _append_transcript(
        state,
        "budget_declared",
        budget=parsed.as_dict(),
        declared_by=declared_by,
    )
    return parsed


def inherit(
    child_state: Any,
    parent_state: Any,
    *,
    override: Mapping[str, Any] | RunBudget | None = None,
) -> RunBudget | None:
    """Share the parent run tree's live in-memory budget with a child run."""
    parent_ledger = _ledger(parent_state)
    parsed_override = RunBudget.from_mapping(override) if override is not None else None
    if parent_ledger is not None:
        setattr(child_state, _BUDGET_ATTR, parent_ledger)
        if parsed_override is not None:
            parent_ledger.narrow(parsed_override)
        _append_transcript(
            child_state,
            "budget_declared",
            budget=parent_ledger.budget.as_dict(),
            declared_by="inherited_from_parent",
            parent_run_id=getattr(parent_state, "run_id", None),
        )
        return parent_ledger.budget
    if parsed_override is not None:
        return declare(child_state, parsed_override, declared_by="dispatch")
    return None


def current_budget(state: Any) -> RunBudget | None:
    ledger = _ledger(state)
    return ledger.budget if ledger is not None else None


def usage(state: Any) -> dict[str, Any] | None:
    ledger = _ledger(state)
    return ledger.snapshot() if ledger is not None else None


def reserve(
    state: Any,
    *,
    job_key: str,
    cores: float = 1.0,
    walltime_hours: float = 0.0,
    disk_bytes: int = 0,
    source: str = "",
) -> dict[str, Any] | None:
    """Atomically reserve run-level resources for a new job identity.

    Returns ``None`` when no budget is declared or when the reservation succeeds.
    Returns a factual ``budget_exhausted`` dict (never setting a run blocker)
    when any declared limit would be exceeded.
    """
    ledger = _ledger(state)
    if ledger is None:
        return None
    key = str(job_key or "").strip()
    if not key:
        raise ValueError("resource_budget.reserve requires a non-empty job_key")
    ok, info = ledger.reserve(
        job_key=key,
        cores=cores,
        walltime_hours=walltime_hours,
        disk_bytes=disk_bytes,
        source=source,
    )
    if ok:
        if not info.get("already_reserved"):
            _append_transcript(
                state,
                "budget_charged",
                kind="job_reservation",
                job=key,
                amount={
                    "concurrent_jobs": 1,
                    "core_hours": info["core_hours"],
                    "disk_bytes": info["disk_bytes"],
                },
                active_jobs=info["active_jobs"],
                used_core_hours=info["used_core_hours"],
                used_disk_bytes=info["used_disk_bytes"],
                source=source,
            )
        return None
    _append_transcript(
        state,
        "budget_exhausted",
        kind=info["kind"],
        limit=info["limit"],
        used=info["used"],
        requested=info["requested"],
        active_jobs=info["active_jobs"],
        job=key,
        source=source,
    )
    return {
        "status": "budget_exhausted",
        "error_code": "budget_exhausted",
        "budget_exhausted": True,
        "kind": info["kind"],
        "limit": info["limit"],
        "used": info["used"],
        "requested": info["requested"],
        "active_jobs": info["active_jobs"],
        "job_key": key,
        "side_effects": "none",
        "error": (
            f"Run resource budget exhausted for {info['kind']} "
            f"(used={info['used']}, requested={info['requested']}, limit={info['limit']}). "
            "No new job was created. Wait for active jobs to finish or dispatch with a higher resource_budget."
        ),
    }


def release(
    state: Any,
    *,
    job_key: str,
    actual_core_hours: float | None = None,
    actual_disk_bytes: int | None = None,
    aborted: bool = False,
) -> dict[str, Any] | None:
    """Release an active job's concurrency slot and reconcile actual consumption."""
    ledger = _ledger(state)
    if ledger is None or not str(job_key or "").strip():
        return None
    reconciled = ledger.release(
        job_key=str(job_key).strip(),
        actual_core_hours=actual_core_hours,
        actual_disk_bytes=actual_disk_bytes,
        aborted=aborted,
    )
    if reconciled is not None:
        _append_transcript(state, "budget_reconciled", **reconciled)
    return reconciled


__all__ = [
    "ResourceBudgetExhaustedError",
    "RunBudget",
    "current_budget",
    "declare",
    "inherit",
    "release",
    "reserve",
    "usage",
]
