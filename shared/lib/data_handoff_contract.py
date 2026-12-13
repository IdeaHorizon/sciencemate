"""Typed Data <-> Experiment handoff contract (`data_handoff.v1`).

Separates child execution lifecycle (`completed`) from scientific dataset
materialization (`delivery_kind`, `satisfies_formal_spec`), binds every
attempt to an immutable request envelope, and distinguishes asset ownership
(`data` vs `experiment_runtime` vs `external_user`) (#1189, #1096).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

HANDOFF_SCHEMA = "data_handoff.v1"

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
    return str(node_inputs.get("request_kind") or "").strip() in {
        "formal_input_preparation",
        "preprocessing_service_request",
    }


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
    has_missing = bool(missing_files)
    req_kind = str(requested_delivery_kind or "").strip()
    if req_kind not in DELIVERY_KINDS:
        req_kind = ""

    data_owned_assets = []
    if isinstance(envelope, Mapping):
        data_owned_assets = [
            a for a in (envelope.get("required_assets") or [])
            if isinstance(a, Mapping)
            and normalize_materialization_owner(a.get("materialization_owner")) == "data"
        ]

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
        and (not data_owned_assets or len(files) >= 1)
    )

    receipt: dict[str, Any] = {
        "schema_version": HANDOFF_SCHEMA,
        "child_run_id": str(child_run_id or "").strip(),
        "delivery_kind": delivery_kind,
        "explicit_delivery_kind": bool(req_kind),
        "satisfies_formal_spec": satisfies_formal_spec,
        "materialized_file_count": len(files),
        "missing_file_count": len(missing_files),
    }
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
    if receipt.get("delivery_kind") != "dataset_materialized":
        errors.append(f"data_handoff_not_materialized:{receipt.get('delivery_kind')}")
    if receipt.get("satisfies_formal_spec") is not True:
        errors.append("data_handoff_does_not_satisfy_formal_spec")
    return errors
