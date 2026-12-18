"""Verified reuse of an already-authorized artifact. This module cannot open arbitrary paths."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from array import array
from dataclasses import asdict, dataclass
from hashlib import sha256
from statistics import fmean

from .research_learning import Notebook, digest, encode, required
from .review_receipts import scope_key
from .workspace_runtime import identity as workspace_identity


@dataclass(frozen=True)
class Grid:
    start: int
    stop: int  # inclusive, in declared integer ticks
    step: int
    unit: str
    gaps: tuple[int, ...] = ()

    def __post_init__(self):
        required(self.unit)
        if (
            any(type(i) is not int for i in (self.start, self.stop, self.step, *self.gaps))
            or self.step <= 0
            or self.stop < self.start
            or (self.stop - self.start) % self.step
            or any(not self.contains(i) for i in self.gaps)
        ):
            raise ValueError("invalid sampling grid")

    def contains(self, tick):
        return self.start <= tick <= self.stop and (tick - self.start) % self.step == 0


@dataclass(frozen=True)
class Protocol:
    inputs: tuple[str, ...]  # ordered content digests
    code: str
    environment: str
    parameters: str
    seed: str
    grid: Grid
    variables: tuple[str, ...]  # quantity and unit, in order
    analysis: str
    checkpoint_state: str | None = None

    def __post_init__(self):
        if not self.inputs or not self.variables or not isinstance(self.grid, Grid):
            raise ValueError("missing inputs, variables or grid")
        for value in (
            *self.inputs,
            self.code,
            self.environment,
            self.parameters,
            self.seed,
            *self.variables,
            self.analysis,
        ):
            required(value)
        if len(set(self.variables)) != len(self.variables):
            raise ValueError("ambiguous observable")


@dataclass(frozen=True)
class Manifest:
    ref: str
    protocol: Protocol
    content_hash: str
    size: int
    allowed: tuple[str, ...]

    @property
    def fingerprint(self):
        return digest(asdict(self))


def register(ref, data, protocol, *, allowed=("exact", "reanalysis")):
    if not isinstance(data, bytes) or not data or not isinstance(protocol, Protocol):
        raise ValueError("verified nonempty data and protocol required")
    if not allowed or not set(allowed) <= {"exact", "reanalysis", "resume"}:
        raise ValueError("invalid usage")
    return Manifest(required(ref), protocol, sha256(data).hexdigest(), len(data), tuple(allowed))


def check_reuse(manifest, request, purpose, *, authorized_read, expected):
    """Revalidate bytes at use time. Callers consume the returned bytes, never reopen by name."""

    def refuse(reason):
        return {"decision": "recompute", "reason": reason}, None

    if manifest.fingerprint != expected:
        return refuse("manifest_changed")
    if purpose == "replicate":
        return refuse("independent_sample_required")
    if purpose not in manifest.allowed or purpose not in ("exact", "resume", "reanalysis"):
        return refuse("usage_not_allowed")
    original = manifest.protocol
    if purpose == "resume" and (
        not original.checkpoint_state or original.checkpoint_state != request.checkpoint_state
    ):
        return refuse("checkpoint_state")
    for key in ("inputs", "code", "environment", "parameters", "seed"):
        if getattr(original, key) != getattr(request, key):
            return refuse(key)
    if purpose in ("exact", "resume"):
        if request != original:
            return refuse("protocol_changed")
    else:
        if not set(request.variables) <= set(original.variables):
            return refuse("unavailable_observable")
        stored, needed = original.grid, request.grid
        if stored.unit != needed.unit:
            return refuse("unit")
        if stored.start > needed.start or stored.stop < needed.stop:
            return refuse("range")
        if not stored.contains(needed.start):
            return refuse("offset")
        if needed.start < needed.stop and needed.step % stored.step:
            return refuse("resolution")
        if any(needed.contains(tick) for tick in stored.gaps):
            return refuse("gap")
    try:
        data = authorized_read(manifest.ref)
    except (OSError, KeyError):
        return refuse("unavailable")
    if (
        not isinstance(data, bytes)
        or len(data) != manifest.size
        or sha256(data).hexdigest() != manifest.content_hash
    ):
        return refuse("integrity")
    return (
        {
            "decision": purpose,
            "ref": manifest.ref,
            "sha256": manifest.content_hash,
            "bytes": len(data),
            "new_sample": False,
        },
        data,
    )


def ledger_reader(state, identity, revision):
    """Resolve a frozen original through this workspace's existing RecordStore."""
    scope = scope_key(state)

    def read(ref):
        if ref != f"{identity}@{revision}" or scope != scope_key(state):
            raise PermissionError("unbound source")
        store = state._worktree_store()
        head = store.head(identity, include_saves=False) if store else None
        if not _current(head) or head.version != revision:
            raise PermissionError("not current")
        record = store.record(identity)
        if not record or record["version"] != revision or record["content_hash"] != head.sha256:
            raise PermissionError("source unavailable")
        body = record["content"].encode()
        if not body or sha256(body).hexdigest() != head.sha256:
            raise PermissionError("source changed")
        return body

    return read


def _current(head):
    return (
        head
        and not head.retired
        and head.frozen
        and head.version == head.frozen_version
        and head.sha256 == head.frozen_sha256
    )


# Pilot format. Only an explicit host registration makes a frozen record
# discoverable. Neither a model-authored metadata field nor a notebook entry
# alone authorizes reading it. Keep no second copy of the trajectory.
_FORMAT = "trajectory-csv-v1"
_MAX_BYTES = 8 * 1024 * 1024
_MAX_ROWS = 64
_MAX_ASSETS = 4
_UNKNOWN = {"", "?", "unknown", "null", "none", "n/a", "unspecified", "未知", "待定"}
_FIELDS = {"inputs", "code", "environment", "parameters", "seed", "grid", "variables", "analysis"}


def _workspace(state):
    store = state._worktree_store()
    if (
        not state.project_id
        or not store
        or store.root.resolve() != state.project_worktree.resolve()
    ):
        raise PermissionError("workspace required")
    return store


def _workspace_id(state):
    identity = workspace_identity(state)
    if not isinstance(identity, dict) or identity.get("project_id") != state.project_id:
        raise PermissionError("wrong workspace")
    return digest([scope_key(state), required(identity.get("workspace_id"), 4096)])


def _heads(store):
    # An unreadable amendment or retirement must not restore an earlier grant.
    if store.ledger_path.resolve() != store.ledger_path.absolute():
        raise PermissionError("redirected record ledger")
    return store.heads(rows=store.strict_rows())


def _resolve(store, heads, pin):
    if (
        not isinstance(pin, dict)
        or set(pin) != {"id", "version", "sha256"}
        or type(pin["version"]) is not int
        or pin["version"] <= 0
    ):
        raise ValueError("expected an immutable artifact reference")
    head = heads.get(required(pin["id"]))
    if not _current(head) or head.version != pin["version"] or head.sha256 != pin["sha256"]:
        raise PermissionError("no current frozen record")
    path = store.abs_path(head)
    if (
        path.resolve(strict=True) != path.absolute()
        or not path.is_relative_to(store.root)
        or not path.is_file()
        or not 0 < path.stat().st_size <= _MAX_BYTES
    ):
        raise PermissionError("unsupported or unavailable artifact")
    return head


def _protocol(raw):
    if (
        not isinstance(raw, dict)
        or set(raw) != _FIELDS
        or raw["analysis"] != "mean"
        or not isinstance(raw["inputs"], list)
        or not 1 <= len(raw["inputs"]) <= 12
        or not isinstance(raw["variables"], list)
        or not 1 <= len(raw["variables"]) <= 8
        or not isinstance(raw["grid"], dict)
    ):
        raise ValueError("incomplete or unsupported protocol")
    for value in (*raw["inputs"], raw["code"], raw["environment"], raw["parameters"]):
        if not re.fullmatch("[0-9a-f]{64}", required(value)):
            raise ValueError("expected sha256")
    grid = dict(raw["grid"])
    gaps = grid.pop("gaps", [])
    if (
        not isinstance(gaps, list)
        or len(gaps) > 64
        or len(set(gaps)) != len(gaps)
        or not re.fullmatch(r"[0-9]{1,32}", required(raw["seed"]))
    ):
        raise ValueError("invalid gaps or seed")
    for label in (*raw["variables"], grid["unit"]):
        if not re.fullmatch(r"[^:,\s<>]+(:[^:,\s<>]+)?", required(label, 48)):
            raise ValueError("unsupported label")
        if any(token.casefold() in _UNKNOWN for token in label.split(":")):
            raise ValueError("unknown label")
    if ":" in grid["unit"] or any(
        ":" not in var or var.startswith("time:") for var in raw["variables"]
    ):
        raise ValueError("units required")
    sampling = Grid(**grid, gaps=tuple(gaps))
    if any(abs(i) > 2**53 - 1 for i in (sampling.start, sampling.stop, sampling.step)):
        raise ValueError("unsupported tick precision")
    return Protocol(
        **{
            **raw,
            "grid": sampling,
            "inputs": tuple(raw["inputs"]),
            "variables": tuple(raw["variables"]),
        }
    )


def _trajectory(data, original, request, offset):
    """Verify every row against the declared grid. Return a bounded projection."""
    rows = csv.reader(io.StringIO(data.decode("utf-8"), newline=""), strict=True)
    grid = original.grid
    if next(rows, None) != ["time:" + grid.unit, *original.variables]:
        raise ValueError("column or unit mismatch")
    gaps = set(grid.gaps)
    selected = [original.variables.index(key) for key in request.variables]
    values = [array("d") for _ in selected]
    page = []
    count = 0
    omitted = set(request.grid.gaps)
    for tick in range(grid.start, grid.stop + 1, grid.step):
        if tick in gaps:
            continue
        row = next(rows, [])
        if len(row) != len(original.variables) + 1 or row[0] != str(tick):
            raise ValueError("grid mismatch")
        row_values = [float(value) for value in row[1:]]
        if any(not math.isfinite(number) for number in row_values):
            raise ValueError("nonfinite sample")
        if not request.grid.contains(tick) or tick in omitted:
            continue
        sample = [row_values[i] for i in selected]
        for column, number in zip(values, sample):
            column.append(number)
        if offset <= count < offset + _MAX_ROWS:
            page.append([tick, *sample])
        count += 1
    if next(rows, None) is not None or not count or not page:
        raise ValueError("extra rows or missing data")
    return {
        "columns": ["time:" + grid.unit, *request.variables],
        "rows": page,
        "count": count,
        "mean_float64": [fmean(column) for column in values],
        "next_offset": offset + len(page) if offset + len(page) < count else None,
    }


def _bind(state, store, heads, receipt, *, verify=False):
    head = _resolve(store, heads, receipt["source"])
    declaration = head.metadata.get("research_asset")
    if (
        receipt["workspace"] != _workspace_id(state)
        or not isinstance(declaration, dict)
        or set(declaration) != _FIELDS | {"format"}
        or declaration["format"] != _FORMAT
        or digest(declaration) != receipt["metadata_hash"]
        or not isinstance(declaration["inputs"], list)
        or not 1 <= len(declaration["inputs"]) <= 12
    ):
        raise ValueError("missing or mismatched asset metadata")

    def component(pin, *, parameters=False):
        component_head = _resolve(store, heads, pin)
        if verify:
            identity, version = component_head.artifact_id, component_head.version
            data = ledger_reader(state, identity, version)(f"{identity}@{version}")
            if sha256(data).hexdigest() != pin["sha256"]:
                raise PermissionError("component changed")
            if data.decode("utf-8").strip().casefold() in _UNKNOWN:
                raise ValueError("unknown component")
            if parameters:
                settings = json.loads(data)
                if not isinstance(settings, dict) or settings.get("seed") != declaration["seed"]:
                    raise ValueError("seed mismatch")
        return pin["sha256"]

    protocol = _protocol(
        {
            "inputs": [component(p) for p in declaration["inputs"]],
            **{
                k: component(declaration[k], parameters=k == "parameters")
                for k in ("code", "environment", "parameters")
            },
            **{k: declaration[k] for k in ("seed", "grid", "variables", "analysis")},
        }
    )
    return Manifest(
        f"{head.artifact_id}@{head.version}",
        protocol,
        head.sha256,
        receipt["size"],
        tuple(receipt["allowed"]),
    )


def register_trajectory(state, source, *, declaration, allowed=("exact", "reanalysis")):
    """Host-only. Attest an inspected frozen source and its research_asset metadata.

    source, inputs (in order), code, environment and parameters are native
    {id, version, sha256} pins. The parameters JSON contains the recorded seed
    as a string. CSV headers are time:<unit>,quantity:<unit>,... .
    """
    if (
        not isinstance(allowed, (tuple, list))
        or not allowed
        or not set(allowed) <= {"exact", "reanalysis"}
    ):
        raise ValueError("unsupported usage")
    store = _workspace(state)
    heads = _heads(store)
    head = _resolve(store, heads, source)
    receipt = {
        "source": source,
        "workspace": _workspace_id(state),
        "metadata_hash": digest(declaration),
        "size": store.abs_path(head).stat().st_size,
        "allowed": sorted(set(allowed)),
    }
    manifest = _bind(state, store, heads, receipt, verify=True)
    data = ledger_reader(state, head.artifact_id, head.version)(manifest.ref)
    if register(manifest.ref, data, manifest.protocol, allowed=manifest.allowed) != manifest:
        raise PermissionError("source changed")
    _trajectory(data, manifest.protocol, manifest.protocol, 0)
    receipt["fingerprint"] = manifest.fingerprint
    book = Notebook(state)
    key = digest([book.scope, receipt["workspace"], source])
    with book.transaction(write=True) as db:
        if db.execute(
            "SELECT 1 FROM events WHERE scope=? AND kind='asset_retired' AND id=?",
            (book.scope, key),
        ).fetchone():
            raise PermissionError("registration retired")
        book._append(db, "asset_registered", key, receipt)
    return key


def retire_trajectory(state, asset_id, *, reason):
    """Host revocation is permanent for this frozen revision, even after file removal."""
    book = Notebook(state)
    with book.transaction(write=True) as db:
        if not db.execute(
            "SELECT 1 FROM events WHERE scope=? AND kind='asset_registered' AND id=?",
            (book.scope, required(asset_id)),
        ).fetchone():
            raise KeyError("registration unavailable")
        return book._append(db, "asset_retired", asset_id, {"reason": required(reason)})


def _active(book, *, asset_id=None, after=""):
    if not book.path.is_file():
        return []
    with book.transaction() as db:
        return db.execute(
            """
            SELECT a.id, a.body FROM events a WHERE a.scope=? AND a.kind='asset_registered'
            AND (? IS NULL OR a.id=?) AND a.id>? AND NOT EXISTS (
                SELECT 1 FROM events r WHERE r.scope=a.scope
                  AND r.kind='asset_retired' AND r.id=a.id
            ) ORDER BY a.id LIMIT 33
        """,
            (book.scope, asset_id, asset_id, after),
        ).fetchall()


def discover_assets(state, *, after=""):
    """Metadata only. Each candidate must still pass the complete read-time check."""
    store = _workspace(state)
    book = Notebook(state, read_only=True)
    _workspace_id(state)
    rows = _active(book, after=after)
    heads = _heads(store) if rows else {}
    assets = []
    for index, row in enumerate(rows):
        if index == 32 or len(assets) == _MAX_ASSETS:
            return {"assets": assets, "next_cursor": rows[index - 1]["id"]}
        try:
            receipt = json.loads(row["body"])
            manifest = _bind(state, store, heads, receipt)
        except (ValueError, TypeError, KeyError, OSError):
            continue
        if manifest.fingerprint != receipt.get("fingerprint"):
            continue
        protocol = json.loads(encode(asdict(manifest.protocol)))
        protocol.pop("checkpoint_state")
        assets.append(
            {
                "asset_id": row["id"],
                "source": receipt["source"],
                "protocol": protocol,
                "allowed": receipt["allowed"],
                "bytes_verified": False,
            }
        )
    return {"assets": assets, "next_cursor": None}


def reuse_trajectory(state, asset_id, request, purpose, *, offset=0):
    """No caller-chosen paths. Recheck both the grant and all pins for every page."""
    if purpose == "replicate":
        return {"decision": "recompute", "reason": "independent_sample_required"}
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid offset")
    try:
        target = _protocol(request)
    except (KeyError, TypeError, ValueError):
        return {"decision": "recompute", "reason": "unsupported_protocol"}
    unavailable = {"decision": "recompute", "reason": "unavailable"}
    try:
        book = Notebook(state, read_only=True)
        rows = _active(book, asset_id=required(asset_id))
        if not rows:
            return unavailable
        receipt = json.loads(rows[0]["body"])
        store = _workspace(state)
        bound = _bind(state, store, _heads(store), receipt)
        source = receipt["source"]

        def read(ref):
            now = _workspace(state)
            current = _bind(state, now, _heads(now), receipt, verify=True)
            if current != bound:
                raise PermissionError("source changed")
            return ledger_reader(state, source["id"], source["version"])(ref)

        result, data = check_reuse(
            bound, target, purpose, authorized_read=read, expected=receipt["fingerprint"]
        )
        if data is None:
            return result
        view = _trajectory(data, bound.protocol, target, offset)
        current_book = Notebook(state, read_only=True)
        now = _workspace(state)
        if (
            book.path != current_book.path
            or book.scope != current_book.scope
            or bound != _bind(state, now, _heads(now), receipt)
            or rows != _active(current_book, asset_id=asset_id)
        ):
            return unavailable
        return dict(result, **view, source=source, asset_id=asset_id, bytes_verified=True)
    except (ValueError, KeyError, TypeError, OSError, OverflowError, csv.Error):
        return unavailable
