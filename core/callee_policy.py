"""Authority for delegation across checkpoints and harness revisions."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from core.naming import canonical_node_type

if TYPE_CHECKING:
    from core.harness import NodeHarness
    from core.state import State

_CONTRACT = "_callee_policy"
_LEGACY = "_callable_nodes"


def _nodes(value) -> list[str]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(node, str) for node in value):
        return []
    return list(dict.fromkeys(canonical_node_type(node) for node in value))


def _narrow(declared: list[str], limit: list[str]) -> list[str]:
    if "*" in limit:
        return declared
    if "*" in declared:
        return limit
    accepted = set(limit)
    return [node for node in declared if node in accepted]


def _declaration_digest(node_type: str, nodes: list[str]) -> str:
    return hashlib.sha256(json.dumps([node_type, sorted(nodes)]).encode()).hexdigest()


def bind(state: State, harness: NodeHarness) -> None:
    declaration = _nodes(harness.callable_nodes)
    digest = _declaration_digest(state.node_type, declaration)
    previous = state.hook_state.get(_CONTRACT)
    legacy_present = _LEGACY in state.hook_state
    legacy = state.hook_state.pop(_LEGACY, None)
    limit = None
    source = "harness"
    if isinstance(previous, dict) and previous.get("node_type") == state.node_type:
        if previous.get("source") in {"explicit", "legacy_unverified"}:
            limit, source = _nodes(previous.get("limit")), previous["source"]
        elif (previous.get("source") != "harness" or previous.get("limit") is not None
              or not isinstance(previous.get("declaration"), list)
              or previous.get("declaration_sha256") != _declaration_digest(
                  state.node_type, _nodes(previous["declaration"]),
              )):
            limit, source = [], "legacy_unverified"
    elif previous is not None or legacy_present:
        # An old effective list has no proof that it was a default. Preserve
        # its bounds and apply current revocations before permitting a call.
        limit, source = _nodes(legacy), "legacy_unverified"
    explicit = getattr(state, "_parent_callable_nodes", None)
    if explicit is not None:
        requested = _nodes(explicit)
        limit = requested if limit is None else _narrow(limit, requested)
        if source != "legacy_unverified":
            source = "explicit"

    record = {"node_type": state.node_type, "harness_version": harness.version,
              "declaration_sha256": digest, "declaration": declaration,
              "source": source, "limit": limit}
    state.hook_state[_CONTRACT] = record
    if previous != record:
        state.hook_state.pop("_callee_contracts_shown", None)
        state.append_transcript("callee_policy_bound", policy=record,
                                previous_declaration=(previous or {}).get("declaration_sha256")
                                if isinstance(previous, dict) else None)


def narrow(
    state: State,
    *,
    allowed: list[str] | tuple[str, ...] | None = None,
    disallowed: list[str] | tuple[str, ...] = (),
) -> None:
    """Monotonically narrow callable nodes for ``state`` (never widens)."""
    allowed_norm = _nodes(list(allowed)) if allowed is not None else None
    disallowed_norm = set(_nodes(list(disallowed)))
    if allowed_norm is None and not disallowed_norm:
        return
    record = state.hook_state.get(_CONTRACT)
    if isinstance(record, dict):
        current = effective(state)
        next_allowed = current
        if allowed_norm is not None:
            next_allowed = _narrow(next_allowed, allowed_norm)
        if disallowed_norm:
            next_allowed = [n for n in next_allowed if n not in disallowed_norm]
        updated = {
            **record,
            "limit": next_allowed,
            "source": record.get("source") if record.get("source") == "legacy_unverified" else "explicit",
        }
        state.hook_state[_CONTRACT] = updated
        if updated != record:
            state.hook_state.pop("_callee_contracts_shown", None)


def effective(state: State) -> list[str]:
    from core import task_constraints

    record = state.hook_state.get(_CONTRACT)
    explicit = getattr(state, "_parent_callable_nodes", None)
    if not isinstance(record, dict):
        # Direct callers that do not enter an agent loop can still supply their
        # own bounds. They have no implicit grant from a harness.
        allowed = _nodes(explicit if explicit is not None else state.hook_state.get(_LEGACY))
    else:
        declaration = _nodes(record.get("declaration"))
        limit = record.get("limit")
        allowed = declaration if limit is None else _narrow(declaration, _nodes(limit))
        if explicit is not None:
            allowed = _narrow(allowed, _nodes(explicit))

    tc = task_constraints.load(state)
    if tc.allowed_callees is not None:
        allowed = _narrow(allowed, _nodes(list(tc.allowed_callees)))
    excluded = set(tc.effective_disallowed_callees())
    if excluded:
        allowed = [node for node in allowed if node not in excluded]
    return allowed


def available(state: State) -> list[str]:
    """Expand a wildcard for display only. Dispatch still verifies actual authority."""
    from core import task_constraints
    from core.loader import list_harnesses

    allowed = effective(state)
    excluded = set(task_constraints.load(state).effective_disallowed_callees())
    return [name for name in list_harnesses()
            if name != state.node_type and name not in excluded
            and (name != "editor" or state.node_type == "writing")
            and ("*" in allowed or name in allowed)]


def legacy_migration_blocked(state: State, callee: str) -> bool:
    record = state.hook_state.get(_CONTRACT)
    if not isinstance(record, dict) or record.get("source") != "legacy_unverified":
        return False
    declared = _nodes(record.get("declaration"))
    return "*" in declared or canonical_node_type(callee) in declared
