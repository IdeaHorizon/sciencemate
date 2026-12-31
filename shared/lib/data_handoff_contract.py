"""Typed Data <-> Experiment handoff contract (`data_handoff.v1`).

Separates child execution lifecycle (`completed`) from scientific dataset
materialization (`delivery_kind`, `satisfies_formal_spec`), binds every
attempt to an immutable request envelope, and distinguishes asset ownership
(`data` vs `experiment_runtime` vs `external_user`) (#1189, #1096).
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

HANDOFF_SCHEMA = "data_handoff.v1"
_FILE_REQUESTS = {"formal_input_preparation", "preprocessing_service_request"}

MATERIALIZATION_OWNERS = frozenset({
    "data",
    "experiment_runtime",
    "external_user",
})

DELIVERY_KINDS = frozenset({
    "dataset_materialized",
    "partial_dataset",
    "schema_only",
    "acquisition_plan",
    "needs_input",
    "externally_blocked",
    "fatal",
})

NON_MATERIALIZED_DELIVERY_KINDS = DELIVERY_KINDS - {"dataset_materialized"}


def canonical_digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_materialization_owner(raw: Any) -> str:
    val = str(raw or "data").strip().lower()
    if val in MATERIALIZATION_OWNERS:
        return val
    return "data"


def build_request_envelope(
    *,
    spec_id: str,
    spec_revision: int,
    dispatch_id: str,
    attempt_id: str,
    request_sha256: str,
    purpose: str = "",
    request_kind: str = "formal_input_preparation",
    required_assets: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    assets_out: list[dict[str, Any]] = []
    for asset in required_assets:
        if not isinstance(asset, Mapping):
            continue
        assets_out.append({
            "name": str(asset.get("name") or "").strip(),
            "format": str(asset.get("format") or "").strip(),
            "purpose": str(asset.get("purpose") or "").strip(),
            "materialization_owner": normalize_materialization_owner(asset.get("materialization_owner")),
        })
    return {
        "schema_version": HANDOFF_SCHEMA,
        "spec_id": str(spec_id).strip(),
        "spec_revision": int(spec_revision),
        "dispatch_id": str(dispatch_id).strip(),
        "attempt_id": str(attempt_id).strip(),
        "request_sha256": str(request_sha256).strip(),
        "request_kind": str(request_kind or "formal_input_preparation").strip(),
        "purpose": str(purpose or "").strip(),
        "required_assets": assets_out,
    }


def data_request_id(request: Mapping[str, Any]) -> str:
    """Keep the original Experiment ledger identity distinct from wire digests."""
    raw = json.dumps(request, ensure_ascii=False, sort_keys=True)
    return "data_request__" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def request_envelope(request: Mapping[str, Any], spec_id: str, revision: int = 1) -> dict:
    """Logical request shared across callers. Core owns each actual dispatch ID."""
    return build_request_envelope(
        spec_id=spec_id, spec_revision=revision,
        dispatch_id=f"{spec_id}:r{revision}", attempt_id="",
        request_sha256=canonical_digest(request),
        purpose=str(request.get("purpose") or ""),
        request_kind=str(request.get("request_kind") or "formal_input_preparation"),
        required_assets=request.get("required_assets") or (),
    )


def bind_coordinator_request(state, inputs: dict) -> dict | None:
    """Only an explicit file request against a readable frozen plan can be reused.

    Ordinary Data consultations still receive their original inputs. Never
    overwrite a caller's conflicting pin or attest to a supplied envelope.
    """
    from core.ledger import sha256_text

    aid = inputs.get("source_prereg_artifact_id")
    if (inputs.get("request_kind") != "formal_input_preparation"
            or inputs.get("scientific_parameters") != "frozen_prereg_only"
            or "handoff_envelope" in inputs or "spec" in inputs
            or not isinstance(inputs.get("required_assets"), list) or not inputs["required_assets"]
            or not isinstance(aid, str) or not aid.startswith("pre_registration__")):
        return None
    plan = state.read_deposited_artifact(aid)
    if (not plan or state.resolve_artifact_id(aid) != aid or plan["type"] != "pre_registration"
            or not plan["metadata"].get("frozen")
            or sha256_text(plan["content"]) != plan["content_hash"]):
        return None
    pins = {"source_prereg_version": plan["version"], "source_prereg_content_hash": plan["content_hash"]}
    if any(key in inputs and (type(inputs[key]) is not type(value) or inputs[key] != value)
           for key, value in pins.items()):
        return None
    request = {**inputs, **pins}
    return {**request, "spec": json.dumps(request, ensure_ascii=False, sort_keys=True),
            "handoff_envelope": request_envelope(request, data_request_id(request))}


def extract_request_envelope(node_inputs: Any) -> dict[str, Any] | None:
    if not isinstance(node_inputs, Mapping):
        return None
    env = node_inputs.get("handoff_envelope")
    if isinstance(env, Mapping) and env.get("schema_version") == HANDOFF_SCHEMA:
        return dict(env)
    return None


def is_structured_caller_data_request(node_inputs: Any) -> bool:
    if not isinstance(node_inputs, Mapping):
        return False
    if extract_request_envelope(node_inputs) is not None:
        return True
    return str(node_inputs.get("request_kind") or "").strip() in _FILE_REQUESTS


def _data_assets(envelope: Mapping[str, Any] | None) -> list[str]:
    return [
        str(asset.get("name") or "").strip()
        for asset in (envelope or {}).get("required_assets") or []
        if isinstance(asset, Mapping)
        and normalize_materialization_owner(asset.get("materialization_owner")) == "data"
    ]


def _asset_coverage(names: list[str], files: Sequence[Mapping[str, Any]]) -> list[dict]:
    """Bind requested path components to the writer's inventory, never by count.

    The delivery directory prefixes names with a digest. Use the source name
    for matching, and the delivered path for uniqueness. Keep host paths out
    of the receipt. file_index refers to the co-published manifest files.
    """
    candidates = []
    for index, item in enumerate(files):
        path = str(item.get("path") or "").replace("\\", "/")
        source = str(item.get("source_path") or path).replace("\\", "/")
        digest = str(item.get("sha256") or "").lower()
        if path and re.fullmatch("[0-9a-f]{64}", digest):
            candidates.append((index, path, source.split("/"), digest))

    coverage = []
    used = Counter()
    for name in names:
        parts = name.replace("\\", "/").split("/")
        row = {"name": name, "materialization_owner": "data", "status": "missing"}
        coverage.append(row)
        if any(part in {"", ".", ".."} for part in parts):
            continue
        matches = [(i, path, digest) for i, path, source, digest in candidates
                   if source[-len(parts):] == parts]
        if len(matches) != 1:
            if matches:
                row["status"] = "ambiguous"
            continue
        index, path, digest = matches[0]
        used[path] += 1
        row.update(status="matched", file_index=index, sha256=digest)

    for row in coverage:
        if row["status"] == "matched":
            path = str(files[row["file_index"]]["path"]).replace("\\", "/")
            if used[path] > 1:
                row["status"] = "ambiguous"
    return coverage


def _covers_request(names: list[str], receipt: Mapping[str, Any]) -> bool:
    rows = receipt.get("asset_coverage")
    count = receipt.get("materialized_file_count")
    if (not isinstance(rows, list) or len(rows) != len(names)
            or type(count) is not int or count < len(names)
            or receipt.get("missing_file_count") != 0):
        return False
    used = set()
    for name, row in zip(names, rows, strict=True):
        if (not isinstance(row, Mapping) or row.get("name") != name
                or row.get("materialization_owner") != "data" or row.get("status") != "matched"
                or not re.fullmatch("[0-9a-f]{64}", str(row.get("sha256") or ""))):
            return False
        index = row.get("file_index")
        if type(index) is not int or not 0 <= index < count or index in used:
            return False
        used.add(index)
    return True


def build_delivery_receipt(
    *,
    envelope: Mapping[str, Any] | None,
    child_run_id: str,
    outcome: str,
    files: Sequence[Mapping[str, Any]] = (),
    missing_files: Sequence[str] = (),
    requested_delivery_kind: str | None = None,
    summary: str = "",
) -> dict[str, Any]:
    """Mechanically compute delivery_kind & satisfies_formal_spec from observed bytes."""
    has_files = bool(files)
    names = _data_assets(envelope)
    coverage = _asset_coverage(names, files) if names else []
    gaps = sum(row["status"] != "matched" for row in coverage)
    # The same absent asset can also appear in the writer's failed attempts.
    missing_count = max(gaps, len(missing_files))
    has_missing = bool(missing_count)
    req_kind = str(requested_delivery_kind or "").strip()
    if req_kind not in DELIVERY_KINDS:
        req_kind = ""

    explicit_kind = bool(req_kind)
    if (envelope and envelope.get("request_kind") not in _FILE_REQUESTS
            and req_kind in {"", "dataset_materialized"}):
        req_kind = "schema_only"

    if req_kind == "dataset_materialized":
        if has_files and not has_missing and outcome == "success":
            delivery_kind = "dataset_materialized"
        elif has_files:
            delivery_kind = "partial_dataset"
        elif outcome == "failed":
            delivery_kind = "externally_blocked"
        else:
            delivery_kind = "schema_only"
    elif req_kind:
        delivery_kind = req_kind
    else:
        if outcome == "success" and has_files and not has_missing:
            delivery_kind = "dataset_materialized"
        elif has_files and (has_missing or outcome == "partial"):
            delivery_kind = "partial_dataset"
        elif outcome == "failed":
            delivery_kind = "externally_blocked"
        else:
            lowered = str(summary or "").lower()
            if any(tok in lowered for tok in ("acquisition", "download plan", "fetch plan", "获取方案", "下载方案")):
                delivery_kind = "acquisition_plan"
            else:
                delivery_kind = "schema_only"

    satisfies_formal_spec = (
        delivery_kind == "dataset_materialized"
        and outcome == "success"
        and has_files
        and not has_missing
    )

    receipt: dict[str, Any] = {
        "schema_version": HANDOFF_SCHEMA,
        "child_run_id": str(child_run_id or "").strip(),
        "delivery_kind": delivery_kind,
        "explicit_delivery_kind": explicit_kind,
        "satisfies_formal_spec": satisfies_formal_spec,
        "materialized_file_count": len(files),
        "missing_file_count": missing_count,
    }
    if names:
        receipt["asset_coverage"] = coverage
    if isinstance(envelope, Mapping):
        for key in (
            "spec_id",
            "spec_revision",
            "dispatch_id",
            "attempt_id",
            "request_sha256",
            "request_kind",
            "purpose",
        ):
            if key in envelope:
                receipt[key] = envelope[key]
    return receipt


def verify_delivery_receipt(
    envelope: Mapping[str, Any] | None,
    receipt: Mapping[str, Any] | None,
    *,
    expected_child_run_id: str | None = None,
) -> list[str]:
    """Verify echoed handoff identity & materialization status against the envelope."""
    errors: list[str] = []
    if not isinstance(receipt, Mapping):
        if envelope is not None:
            errors.append("data_handoff_receipt_missing")
        return errors
    if receipt.get("schema_version") != HANDOFF_SCHEMA:
        errors.append("data_handoff_schema_invalid")
    if expected_child_run_id and str(receipt.get("child_run_id") or "").strip() != str(expected_child_run_id).strip():
        errors.append("data_handoff_child_run_mismatch")
    if isinstance(envelope, Mapping):
        for key in ("spec_id", "spec_revision", "request_sha256"):
            if key in envelope and receipt.get(key) != envelope.get(key):
                errors.append(f"data_handoff_{key}_mismatch")
        for key in ("dispatch_id", "attempt_id"):
            if envelope.get(key) and receipt.get(key) != envelope.get(key):
                errors.append(f"data_handoff_{key}_mismatch")
        if envelope.get("purpose") and str(receipt.get("purpose") or "").strip() != str(envelope.get("purpose")).strip():
            errors.append("data_handoff_purpose_mismatch")
        names = _data_assets(envelope)
        if receipt.get("satisfies_formal_spec") is True and (
            (names and not _covers_request(names, receipt))
            or envelope.get("request_kind") not in _FILE_REQUESTS
        ):
            errors.append("data_handoff_asset_coverage_unverified")
    if receipt.get("delivery_kind") != "dataset_materialized":
        errors.append(f"data_handoff_not_materialized:{receipt.get('delivery_kind')}")
    if receipt.get("satisfies_formal_spec") is not True:
        errors.append("data_handoff_does_not_satisfy_formal_spec")
    return errors
