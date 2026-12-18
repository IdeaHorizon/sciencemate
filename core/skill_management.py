"""Bounded UI read model and commands for project-local methods.

All mutations go through the same project inbox and governance service as the
agent tools. A browser never supplies a checker, evaluation result, owner or path.
"""

from __future__ import annotations

from difflib import unified_diff
from typing import Any

from core import skill_governance as methods
from core.skill_library import SkillLibraryError, _read
from shared.lib.filelock import exclusive
from shared.tools.library import proposals


def _describe(state, row, heads):
    skill = row["extra"]["skill"]
    revision, family = row["revision"], row["family_id"]
    head = heads.get(family)
    status = row["status"]
    restricted, proof = [], None
    if status == "accepted":
        try:
            saved = methods._manifest(state, revision)
            skill = saved["skill"]
            restricted = methods._restrictions(state, revision)
            methods._qualified(state, revision)
            status = "active" if head == revision else "verified"
            folder = methods._folder(state, revision)
            key = _read(folder / "verification.json", {})["report"]
            report = _read(folder / "checks" / (key + ".json"), {})
            proof = {
                "checker": report["checker_id"],
                "cases": len(report["cases"]),
                "suite_digest": report["suite_digest"],
            }
        except SkillLibraryError as exc:
            status = "unverified" if str(exc) == "not_verified" else "blocked"
        if restricted:
            status = "restricted"
    old = ""
    if row.get("expected_head") and family.startswith("method::"):
        old = methods._manifest(state, row["expected_head"])["skill"]["body_markdown"]
    body = skill["body_markdown"]
    difference = "\n".join(
        unified_diff(
            old.splitlines(), body.splitlines(), fromfile="base", tofile="candidate", lineterm=""
        )
    )
    can_rollback = (status == "verified" and head and head != revision
                    and methods._manifest(state, head).get("expected_head") == revision)
    return {
        "can_rollback": bool(can_rollback),
        "id": row["id"],
        "name": skill["name"],
        "revision": revision,
        "family_id": family,
        "expected_head": row.get("expected_head"),
        "head": head,
        "status": status,
        "description": skill["description"][:400],
        "nodes": skill["applies_to_nodes"],
        "guard": skill.get("guard", {}),
        "dependencies": [d["id"] for d in skill.get("hard_dependencies", [])],
        "reasons": [r["reason"][:300] for r in restricted[-3:]],
        "proof": proof,
        "diff": difference[:8192],
        "truncated": len(difference) > 8192,
        "reasoning": str(row.get("reasoning", ""))[:500],
    }


def catalogue(state, offset=0):
    """Return one page. An untrusted proposal cannot prevent other reviews."""
    records = proposals._read_jsonl(proposals._kb_proposals_path(state))
    heads = methods._heads(state)
    rows = [
        r
        for r in reversed(records)
        if r.get("proposal_type") == "skill_candidate"
        and r.get("status") in {"pending", "accepted"}
    ]
    rows.sort(
        key=lambda r: (
            0 if r.get("status") == "pending" else 1 if r.get("revision") in heads.values() else 2
        )
    )
    items, unavailable = [], 0
    for row in rows[offset : offset + 20]:
        try:
            items.append(_describe(state, row, heads))
        except (OSError, KeyError, TypeError, ValueError):
            unavailable += 1
    return {
        "items": items,
        "unavailable": unavailable,
        "total": len(rows),
        "offset": offset,
        "has_more": offset + 20 < len(rows),
    }


def process(state: Any, request: dict) -> dict:
    action = request["action"]
    if action == "list":
        return catalogue(state, max(0, int(request.get("offset", 0))))
    revision = request["revision"]
    if action in {"accept", "reject"}:
        proposal_id = request["proposal_id"]
        with exclusive(proposals._inbox_lock(proposals._kb_proposals_path(state))):
            row, _, _ = proposals._find_proposal(state, proposal_id)
            if (
                not row
                or row.get("proposal_type") != "skill_candidate"
                or row.get("revision") != revision
            ):
                raise SkillLibraryError("configuration_changed")
            result = proposals._resolve_locked(
                state,
                proposal_id,
                "accepted" if action == "accept" else "rejected",
                request["reason"],
            )
        if result.get("status") != "success":
            raise SkillLibraryError("configuration_changed")
        return {"decision": result["decision"], "revision": revision}
    if action == "withdraw":
        methods.restrict_candidate(
            state, revision, condition={}, reason=request["reason"], actor_id=state.actor_id
        )
        return {"revision": revision, "status": "restricted"}
    if action in {"activate", "rollback"}:
        return methods.activate_candidate(
            state,
            revision,
            actor_id=state.actor_id,
            expected_head=request.get("expected_head"),
            rollback=action == "rollback",
        )
    raise SkillLibraryError("unknown_action")
