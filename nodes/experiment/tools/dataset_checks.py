"""Pure, receiver-side structural checks for a dataset package.

This module does not select an artifact, authorize its use, mutate run state, or
decide whether the package is scientifically suitable for a task.  Callers own
those decisions.  The helper only inspects the supplied artifact record and the
filesystem paths that record declares.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path, PureWindowsPath
from typing import Any

_ALIASES = {
    "package_path": ("package_path", "package_dir", "data_path", "path"),
    "manifest": ("manifest", "manifest_path"),
    "lineage": ("lineage",),
    "downstream_contract": ("downstream_contract",),
}

_LIMITATIONS = [
    "selection_and_authorization_not_evaluated",
    "manifest_json_shape_only",
    "lineage_and_downstream_contract_presence_only",
    "file_content_hashes_not_recomputed",
    "scientific_applicability_not_evaluated",
]


def _identity(record: Any) -> dict[str, Any]:
    if not isinstance(record, Mapping):
        return {}
    fields = {"artifact_id", "id", "type", "version", "content_hash"}
    return {
        key: value
        for key, value in record.items()
        if key in fields or str(key).startswith("produced_by")
    }


def _result(
    *,
    passed: bool,
    missing: list[str],
    undeclared: list[str],
    missing_assets: list[str],
    package_dir: str | None,
    manifest_path: str | None,
    artifact_identity: dict[str, Any],
) -> dict[str, Any]:
    return {
        "passed": passed,
        "missing_dataset_fields": missing,
        "undeclared_requested_assets": undeclared,
        "missing_requested_assets": missing_assets,
        "package_dir": package_dir,
        "manifest_path": manifest_path,
        "artifact_identity": artifact_identity,
        "limitations": list(_LIMITATIONS),
    }


def _request_pin(asset: Mapping[str, Any]) -> str:
    reference = asset.get("acquisition_reference")
    if not isinstance(reference, Mapping):
        return ""
    return str(reference.get("expected_sha256") or "").lower()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _exclude_shared_paths(bindings: dict[str, str], ambiguous: list[str]) -> None:
    """One resolved path cannot fill two slots. Different paths may have identical bytes."""
    counts = Counter(Path(path) for path in bindings.values())
    for name in list(bindings):
        if counts[Path(bindings[name])] > 1:
            ambiguous.append(name)
            del bindings[name]


def _inspect_file_delivery(record: Mapping[str, Any], view: Mapping[str, Any],
                           required_assets: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Consume the producer's actual byte inventory, not legacy review paperwork.

    `passed` here only describes readable files, their declared byte identities,
    and any requested filenames. It never upgrades unknown scientific checks.
    Source paths supply original names; only delivered paths supply bytes.
    """
    errors: list[str] = []
    files = view.get("files")
    if not isinstance(files, list) or not files:
        files = []
        errors.append("delivery_files_absent")
    observed = []
    candidates: list[tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]] = []
    for index, item in enumerate(files):
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str) or not item["path"]:
            errors.append(f"files[{index}].path_unusable")
            continue
        path = Path(item["path"]).expanduser()
        expected = str(item.get("sha256") or "").lower()
        fact: dict[str, Any] = {"path": str(path), "source_path": item.get("source_path"),
                                "sha256": expected, "hash_matches": False}
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            errors.append(f"files[{index}].sha256_unusable")
        try:
            if not path.is_file():
                raise FileNotFoundError(str(path))
            actual = _file_digest(path)
            fact.update(path=str(path.resolve()), actual_sha256=actual, bytes=path.stat().st_size,
                        hash_matches=actual == expected)
            if actual != expected:
                errors.append(f"files[{index}].sha256_mismatch")
            if isinstance(item.get("bytes"), int) and item["bytes"] != fact["bytes"]:
                fact["size_mismatch"] = True
                errors.append(f"files[{index}].size_mismatch")
        except OSError as exc:
            fact["read_error"] = type(exc).__name__
            errors.append(f"files[{index}].not_readable")
        observed.append(fact)
        source_parts = tuple(part for part in str(item.get("source_path") or "").replace(chr(92), "/").split("/") if part)
        delivered_parts = tuple(str(item["path"]).replace(chr(92), "/").split("/"))
        candidates.append((fact, source_parts, delivered_parts))
    bindings: dict[str, str] = {}
    missing_assets: list[str] = []
    undeclared: list[str] = []
    ambiguous: list[str] = []
    conflicting: list[str] = []
    requested = list(required_assets)
    external_owner_assets: list[dict[str, str]] = []
    for asset in requested:
        name = asset.get("name") if isinstance(asset, Mapping) else None
        if not isinstance(name, str) or not name:
            errors.append("required_asset_invalid")
            continue
        owner = str(asset.get("materialization_owner") or "data").strip().lower()
        if owner in {"experiment_runtime", "external_user"}:
            # Assets owned by experiment_runtime or external_user are not expected to
            # be materialized inside Data's delivery package (#1189).
            external_owner_assets.append({"name": name, "materialization_owner": owner})
            continue
        wanted = member_parts(name)
        if not wanted:
            errors.append("required_asset_invalid")
            continue
        matches = [fact for fact, original, actual in candidates
                   if (original or actual)[-len(wanted):] == wanted]
        if not matches:
            missing_assets.append(name)
            undeclared.append(name)
        elif len(matches) > 1:
            ambiguous.append(name)
        elif matches[0].get("hash_matches") and (
            (pin := _request_pin(asset)) and matches[0]["actual_sha256"] != pin
        ):
            errors.append("requested_sha256_mismatch:" + name)
            conflicting.append(name)
        elif matches[0].get("hash_matches") and not matches[0].get("size_mismatch"):
            bindings[name] = matches[0]["path"]
        else:
            missing_assets.append(name)
    _exclude_shared_paths(bindings, ambiguous)
    if not requested:
        # Names are conveniences only; retain the complete inventory when the
        # same basename occurs in different source directories.
        for fact, original, actual in candidates:
            name = (original or actual)[-1]
            matches = [row for row, src, dst in candidates if (src or dst)[-1] == name]
            if len(matches) == 1 and fact.get("hash_matches") and not fact.get("size_mismatch"):
                bindings[name] = fact["path"]
    manifest_value = view.get("manifest_path")
    manifest = Path(manifest_value).expanduser() if isinstance(manifest_value, str) else None
    parents = [str(Path(item["path"]).parent) for item in observed if item.get("hash_matches")]
    package = (str(manifest.resolve().parent) if manifest is not None and manifest.is_file()
               else os.path.commonpath(parents) if parents else None)
    handoff_receipt = view.get("data_handoff") if isinstance(view.get("data_handoff"), Mapping) else None
    if isinstance(handoff_receipt, Mapping):
        bound_formal = bool(handoff_receipt.get("spec_id")) or handoff_receipt.get("delivery_kind") in {
            "schema_only",
            "acquisition_plan",
            "needs_input",
            "externally_blocked",
            "fatal",
        }
        if bound_formal or handoff_receipt.get("explicit_delivery_kind"):
            if handoff_receipt.get("delivery_kind") != "dataset_materialized":
                errors.append(f"handoff_not_materialized:{handoff_receipt.get('delivery_kind')}")
            if handoff_receipt.get("satisfies_formal_spec") is not True:
                errors.append("handoff_does_not_satisfy_formal_spec")
    result = _result(passed=not errors and not missing_assets and not ambiguous,
        missing=errors, undeclared=undeclared, missing_assets=missing_assets,
        package_dir=package, manifest_path=str(manifest) if manifest is not None else None,
        artifact_identity=_identity(record))
    result.update(inspection_kind="data_file_identity", files=observed, file_bindings=bindings,
        ambiguous_requested_assets=ambiguous, external_owner_assets=external_owner_assets,
        conflicting_requested_assets=conflicting,
        delivery_kind=(handoff_receipt or {}).get("delivery_kind") or view.get("delivery_kind"),
        satisfies_formal_spec=(handoff_receipt or {}).get("satisfies_formal_spec"),
        data_handoff=dict(handoff_receipt) if isinstance(handoff_receipt, Mapping) else None,
        quality_status="unverified",
        scientific_verification="not_performed", task_fit="not_evaluated",
        producer_task_outcome=view.get("task_outcome"), findings=view.get("findings") or [],
        limitations=["file_hashes_and_requested_names_only", "scientific_applicability_not_evaluated",
                     "units_and_domain_checks_not_performed", "source_path_names_not_independent_provenance"])
    return result


def member_parts(value: Any) -> tuple[str, ...]:
    """Compare relative components from either producer OS, never glob patterns."""
    if not isinstance(value, str) or not value or "\0" in value or (os.name == "nt" and ":" in value):
        return ()
    if any(part in {"", ".", ".."} for part in value.replace("\\", "/").split("/")):
        return ()
    member = PureWindowsPath(value)
    return () if member.anchor else member.parts


def _declared_members(contract: Any) -> dict[str, set[tuple[str, ...]]]:
    """Match Data's file fields, not free text such as known_limitations."""
    if isinstance(contract, str):
        try:
            contract = json.loads(contract)
        except json.JSONDecodeError:
            pass
    by_leaf: dict[str, set[tuple[str, ...]]] = {}
    fields = ("files", "expected_files", "required_assets")
    groups = [contract.get(k) for k in fields] if isinstance(contract, Mapping) else [contract]
    for group in groups:
        items = group if isinstance(group, list) else [group]
        for item in items:
            if isinstance(item, Mapping):
                item = item.get("path") or item.get("name")
            if parts := member_parts(item):
                by_leaf.setdefault(parts[-1], set()).add(parts)
    return by_leaf


def _locate_members(package: Path, targets: dict[str, tuple[str, ...]],
                    errors: list[str]) -> dict[str, set[Path]]:
    """Use an explicit path first. A bare filename can also live in a unique stage."""
    found: dict[str, set[Path]] = {name: set() for name in targets}
    staged: dict[str, list[str]] = {}
    invalid: set[str] = set()

    def observe(name: str, path: Path) -> None:
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(package):
                errors.append("requested_file_outside_package:" + name)
                invalid.add(name)
            elif resolved.is_file():
                found[name].add(resolved)
        except (OSError, RuntimeError, ValueError):
            errors.append("requested_file_unreadable:" + name)
            invalid.add(name)

    for name, parts in targets.items():
        observe(name, package.joinpath(*parts))
        if not found[name] and name not in invalid and len(parts) == 1:
            staged.setdefault(parts[0], []).append(name)
    if staged:
        # One pass for all bare names. Don't follow linked directories or claim
        # that a staged match is unique after an incomplete scan.
        def incomplete(exc: OSError) -> None:
            raise exc

        try:
            for folder, dirs, files in os.walk(package, onerror=incomplete):
                here = Path(folder)
                dirs[:] = [d for d in dirs if (here / d).resolve() == here / d]
                for filename in staged.keys() & set(files):
                    for name in staged[filename]:
                        observe(name, here / filename)
        except (OSError, RuntimeError, ValueError):
            errors.append("requested_file_stage_scan_incomplete")
            for names in staged.values():
                invalid.update(names)
    for name in invalid:
        del found[name]
    return found


def inspect_dataset_package(
    record: Any,
    *,
    required_assets: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Inspect one already-selected dataset artifact and its package structure.

    ``required_assets`` is an optional, caller-owned list of validated asset
    declarations.  It narrows this mechanical presence check; it does not make
    this function the owner of task fit.  Legacy record aliases and staged
    package layouts match the existing Experiment dataset consumer.
    """
    artifact_identity = _identity(record)
    if record is None:
        return _result(
            passed=False,
            missing=["dataset_record_missing"],
            undeclared=[],
            missing_assets=[],
            package_dir=None,
            manifest_path=None,
            artifact_identity=artifact_identity,
        )
    if not isinstance(record, Mapping):
        return _result(
            passed=False,
            missing=["dataset_record_invalid"],
            undeclared=[],
            missing_assets=[],
            package_dir=None,
            manifest_path=None,
            artifact_identity=artifact_identity,
        )
    if record.get("type") != "dataset":
        return _result(
            passed=False,
            missing=["dataset_type_invalid"],
            undeclared=[],
            missing_assets=[],
            package_dir=None,
            manifest_path=None,
            artifact_identity=artifact_identity,
        )

    metadata = record.get("metadata")
    view = dict(metadata) if isinstance(metadata, Mapping) else {}
    try:
        content = json.loads(record.get("content") or "{}")
        if isinstance(content, dict):
            for key, value in content.items():
                view.setdefault(key, value)
    except (TypeError, json.JSONDecodeError):
        pass

    if view.get("record") == "data_file_delivery" and view.get("schema_version") == 1:
        return _inspect_file_delivery(record, view, required_assets)

    missing = [
        field
        for field, aliases in _ALIASES.items()
        if not any(view.get(alias) not in (None, "", [], {}) for alias in aliases)
    ]

    package_value = next(
        (view.get(alias) for alias in _ALIASES["package_path"] if view.get(alias)),
        None,
    )
    package_path: Path | None = None
    package_dir: str | None = None
    if not isinstance(package_value, str):
        missing.append("package_path_not_usable")
    else:
        candidate = Path(package_value).expanduser()
        if not candidate.is_dir():
            missing.append("package_path_not_found_or_not_directory")
        else:
            package_path = candidate.resolve()
            package_dir = str(package_path)

    manifest_value = next(
        (view.get(alias) for alias in _ALIASES["manifest"] if view.get(alias)),
        None,
    )
    manifest_path: str | None = None
    manifest_candidate = (
        Path(manifest_value).expanduser() if isinstance(manifest_value, str) else None
    )
    if manifest_candidate is None or not manifest_candidate.is_file():
        missing.append("manifest_path_not_found")
    else:
        # Preserve the existing consumer's observable alias value.  Unlike the
        # package directory, the legacy delivery record did not canonicalize
        # this path before persisting it.
        manifest_path = str(manifest_value)
        try:
            manifest = json.loads(manifest_candidate.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                missing.append("manifest_not_an_object")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            missing.append("manifest_not_readable_json")

    declared = _declared_members(view.get("downstream_contract"))
    targets: dict[str, tuple[str, ...]] = {}
    pins: dict[str, str] = {}
    undeclared: list[str] = []
    ambiguous: list[str] = []
    external: list[dict[str, str]] = []
    for asset in required_assets:
        name = asset.get("name") if isinstance(asset, Mapping) else None
        parts = member_parts(name)
        if not parts:
            missing.append("requested_file_outside_package:" + name if isinstance(name, str) and name
                           else "required_asset_invalid")
            continue
        owner = str(asset.get("materialization_owner") or "data").strip().lower()
        if owner in {"experiment_runtime", "external_user"}:
            external.append({"name": name, "materialization_owner": owner})
            continue
        matches = [path for path in declared.get(parts[-1], ()) if path[-len(parts):] == parts]
        if len(matches) > 1:
            ambiguous.append(name)
            continue
        if not matches:
            undeclared.append(name)
            continue
        targets[name] = matches[0]
        if pin := _request_pin(asset):
            pins[name] = pin

    # Never infer access to an unlisted member from a caller-supplied path.
    # Keep missing_requested_assets compatible with package-level callers.
    missing_assets = list(undeclared)
    observed: dict[str, str] = {}
    conflicting: list[str] = []
    if package_path is not None:
        for name, candidates in _locate_members(package_path, targets, missing).items():
            if not candidates:
                missing_assets.append(name)
            elif len(candidates) > 1:
                ambiguous.append(name)
            else:
                observed[name] = str(next(iter(candidates)))
        _exclude_shared_paths(observed, ambiguous)
        for name, expected in pins.items():
            if name not in observed:
                continue
            try:
                if _file_digest(Path(observed[name])) == expected:
                    continue
            except OSError:
                missing.append("requested_file_unreadable:" + name)
            else:
                conflicting.append(name)
                missing.append("requested_sha256_mismatch:" + name)
            del observed[name]

    result = _result(
        passed=not missing and not undeclared and not missing_assets and not ambiguous,
        missing=missing,
        undeclared=undeclared,
        missing_assets=missing_assets,
        package_dir=package_dir,
        manifest_path=manifest_path,
        artifact_identity=artifact_identity,
    )
    if pins:
        result["conflicting_requested_assets"] = conflicting
        result["limitations"] = [
            item for item in result["limitations"] if item != "file_content_hashes_not_recomputed"
        ] + ["only_requested_pins_checked"]
    if ambiguous:
        result["ambiguous_requested_assets"] = ambiguous
    if targets or undeclared or ambiguous or external:
        result["declared_member_paths"] = observed
    if external:
        result["external_owner_assets"] = external
    return result
