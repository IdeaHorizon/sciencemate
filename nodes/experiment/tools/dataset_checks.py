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
from collections.abc import Iterable, Mapping
from pathlib import Path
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
        wanted = tuple(name.replace(chr(92), "/").split("/"))
        matches = [fact for fact, original, actual in candidates
                   if original[-len(wanted):] == wanted or actual[-len(wanted):] == wanted]
        if not matches:
            missing_assets.append(name)
            undeclared.append(name)
        elif len({fact["path"] for fact in matches}) > 1:
            ambiguous.append(name)
        elif matches[0].get("hash_matches") and (
            (pin := _request_pin(asset)) and matches[0]["actual_sha256"] != pin
        ):
            errors.append("requested_sha256_mismatch:" + name)
            conflicting.append(name)
        elif matches[0].get("hash_matches"):
            bindings[name] = matches[0]["path"]
        else:
            missing_assets.append(name)
    if not requested:
        # Names are conveniences only; retain the complete inventory when the
        # same basename occurs in different source directories.
        for fact, original, actual in candidates:
            name = (original or actual)[-1]
            matches = [row for row, src, dst in candidates if (src or dst)[-1] == name]
            if len(matches) == 1 and fact.get("hash_matches"):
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

    contract = view.get("downstream_contract")
    if isinstance(contract, str):
        try:
            contract = json.loads(contract)
        except json.JSONDecodeError:
            pass
    contract_text = (
        json.dumps(contract, ensure_ascii=False, sort_keys=True)
        if isinstance(contract, dict | list)
        else str(contract or "")
    )

    asset_names: list[str] = []
    pins: dict[str, str] = {}
    for asset in required_assets:
        name = asset.get("name") if isinstance(asset, Mapping) else None
        if isinstance(name, str) and name:
            asset_names.append(name)
            if pin := _request_pin(asset):
                pins[name] = pin
        else:
            missing.append("required_asset_invalid")

    undeclared = [name for name in asset_names if name not in contract_text]
    missing_assets: list[str] = []
    conflicting: list[str] = []
    ambiguous: list[str] = []
    if package_path is not None:
        for name in asset_names:
            direct = package_path / name
            if name in pins:
                # Legacy staged packages have no byte inventory. Resolve the exact
                # requested suffix inside this package before comparing a pin.
                try:
                    selected = {direct.resolve()} if direct.is_file() else {
                        path.resolve() for path in package_path.rglob(Path(name).name)
                        if path.is_file() and path.parts[-len(Path(name).parts):] == Path(name).parts
                    }
                    if not selected:
                        missing_assets.append(name)
                    elif len(selected) != 1:
                        ambiguous.append(name)
                    else:
                        target = selected.pop()
                        if not target.is_relative_to(package_path):
                            missing.append("requested_file_outside_package:" + name)
                        elif _file_digest(target) != pins[name]:
                            conflicting.append(name)
                            missing.append("requested_sha256_mismatch:" + name)
                except (OSError, RuntimeError, ValueError):
                    missing.append("requested_file_unreadable:" + name)
                continue
            # Preserve the existing consumer's staged-directory compatibility:
            # a requested basename may live below a declared stage directory.
            found = direct.is_file() or any(
                candidate.is_file()
                for candidate in package_path.rglob(Path(name).name)
            )
            if not found:
                missing_assets.append(name)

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
        result.update(conflicting_requested_assets=conflicting, ambiguous_requested_assets=ambiguous)
        result["limitations"] = [
            item for item in result["limitations"] if item != "file_content_hashes_not_recomputed"
        ] + ["only_requested_pins_checked"]
    return result
