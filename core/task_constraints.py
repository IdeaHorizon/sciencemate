"""Monotonically inherited task constraints (external retrieval/download, callees).

Constraints are persisted per run in ``task_constraints.json`` and cached on
``state.hook_state["_task_constraints"]``. Child runs inherit their parent's
constraints and may only **narrow** them — never widen an already-disabled
capability or re-allow an excluded callee (#1338, #1383 Item D).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from core.naming import canonical_node_type

_HOOK_KEY = "_task_constraints"
_FILENAME = "task_constraints.json"

_NO_EXTERNAL_RETRIEVAL_TOKENS = frozenset({
    "no_external_retrieval",
    "no_web_search",
    "no_literature_search",
    "offline_only",
    "local_only",
    "local_evidence_only",
    "closed_book",
})
_NO_EXTERNAL_DOWNLOAD_TOKENS = frozenset({
    "no_external_download",
    "no_web_fetch",
    "no_network_download",
    "offline_only",
    "local_only",
})
_NO_NEW_EXPERIMENT_TOKENS = frozenset({
    "no_new_experiments",
    "no_new_experiment_execution",
    "asset_verification_only",
    "read_only_audit",
    "existing_results_only",
})


def _norm_nodes(items: Iterable[str] | None) -> tuple[str, ...]:
    if not items:
        return ()
    out: list[str] = []
    for raw in items:
        if isinstance(raw, str) and raw.strip():
            canon = canonical_node_type(raw.strip())
            if canon not in out:
                out.append(canon)
    return tuple(out)


@dataclass(frozen=True)
class TaskConstraints:
    external_retrieval: bool = True
    external_download: bool = True
    new_experiment_execution: bool = True
    disallowed_callees: tuple[str, ...] = ()
    allowed_callees: tuple[str, ...] | None = None
    source: str = "default"
    reason: str = ""

    def effective_disallowed_callees(self) -> tuple[str, ...]:
        items = list(self.disallowed_callees)
        if not self.new_experiment_execution and "experiment" not in items:
            items.append("experiment")
        return tuple(dict.fromkeys(items))

    def is_constrained(self) -> bool:
        return (
            not self.external_retrieval
            or not self.external_download
            or not self.new_experiment_execution
            or bool(self.disallowed_callees)
            or self.allowed_callees is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "external_retrieval": self.external_retrieval,
            "external_download": self.external_download,
            "new_experiment_execution": self.new_experiment_execution,
            "disallowed_callees": list(self.disallowed_callees),
            "allowed_callees": list(self.allowed_callees) if self.allowed_callees is not None else None,
            "source": self.source,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "TaskConstraints":
        if not isinstance(data, dict):
            return cls()
        allowed_raw = data.get("allowed_callees")
        allowed = _norm_nodes(allowed_raw) if isinstance(allowed_raw, (list, tuple)) else None
        return cls(
            external_retrieval=bool(data.get("external_retrieval", True)),
            external_download=bool(data.get("external_download", True)),
            new_experiment_execution=bool(data.get("new_experiment_execution", True)),
            disallowed_callees=_norm_nodes(data.get("disallowed_callees")),
            allowed_callees=allowed,
            source=str(data.get("source") or "explicit"),
            reason=str(data.get("reason") or ""),
        )


def _merge_reasons(left: str, right: str) -> str:
    """Absorb a previously merged explanation without splitting free-form text.

    A child can receive the parent explanation inside its dispatch, then load
    that dispatch again from disk. Only absorb complete delimiter-bounded
    statements. Capability intersections are independent of the explanation.
    """
    if not left.strip():
        return right if right.strip() else ""
    if not right.strip() or left == right:
        return left
    if f"; {right}; " in f"; {left}; ":
        return left
    if f"; {left}; " in f"; {right}; ":
        return right
    return f"{left}; {right}"


def narrow(parent: TaskConstraints, child: TaskConstraints) -> TaskConstraints:
    """Monotonically intersect constraints: child may only restrict, never widen."""
    ext_ret = parent.external_retrieval and child.external_retrieval
    ext_dl = parent.external_download and child.external_download and ext_ret
    new_exp = parent.new_experiment_execution and child.new_experiment_execution

    disallowed = tuple(
        dict.fromkeys([*parent.disallowed_callees, *child.disallowed_callees])
    )
    if parent.allowed_callees is None and child.allowed_callees is None:
        allowed = None
    elif parent.allowed_callees is None:
        allowed = child.allowed_callees
    elif child.allowed_callees is None:
        allowed = parent.allowed_callees
    else:
        child_set = set(child.allowed_callees)
        allowed = tuple(n for n in parent.allowed_callees if n in child_set)

    source = child.source if child.is_constrained() else parent.source
    return TaskConstraints(
        external_retrieval=ext_ret,
        external_download=ext_dl,
        new_experiment_execution=new_exp,
        disallowed_callees=disallowed,
        allowed_callees=allowed,
        source=source,
        reason=_merge_reasons(parent.reason, child.reason),
    )


def compile_constraints(raw: Any, *, source: str = "explicit") -> TaskConstraints:
    """Compile structured dict or canonical constraint tokens into TaskConstraints."""
    if isinstance(raw, TaskConstraints):
        return raw
    if isinstance(raw, dict):
        return TaskConstraints.from_dict({**raw, "source": raw.get("source") or source})

    tokens: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            if isinstance(item, dict):
                return narrow(
                    compile_constraints(item, source=source),
                    compile_constraints([x for x in raw if not isinstance(x, dict)], source=source),
                )
            if isinstance(item, str) and item.strip():
                tokens.append(item.strip().lower().replace("-", "_").replace(" ", "_"))
    elif isinstance(raw, str) and raw.strip():
        tokens.append(raw.strip().lower().replace("-", "_").replace(" ", "_"))

    if not tokens:
        return TaskConstraints()

    ext_ret = not any(t in _NO_EXTERNAL_RETRIEVAL_TOKENS for t in tokens)
    ext_dl = ext_ret and not any(t in _NO_EXTERNAL_DOWNLOAD_TOKENS for t in tokens)
    new_exp = not any(t in _NO_NEW_EXPERIMENT_TOKENS for t in tokens)
    disallowed: list[str] = []
    for tok in tokens:
        if tok.startswith("disallow_"):
            target = tok[len("disallow_"):].strip()
            if target:
                disallowed.append(canonical_node_type(target))
    matched = [
        t for t in tokens
        if t in _NO_EXTERNAL_RETRIEVAL_TOKENS
        or t in _NO_EXTERNAL_DOWNLOAD_TOKENS
        or t in _NO_NEW_EXPERIMENT_TOKENS
        or t.startswith("disallow_")
    ]
    if not matched:
        return TaskConstraints()
    return TaskConstraints(
        external_retrieval=ext_ret,
        external_download=ext_dl,
        new_experiment_execution=new_exp,
        disallowed_callees=tuple(dict.fromkeys(disallowed)),
        source=source,
        reason=f"compiled from {source}: {', '.join(matched)}",
    )


def _constraints_path(state: Any) -> Path | None:
    root = getattr(state, "root", None)
    if not root:
        return None
    return Path(root) / _FILENAME


def _restore(state: Any, data: dict) -> TaskConstraints:
    """A root has no incoming run_node delegation.

    Older sessions accidentally copied successive outgoing orders back onto
    that root. Retain every capability restriction conservatively. Only the
    caller's own explanation belongs in future delegations, not its children's
    concatenated log. Never parse or truncate free-form instructions.
    """
    if (getattr(state, "node_type", None) == "_orchestrator"
            and not getattr(state, "parent_run_id", None)
            and data.get("source") == "run_node.task_constraints"):
        inputs = (getattr(state, "hook_state", None) or {}).get("node_inputs") or {}
        original = inputs.get("task_constraints") if isinstance(inputs, dict) else None
        own = compile_constraints(original, source="node_inputs.task_constraints")
        return narrow(TaskConstraints.from_dict({**data, "reason": "", "source": "restored_root"}), own)
    return TaskConstraints.from_dict(data)


def load(state: Any, *, refresh: bool = False) -> TaskConstraints:
    if state is None:
        return TaskConstraints()
    hook_state = getattr(state, "hook_state", None)
    cached = None
    if isinstance(hook_state, dict) and isinstance(hook_state.get(_HOOK_KEY), dict):
        cached = _restore(state, hook_state[_HOOK_KEY])
        if not refresh:
            return cached
    path = _constraints_path(state)
    if path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            # A saved policy is a complete snapshot, not free-form node input.
            flags = ("external_retrieval", "external_download", "new_experiment_execution")
            if not isinstance(data, dict) or not all(isinstance(data.get(k), bool) for k in flags):
                raise ValueError("invalid saved task constraints")
            tc = _restore(state, data)
            if cached is not None and cached != tc:
                tc = narrow(cached, tc)
            # A final check can run in a scheduler thread. It must never
            # overwrite a newer restriction published by the session owner.
            if not refresh and isinstance(hook_state, dict):
                hook_state[_HOOK_KEY] = tc.to_dict()
            return tc
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            # A damaged snapshot must not restore network or delegation authority.
            return TaskConstraints(external_retrieval=False, external_download=False,
                                   new_experiment_execution=False, allowed_callees=(),
                                   source="unreadable", reason="Cannot verify saved task constraints.")
    return cached or TaskConstraints()


def restore_limits(state: Any, snapshot: dict) -> None:
    """A message checkpoint is not authority to undo a later control change."""
    raw = snapshot.pop(_HOOK_KEY, None)
    if not isinstance(raw, dict):
        return
    restored = _restore(state, raw)
    current = load(state, refresh=True)
    state.hook_state[_HOOK_KEY] = narrow(restored, current).to_dict()


def submission_refusal(state: Any) -> dict | None:
    """Check an actual new launch, never status, cancellation or recovery."""
    from core.session_inbox import awaiting_direction

    owner = state
    while owner is not None:
        if not load(owner, refresh=True).new_experiment_execution:
            reason = "new_experiment_execution_disabled"
            detail = "当前任务不允许新提交。保留已有作业，可查状态及核对现有结果。"
        elif getattr(getattr(owner, "execution", None), "signal", None):
            reason = "execution_cancelled"
            detail = "当前执行已收到停止请求，未提交本次作业。"
        elif owner is state and awaiting_direction(owner):
            reason = "direction_refresh_required"
            detail = "用户有新输入。请先核对最新要求及已有作业状态。"
        else:
            parent = getattr(getattr(owner, "execution", None), "parent", None)
            owner = getattr(parent, "owner_state", None)
            continue
        return dict(status="error", error_code=reason, reason=reason, error=detail,
                    job_submitted=False, executed=False)
    return None


def save(state: Any, constraints: TaskConstraints) -> TaskConstraints:
    """Persist constraints (monotonically narrowing any existing state constraints)."""
    existing = load(state, refresh=True)
    merged = narrow(existing, constraints)
    payload = merged.to_dict()
    path = _constraints_path(state)
    if path is not None:
        from core.kb_history import atomic_write
        atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
    hook_state = getattr(state, "hook_state", None)
    if isinstance(hook_state, dict):
        hook_state[_HOOK_KEY] = payload
    return merged


def bind_from_inputs(
    state: Any,
    node_inputs: dict[str, Any] | None = None,
    *,
    parent_state: Any = None,
) -> TaskConstraints:
    """Bind monotonically narrowed task constraints from parent + structured node_inputs."""
    base = load(parent_state) if parent_state is not None else TaskConstraints()
    current = narrow(base, load(state))
    inputs = node_inputs if isinstance(node_inputs, dict) else {}

    if "task_constraints" in inputs and inputs["task_constraints"] is not None:
        current = narrow(
            current,
            compile_constraints(inputs["task_constraints"], source="node_inputs.task_constraints"),
        )

    goal = inputs.get("research_goal")
    if isinstance(goal, dict) and goal.get("constraints") is not None:
        current = narrow(
            current,
            compile_constraints(goal["constraints"], source="research_goal.constraints"),
        )

    intake = inputs.get("intake")
    if isinstance(intake, dict) and intake.get("constraints") is not None:
        current = narrow(
            current,
            compile_constraints(intake["constraints"], source="intake.constraints"),
        )

    if current.is_constrained() or parent_state is not None:
        saved = save(state, current)
        if saved.is_constrained():
            from core import callee_policy

            callee_policy.narrow(
                state,
                allowed=saved.allowed_callees,
                disallowed=saved.effective_disallowed_callees(),
            )
        return saved
    return current
