"""Bounded observations of exact JSON fields in the file checked by finish."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from core.secrets import is_sensitive_path
from . import capture


MAX_BYTES = 1024 * 1024
_POINTER = re.compile(r"(?:/(?:[^~/]|~[01])*)*")
_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]{0,8}")


def is_finite_number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_pointer(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 512 and _POINTER.fullmatch(value) is not None


def validate(method: dict[str, Any]) -> None:
    if "json_value" in method and not _valid_pointer(method["json_value"]):
        raise ValueError("json_value needs a JSON Pointer such as /sample_count")
    if "json_equals" not in method:
        return
    assertions = method["json_equals"]
    if (not isinstance(assertions, dict) or not 1 <= len(assertions) <= 32
            or not all(_valid_pointer(key) for key in assertions)):
        raise ValueError("json_equals needs 1–32 JSON Pointer keys")
    try:
        encoded = json.dumps(assertions, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("json_equals needs finite JSON values") from exc
    if len(encoded) > 16 * 1024:
        raise ValueError("json_equals assertions exceed 16 KiB")


def observe(path: Path) -> tuple[dict[str, Any], bytes | None]:
    """Require caller-resolved read scope and match one regular file across the read."""
    denied = is_sensitive_path(path)
    if denied:
        return {"kind": "error", "error": denied}, None
    identity = capture.identity(path, hash_small=False)
    if identity["kind"] != "file":
        return identity, None

    def matches(st: os.stat_result) -> bool:
        return (stat.S_ISREG(st.st_mode) and st.st_ino == identity["inode"]
                and st.st_size == identity["size"] and st.st_mtime_ns == identity["mtime_ns"])

    try:
        if identity["size"] > MAX_BYTES:
            raise ValueError("JSON observation is limited to 1 MiB")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            if not matches(os.fstat(handle.fileno())):
                raise ValueError("file identity changed before content read")
            data = handle.read(identity["size"] + 1)
            if not matches(os.fstat(handle.fileno())):
                raise ValueError("file identity changed during content read")
        if len(data) != identity["size"] or not matches(path.lstat()):
            raise ValueError("file identity changed after content read")
    except (OSError, ValueError) as exc:
        identity["hash_error"] = str(exc)
        return identity, None
    identity["sha256"] = hashlib.sha256(data).hexdigest()
    return identity, data


def _object(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON object member")
    return result


def _finite_decimal(raw: str) -> Decimal:
    value = Decimal(raw)
    if not value.is_finite():
        raise ValueError("nonfinite JSON number")
    return value


def _at_pointer(value: Any, pointer: str) -> Any:
    for raw in pointer.split("/")[1:]:
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value[part]
        elif isinstance(value, list) and _ARRAY_INDEX.fullmatch(part):
            value = value[int(part)]
        else:
            raise KeyError(pointer)
    return value


def _equals(actual: Any, expected: Any) -> bool:
    if type(actual) in (int, Decimal) and type(expected) in (int, float, Decimal):
        return actual == Decimal(str(expected))
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(_equals(actual[k], expected[k]) for k in actual)
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(_equals(a, b) for a, b in zip(actual, expected))
    return actual == expected


def comparison_status(observation: dict) -> str:
    """A missing field or an unavailable read is not a contrary value."""
    if observation["passed"]:
        return "matched"
    if (observation.get("comparison") == "exact_bytes"
            or set(observation.get("failed_pointers", [])) - set(observation.get("missing_pointers", []))):
        return "mismatch"
    return "unverified"


def compare(data: bytes | None, identity: dict, method: dict) -> dict:
    """Compare against the observed bytes; only requested numbers and pointer names leave this function."""
    if data is None or not identity.get("sha256"):
        return {"passed": False, "reason": identity.get("hash_error") or identity.get("error") or "file not observed"}
    if "exact_sha256" in method:
        expected = method["exact_sha256"]
        choices = expected if isinstance(expected, list) else [expected]
        return {"passed": identity["sha256"] in choices, "comparison": "exact_bytes"}
    if "json_value" not in method and "json_equals" not in method:
        return {"passed": False, "reason": "no JSON observation requested"}
    result = {"passed": False}
    try:
        document = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_object,
                              parse_float=_finite_decimal, parse_constant=_finite_decimal)
        if "json_equals" in method:
            matched, failed, missing = [], [], []
            for pointer, expected in method["json_equals"].items():
                try:
                    if method.get("decimal_literal"):
                        expected = Decimal(expected)
                    same = _equals(_at_pointer(document, pointer), expected)
                except (IndexError, KeyError):
                    missing.append(pointer)
                    same = False
                (matched if same else failed).append(pointer)
            result.update(matched_pointers=matched, failed_pointers=failed)
            if missing:
                result["missing_pointers"] = missing
        if "json_value" in method:
            pointer = method["json_value"]
            value = _at_pointer(document, pointer)
            if isinstance(value, Decimal):
                numeric = float(value)
                if Decimal(str(numeric)) != value:
                    return {**result, "reason": "requested number loses precision in the measurement format"}
                value = numeric
            if not is_finite_number(value):
                return {**result, "reason": "requested JSON field is not a finite number"}
            if result.get("failed_pointers"):
                # Read and assertion concern different facts. Keep the number
                # only as counterevidence, never as a successful measurement.
                result["counter_observation"] = {"json_pointer": pointer, "json_value": value}
            else:
                result.update(json_value=value, json_pointer=pointer)
    except (ValueError, InvalidOperation, OverflowError, RecursionError, KeyError, IndexError):
        return {**result, "reason": "invalid JSON or requested field unavailable"}
    return {**result, "passed": not result.get("failed_pointers")}
