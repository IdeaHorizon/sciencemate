"""Workspace-scoped method proposals and immutable, untrusted drafts.

Approving a project proposal never publishes it to a registry. Families use
the decision contract, not the name or the number of runs. The caller must
already have authorized access to the supplied State.
"""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from datetime import UTC
from pathlib import Path
from typing import Any

import yaml

from core.naming import canonical_node_type
from core.skill_library import SkillLibraryError, _read, _write, validate_bundle
from core.skill_registry import all_skills, matching
from shared.lib.private_files import mkdir_private

MAX_PENDING = 20
MAX_PER_RUN = 3
_KEYS = frozenset(
    {
        "name",
        "description",
        "body_markdown",
        "applies_to_nodes",
        "applies_when",
        "tools_used",
        "expected_outcome",
        "relevant_concepts",
        "contract",
        "guard",
        "hard_dependencies",
    }
)


def digest(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _root(state: Any) -> Path:
    # The write controller (activation, approvals) must not live in commit-able
    # research files. A copied workspace cannot inherit another one's authority.
    from core.review_receipts import scope_key

    project = getattr(state, "project_root", None)
    # Keep the controller outside *all* project roots, including a project
    # whose literal id is "method-library". Like skill-library this belongs
    # to the parent directory of HARNESS_FRAMEWORK_PROJECTS_HOME.
    base = Path(project).parent.parent if project else Path(state.root)
    root = base / "method-library" / scope_key(state)
    if root.resolve() != base.resolve() / "method-library" / root.name:
        raise SkillLibraryError("unsafe_path")
    return root


def _line(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SkillLibraryError("invalid_skill")
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _string_list(value: Any, *, required: bool = False) -> list[str]:
    if (
        not isinstance(value, list)
        or (required and not value)
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        raise SkillLibraryError("invalid_skill")
    return list(dict.fromkeys(item.strip() for item in value))


def _contract(raw: Any) -> dict:
    if not isinstance(raw, dict) or set(raw) != {"intent", "inputs", "outputs", "checks"}:
        raise SkillLibraryError("invalid_contract")
    return {
        "intent": _line(raw["intent"]),
        **{
            key: sorted({_line(s) for s in _string_list(raw[key], required=True)})
            for key in ("inputs", "outputs", "checks")
        },
    }


def _markdown(skill: dict) -> bytes:
    # Never accept status, executable instructions or always_load as frontmatter.
    metadata = {
        k: v
        for k, v in skill.items()
        if k not in {"body_markdown", "contract", "hard_dependencies", "guard"}
    }
    header = yaml.safe_dump({**metadata, "status": "proposed"}, allow_unicode=True)
    return ("---\n" + header + "---\n" + skill["body_markdown"] + "\n").encode()


def _conditions(raw: Any) -> dict[str, str | int | float | bool]:
    if not isinstance(raw, dict) or not all(
        isinstance(k, str)
        and k
        and (
            (isinstance(v, str) and v.strip())
            or type(v) in (int, bool)
            or (type(v) is float and math.isfinite(v))
        )
        for k, v in raw.items()
    ):
        raise SkillLibraryError("invalid_conditions")
    return raw


def _normalize(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise SkillLibraryError("invalid_skill")
    skill = {k: v for k, v in raw.items() if k in _KEYS}
    for key in ("name", "description", "body_markdown"):
        if not isinstance(skill.get(key), str) or not skill[key].strip():
            raise SkillLibraryError("missing_" + key)
        skill[key] = skill[key].strip()
    if "expected_outcome" in skill and not isinstance(skill["expected_outcome"], str):
        raise SkillLibraryError("invalid_skill")
    for key in ("applies_when", "tools_used", "relevant_concepts", "applies_to_nodes"):
        skill[key] = _string_list(skill.get(key, []))
    skill["applies_to_nodes"] = sorted({canonical_node_type(n) for n in skill["applies_to_nodes"]})
    if "contract" in skill:
        skill["contract"] = _contract(skill["contract"])
    skill["guard"] = _conditions(skill.get("guard", {}))
    deps = skill.get("hard_dependencies", [])
    if not isinstance(deps, list) or not all(
        isinstance(d, dict)
        and set(d) == {"entity", "id", "digest"}
        and all(isinstance(v, str) and v for v in d.values())
        for d in deps
    ):
        raise SkillLibraryError("invalid_dependencies")
    validate_bundle({"SKILL.md": _markdown(skill)})
    return skill


def _group(skill: dict) -> str:
    return "method::" + digest(skill.get("contract") or {"legacy_name": _line(skill["name"])})


def _revision(skill: dict) -> str:
    # Renames alone never add a revision.
    return digest([_group(skill), {k: v for k, v in skill.items() if k != "name"}])


def _heads(state: Any) -> dict:
    return _read(_root(state) / "active.json", {})


def plan_proposal(state: Any, record: dict, rows: list[dict]) -> dict | None:
    """Called inside the inbox lock. A return value means do not append."""
    extra = record["extra"]
    skill = _normalize(extra.get("skill"))
    if len(json.dumps(extra, ensure_ascii=False).encode()) > 256 * 1024:
        raise SkillLibraryError("proposal_too_large")
    family = _group(skill)
    revision = _revision(skill)
    heads = _heads(state)
    head = heads.get(family)
    expected = extra.get("expected_head")
    existing = all_skills()
    registered = matching(existing, skill["name"])
    if not registered and skill["applies_to_nodes"] and not skill.get("hard_dependencies"):
        # A renamed copy of a shipped procedure is not a second method.
        # Only suggest a replacement that covers every requested node.
        from core.skill_registry import _is_visible_to

        registered = [
            original
            for original in existing
            if (original.origin == "framework" or original.origin.startswith("node:"))
            and original.status != "deprecated"
            and skill["body_markdown"] == original.body_markdown.strip()
            and all(_is_visible_to(original, node) for node in skill["applies_to_nodes"])
        ]
    if registered:
        if len(registered) != 1:
            raise SkillLibraryError("ambiguous_skill")
        original = registered[0]
        if skill["body_markdown"] == original.body_markdown.strip():
            return {
                "status": "success",
                "layer": "skill",
                "action": "unchanged",
                "family_id": original.skill_id,
                "revision": original.revision,
                "deduplicated": True,
            }
        if expected != original.revision:
            raise SkillLibraryError("技能已存在，请提交基于当前 revision 的补丁")
        # Built-in changes remain proposals for the owning repository.
        family = original.skill_id
    elif revision == head:
        return {
            "status": "success",
            "layer": "skill",
            "action": "unchanged",
            "family_id": family,
            "revision": revision,
            "deduplicated": True,
        }
    elif expected != head:
        raise SkillLibraryError("configuration_changed")
    extra["skill"] = skill
    record.update(
        family_id=family,
        revision=revision,
        expected_head=expected,
        target_entity="skill",
        target_id=family,
    )
    candidates = [r for r in rows if r.get("proposal_type") == "skill_candidate"]
    pending = [r for r in candidates if r.get("status") == "pending"]
    for r in reversed(candidates):
        if r.get("family_id") != family:
            continue
        common = {"proposal_id": r["id"], "layer": "skill", "family_id": family}
        if r.get("revision") == revision:
            return {
                **common,
                "status": "success",
                "deduplicated": True,
                "action": "unchanged",
                "revision": revision,
                "review_status": r["status"],
            }
        if r.get("status") == "pending":
            # Never silently overwrite a competing patch. A human must reject
            # the pending proposal and resubmit a reconciled version.
            return {**common, "status": "error", "error": "conflicting_patch"}
    if (
        len(pending) >= MAX_PENDING
        or sum(r.get("proposed_by_run_id") == state.run_id for r in candidates) >= MAX_PER_RUN
    ):
        return {"status": "error", "error": "skill_review_budget", "deferred": True}
    return None


def save_draft(state: Any, proposal: dict) -> dict:
    skill = _normalize(proposal["extra"]["skill"])
    revision = _revision(skill)
    family = proposal.get("family_id") or _group(skill)
    if family.startswith("method::") and (
        family != _group(skill) or _heads(state).get(family) != proposal.get("expected_head")
    ):
        raise SkillLibraryError("configuration_changed")
    if proposal.get("revision", revision) != revision:
        raise SkillLibraryError("revision_mismatch")
    folder = _root(state) / "drafts" / revision
    mkdir_private(folder)
    manifest = {
        "schema_version": 1,
        "revision": revision,
        "family_id": family,
        "expected_head": proposal.get("expected_head"),
        "skill": skill,
        "proposal_id": proposal["id"],
        "author_run": proposal["proposed_by_run_id"],
    }
    path = folder / "SKILL.md"
    previous = _read(folder / "manifest.json", None)
    if previous is None:
        path.write_bytes(_markdown(skill))
        _write(folder / "manifest.json", manifest)
    elif previous != manifest or path.read_bytes() != _markdown(skill):
        raise SkillLibraryError("revision_mismatch")
    return {
        "wrote_skill_md": str(path),
        "family_id": family,
        "revision": revision,
        "verification": "unverified",
        "scope": "project",
        "enabled": False,
    }


# Only trusted application services and test executors can call the following
# operations. None of them is exposed as an agent tool. An extra field on a
# proposal cannot create an evaluation receipt or confer a project binding.
def _folder(state: Any, revision: str) -> Path:
    from core.skill_library import _REVISION, _identifier

    return _root(state) / "drafts" / _identifier(revision, _REVISION)


def _manifest(state: Any, revision: str) -> dict:
    folder = _folder(state, revision)
    manifest = _read(folder / "manifest.json", None)
    if not isinstance(manifest, dict):
        raise SkillLibraryError("skill_not_found")
    skill = _normalize(manifest["skill"])
    if (
        _revision(skill) != revision
        or manifest.get("revision") != revision
        or (folder / "SKILL.md").read_bytes() != _markdown(skill)
    ):
        raise SkillLibraryError("revision_mismatch")
    if _group(skill) != manifest["family_id"]:
        raise SkillLibraryError("owner_review_required")
    return manifest


def _actor(state: Any, actor_id: str) -> None:
    actor = getattr(state, "actor_id", None)
    if (
        not actor_id
        or not str(actor_id).strip()
        or (actor and str(actor) != actor_id)
        or not getattr(state, "project_id", None)
    ):
        raise SkillLibraryError("owner_review_required")


def _audit(state: Any, operation: str, revision: str, **fields: Any) -> None:
    from datetime import datetime

    root = _root(state)
    with (root / "changes.jsonl").open("a", encoding="utf-8") as stream:
        stamp = datetime.now(UTC).isoformat()
        stream.write(
            json.dumps(
                {"at": stamp, "operation": operation, "revision": revision, **fields},
                ensure_ascii=False,
            )
            + "\n"
        )


def _check_prerequisites(state: Any, skill: dict) -> None:
    from core.knowledge_retrieval import effective_views, is_current
    from core.loader import list_harnesses, load_harness
    from shared.tools.library.skill_tools import _referenced_unknown_tools

    if "contract" not in skill or not skill["applies_to_nodes"]:
        raise SkillLibraryError("missing_contract_or_nodes")
    if _referenced_unknown_tools(skill["body_markdown"]):
        raise SkillLibraryError("unknown_tools")
    from core.summarizer import estimate_text_tokens

    if estimate_text_tokens(skill["body_markdown"]) > 2000:
        raise SkillLibraryError("method_body_budget")
    if not set(skill["applies_to_nodes"]) <= set(list_harnesses()):
        raise SkillLibraryError("invalid_nodes")
    for node in skill["applies_to_nodes"]:
        if not set(skill["tools_used"]).issubset(load_harness(node).tools):
            raise SkillLibraryError("unavailable_tools")
    for ref in skill.get("hard_dependencies", []):
        if ref["entity"] not in {"claims", "chunks", "concepts"}:
            raise SkillLibraryError("unsupported_dependency")
        record = state.get_kb_record(ref["entity"], ref["id"])
        if not record or digest(record) != ref["digest"]:
            raise SkillLibraryError("stale_dependency")
        if ref["entity"] == "claims":
            from core.scientific_questions import claim_use

            if not claim_use(state, record, conditions=skill.get("guard"))["allowed"]:
                raise SkillLibraryError("unverified_dependency")
            continue
        record = effective_views(state, ref["entity"], [record])[0]
        if (
            not is_current(record)
            or (record.get("research_judgment") or {}).get("status", "supported") != "supported"
        ):
            raise SkillLibraryError("invalid_dependency")


def verify_candidate(
    state: Any, revision: str, *, cases: list[dict], checker_id: str, check: Any
) -> dict:
    """Run trusted, held-out checks. Never execute a candidate-supplied script.

    The verifier receives only the inputs and method, never the grading target.
    Repeated input or copied lineage cannot satisfy independent transfer slots.
    The caller owns provenance and must isolate the real test executor.
    """
    from copy import deepcopy

    from shared.lib.filelock import exclusive

    manifest = _manifest(state, revision)
    skill = manifest["skill"]
    _check_prerequisites(state, skill)
    if not callable(check) or not checker_id or checker_id == manifest["author_run"]:
        raise SkillLibraryError("independent_checker_required")
    facts, inputs, transfers = [], set(), []
    for case in cases:
        if not isinstance(case, dict) or not {"kind", "input", "expected"} <= case.keys():
            raise SkillLibraryError("invalid_evaluation_case")
        fingerprint = digest(case["input"])
        if fingerprint in inputs:
            raise SkillLibraryError("duplicate_case")
        inputs.add(fingerprint)
        if case["kind"] == "transfer":
            family, batch = case.get("project_family"), case.get("batch")
            if not family or not batch or str(family) == str(state.project_id):
                raise SkillLibraryError("invalid_transfer")
            transfers.append((_line(family), _line(batch)))
        facts.append({"kind": case["kind"], "digest": digest(case)})
    if not {"positive", "negative", "boundary", "transfer"} <= {r["kind"] for r in facts}:
        raise SkillLibraryError("incomplete_evaluation")
    if len({f for f, b in transfers}) < 2 or len({b for f, b in transfers}) < 2:
        raise SkillLibraryError("insufficient_transfer")
    for row, case in zip(facts, cases):
        observed = check({"input": deepcopy(case["input"])}, deepcopy(skill))
        row.update(
            result_digest=digest(observed), passed=digest(observed) == digest(case["expected"])
        )
    report = {
        "revision": revision,
        "manifest_digest": digest(manifest),
        "checker_id": checker_id,
        "suite_digest": digest(cases),
        "cases": facts,
        "passed": all(row["passed"] for row in facts),
    }
    with exclusive(_root(state) / ".lock"):
        if manifest != _manifest(state, revision):
            raise SkillLibraryError("revision_mismatch")
        _check_prerequisites(state, skill)
        folder = _folder(state, revision)
        _write(folder / "checks" / (digest(report) + ".json"), report)
        _write(folder / "verification.json", {"report": digest(report)})
        _audit(
            state,
            "verify",
            revision,
            checker_id=checker_id,
            report=digest(report),
            passed=report["passed"],
        )
    return report


def _qualified(state: Any, revision: str) -> dict:
    from core.skill_library import _REVISION, _identifier

    manifest = _manifest(state, revision)
    folder = _folder(state, revision)
    pointer = _read(folder / "verification.json", {})
    if not pointer:
        raise SkillLibraryError("not_verified")
    key = _identifier(pointer.get("report"), _REVISION)
    receipt = _read(folder / "checks" / (key + ".json"), {})
    if (
        not receipt.get("passed")
        or digest(receipt) != key
        or receipt.get("manifest_digest") != digest(manifest)
    ):
        raise SkillLibraryError("not_verified")
    _check_prerequisites(state, manifest["skill"])
    return manifest


def _restrictions(state: Any, revision: str) -> list:
    return _read(_folder(state, revision) / "restrictions.json", [])


def _blocked(state: Any, revision: str, conditions: dict) -> bool:
    # Unknown conditions never defeat an exclusion. At least one proven
    # mismatch is necessary to show that this run lies outside a restriction.
    return any(
        not any(k in conditions and conditions[k] != value for k, value in r["condition"].items())
        for r in _restrictions(state, revision)
    )


def restrict_candidate(
    state: Any, revision: str, *, condition: dict, reason: str, actor_id: str
) -> dict:
    """Permanently restrict the affected revision. An empty condition is global."""
    from shared.lib.filelock import exclusive

    _actor(state, actor_id)
    _line(reason)
    restriction = {"condition": _conditions(condition), "reason": reason, "actor_id": actor_id}
    with exclusive(_root(state) / ".lock"):
        _manifest(state, revision)
        rows = _restrictions(state, revision)
        if not any(row["condition"] == condition for row in rows):
            _write(_folder(state, revision) / "restrictions.json", [*rows, restriction])
            _audit(state, "restrict", revision, **restriction)
    return restriction


def activate_candidate(
    state: Any, revision: str, *, expected_head: str | None, actor_id: str, rollback: bool = False
) -> dict:
    """Explicit project activation, never a global publication or silent replacement."""
    from shared.lib.filelock import exclusive

    _actor(state, actor_id)
    root = _root(state)
    with exclusive(root / ".lock"):
        manifest = _qualified(state, revision)
        family, skill = manifest["family_id"], manifest["skill"]
        heads = _heads(state)
        if heads.get(family) != expected_head:
            raise SkillLibraryError("configuration_changed")
        if rollback:
            if not expected_head or _manifest(state, expected_head)["expected_head"] != revision:
                raise SkillLibraryError("invalid_rollback")
        elif manifest["expected_head"] != expected_head:
            raise SkillLibraryError("configuration_changed")
        if _blocked(state, revision, {}):
            raise SkillLibraryError("restricted_revision")
        if expected_head and not rollback:
            old = _manifest(state, expected_head)["skill"]
            if (
                not set(skill["applies_to_nodes"]) <= set(old["applies_to_nodes"])
                or not old["guard"].items() <= skill["guard"].items()
            ):
                raise SkillLibraryError("scope_expansion")
        other = [_manifest(state, rev)["skill"] for key, rev in heads.items() if key != family]
        if matching(all_skills(), skill["name"]) or any(s["name"] == skill["name"] for s in other):
            raise SkillLibraryError("ambiguous_skill")
        if any(
            sum(node in s["applies_to_nodes"] for s in other) >= 20
            for node in skill["applies_to_nodes"]
        ):
            raise SkillLibraryError("active_skill_budget")
        _write(root / "active.json", {**heads, family: revision})
        _audit(
            state,
            "rollback" if rollback else "activate",
            revision,
            actor_id=actor_id,
            expected_head=expected_head,
            family_id=family,
        )
    return {"family_id": family, "revision": revision, "previous_revision": expected_head}


def export_method(
    state: Any, revision: str, *, actor_id: str, redacted: dict, expected_digest: str
) -> dict:
    """Transfer explicitly reviewed text only. The caller must authorize release.

    Redaction is a separate human decision signed against the exact exported
    payload. This function never exports examples, source IDs, grants or proofs.
    """
    from copy import deepcopy

    from shared.lib.filelock import exclusive

    _actor(state, actor_id)
    redacted = deepcopy(redacted)
    if not isinstance(redacted, dict) or digest(redacted) != expected_digest:
        raise SkillLibraryError("revision_mismatch")
    allowed = {
        "name",
        "description",
        "body_markdown",
        "contract",
        "applies_to_nodes",
        "tools_used",
        "guard",
    }
    if redacted.keys() - allowed:
        raise SkillLibraryError("private_export_fields")
    method = _normalize(redacted)
    with exclusive(_root(state) / ".lock"):
        manifest = _qualified(state, revision)
        family, skill = manifest["family_id"], manifest["skill"]
        if _heads(state).get(family) != revision or _restrictions(state, revision):
            raise SkillLibraryError("inactive_revision")
        if (
            skill.get("hard_dependencies")
            or not method["applies_to_nodes"]
            or _group(method) != family
            or not set(method["applies_to_nodes"]) <= set(skill["applies_to_nodes"])
            or not set(method["tools_used"]) <= set(skill["tools_used"])
            or not skill["guard"].items() <= method["guard"].items()
        ):
            raise SkillLibraryError("private_or_expanded_method")
        _audit(state, "export", revision, actor_id=actor_id, redacted_digest=expected_digest)
    return {
        "schema_version": 1,
        "family_id": family,
        "source_revision": revision,
        "skill": redacted,
        "digest": expected_digest,
        "requires_revalidation": True,
    }


def _pinned_heads(state: Any, root: Path, *, inspect_only: bool = False) -> dict:
    """A run may reference a controller-issued snapshot, never authorize one.

    Each run can write inside its own folder. Keep a digest of its exact
    nonempty grant outside the sandbox. A snapshot from a sibling run, or
    a verified revision that has never been activated, cannot substitute.
    """
    from contextlib import nullcontext

    from shared.lib.filelock import exclusive

    path = Path(state.root) / "method_snapshot.json"
    key = digest([state.run_id, state.node_type])
    grant = root / "grants" / (key + ".json")
    with nullcontext() if inspect_only else exclusive(path.with_suffix(".lock")):
        snapshot = _read(path, None)
        if snapshot is None:
            if grant.exists():
                raise SkillLibraryError("missing_method_snapshot")
            if inspect_only:
                # Inspecting a graph must never create a grant or pin a run.
                return _heads(state)
            snapshot = {"scope": root.name, "heads": _heads(state)}
            if snapshot["heads"]:
                _write(grant, digest(snapshot))
            _write(path, snapshot)
        if not isinstance(snapshot, dict) or snapshot.get("scope") != root.name:
            raise SkillLibraryError("invalid_method_scope")
        heads = snapshot.get("heads")
        if not isinstance(heads, dict) or heads and _read(grant, None) != digest(snapshot):
            raise SkillLibraryError("invalid_method_grant")
        return heads


def available_methods(state: Any, node_type: str | None, *, current_only: bool = False) -> list:
    """Resolve a run's private project pointers and enforce current restrictions."""
    from core.skill_registry import Skill

    if not getattr(state, "project_id", None) or not getattr(state, "project_root", None):
        return []
    if node_type != state.node_type:
        return []
    try:
        root = _root(state)
        heads = _pinned_heads(state, root, inspect_only=current_only)
        if current_only:
            # A running procedure can be pinned to a previous revision, but
            # that is not authority to link it to a new scientific method.
            active = _heads(state)
            heads = {key: rev for key, rev in heads.items() if active.get(key) == rev}
    except (OSError, ValueError) as exc:
        if not current_only:
            state.append_transcript("skill_unavailable", reason=str(exc))
        return []
    conditions = _conditions(state.hook_state.get("skill_conditions", {}))
    result = []
    for family, revision in sorted(heads.items()):
        try:
            manifest = _qualified(state, revision)
            skill = manifest["skill"]
            if family != manifest["family_id"] or node_type not in skill["applies_to_nodes"]:
                continue
            if any(d["entity"] == "claims" for d in skill.get("hard_dependencies", [])):
                from core.knowledge_retrieval import compare_conditions

                if compare_conditions(skill["guard"], conditions)["status"] != "exact":
                    continue
            if (
                not skill["guard"].items() <= conditions.items()
                or any(
                    isinstance(v, bool) != isinstance(conditions[k], bool)
                    for k, v in skill["guard"].items()
                )
                or _blocked(state, revision, conditions)
            ):
                continue
            result.append(
                Skill(
                    **{
                        k: v
                        for k, v in skill.items()
                        if k not in {"guard", "contract", "hard_dependencies"}
                    },
                    family_id=family,
                    revision=revision,
                    origin="method",
                    status="validated",
                )
            )
        except (KeyError, OSError, ValueError) as exc:
            if not current_only:
                state.append_transcript(
                    "skill_unavailable",
                    revision=revision,
                    family_id=family,
                    reason=type(exc).__name__,
                )
    return result
