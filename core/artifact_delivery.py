"""Read producer submissions from the existing artifact ledger, without freezing them.

The protected receipt authenticates the producer's submission, not scientific
truth. Its stage and existing file hashes remain visible. Live-path submissions
become stale after edits; a preserved export checks its own paired bytes and
reports working-copy currency separately. This is version history, not a freeze
or scientific approval. Legacy frozen records keep their delivery meaning.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

SUBMISSION_FIELD = "delivery_registration"
SUBMISSION_CONTRACT = "producer_submission_v1"


def _metadata_digest(metadata: dict) -> str:
    from .ledger import FREEZE_OWNED_METADATA
    values = {k: v for k, v in metadata.items()
              if k != SUBMISSION_FIELD and k not in FREEZE_OWNED_METADATA}
    raw = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def submission_receipt(state: Any, content: str, metadata: dict) -> dict:
    """Called by a trusted producer tool after its own submission checks."""
    from .ledger import sha256_text
    if metadata.get("deliverable") is not True:
        raise ValueError("A submission requires the producer's explicit delivery intent")
    return {"contract": SUBMISSION_CONTRACT, "content_sha256": sha256_text(content),
            "metadata_sha256": _metadata_digest(metadata),
            "submitted_by_node_type": state.node_type, "submitted_by_run_id": state.run_id}


def submission_receipt_errors(metadata: dict, content_hash: str, producer: str) -> list[str]:
    """Check a version's protected receipt independently of its physical files."""
    receipt = metadata.get(SUBMISSION_FIELD)
    if not isinstance(receipt, dict):
        return ["producer submission was invalidated by an edit"]
    errors = []
    if (receipt.get("contract") != SUBMISSION_CONTRACT or metadata.get("deliverable") is not True
            or not receipt.get("submitted_by_run_id") or receipt.get("submitted_by_node_type") != producer):
        errors.append("submission identity is inconsistent")
    if receipt.get("content_sha256") != content_hash or receipt.get("metadata_sha256") != _metadata_digest(metadata):
        errors.append("submission no longer matches the artifact version")
    return errors


def _without_author_note(meta, keys):
    """Compare immutable archive members when an accompanying note moved the snapshot."""
    snapshot = meta.get("delivery_snapshot")
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        return None
    root_path = snapshot.get("root")
    outputs = snapshot.get("working_outputs")
    sources = snapshot.get("source_files")
    if (not isinstance(root_path, str) or not root_path or not meta.get("source_revision")
            or not isinstance(outputs, dict) or not outputs
            or not all(isinstance(row, dict) and row.get("sha256") for row in outputs.values())
            or not isinstance(sources, list) or not sources
            or not all(isinstance(row, dict) and row.get("snapshot_path") for row in sources)):
        return None
    # A recovered replacement for a damaged archive remains a distinct deposit.
    root = Path(root_path)
    identity = {"source_revision": meta["source_revision"],
                "outputs": {k: row["sha256"] for k, row in outputs.items()}}
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if root.name != digest:
        return None

    def member(path):
        if isinstance(path, str) and path and Path(path).is_relative_to(root):
            return ("snapshot_member", Path(path).relative_to(root).as_posix())
        return path

    facts = {k: member(meta.get(k)) if k.endswith("_path") else meta.get(k)
             for k in keys - {"author_notes_path", "author_notes_sha256", "delivery_snapshot"}}
    facts["delivery_snapshot"] = {
        **snapshot, "root": root.parent.as_posix(),
        "source_files": [{**row, "snapshot_path": member(row.get("snapshot_path"))}
                         for row in sources],
        "working_outputs": {k: row for k, row in outputs.items() if k != "author_notes_path"}}
    return facts


def same_submitted_files(previous, current, *, content_hash, author_node, author_run):
    """Same complete deposited package, under the same producing authority."""
    for meta in (previous, current):
        if (not meta.get("delivery_snapshot") or not meta.get("content_revision")
                or not meta.get("source_bundle_sha256")
                or submission_receipt_errors(meta, content_hash, author_node)
                or meta[SUBMISSION_FIELD]["submitted_by_run_id"] != author_run):
            return False
    keys = {"content_revision", "build_id", "delivery_format", "source_revision",
            "source_manifest", "source_bundle_manifest", "delivery_snapshot"}
    # A new/corrected attachment or a recovered archive is an actual new deposit.
    keys.update(k for m in (previous, current) for k in m if k.endswith(("_path", "_sha256")))
    if all(previous.get(k) == current.get(k) for k in keys):
        return True
    if previous.get("author_notes_sha256") == current.get("author_notes_sha256"):
        return False
    left = _without_author_note(previous, keys)
    return left is not None and left == _without_author_note(current, keys)


def delivery_metadata(record):
    """Latest authenticated delivery observation; the original review subject stays immutable."""
    if not record:
        return {}
    original = record.get("metadata") or {}
    observation = record.get("latest_delivery_observation") or {}
    latest = observation.get("metadata")
    if (record.get("type") == "manuscript" and isinstance(latest, dict)
            and observation.get("event") == "manuscript_delivery_observation"
            and observation.get("version") == record.get("version")
            and observation.get("sha256") == record.get("content_hash")
            and same_submitted_files(original, latest, content_hash=record.get("content_hash"),
                                     author_node=record.get("produced_by_node_type"),
                                     author_run=record.get("produced_by_run_id"))):
        return latest
    return original


def same_manuscript_submission(previous: dict, current: dict, *, content_hash: str,
                               author_node: str, author_run: str) -> bool:
    """Compare complete producer submissions after Writing captured the current project bytes."""
    def version_facts(meta):
        # These describe the act of submitting, or its delta from an earlier call.
        # All other fields, including new unknown observations, distinguish versions.
        facts = {k: v for k, v in meta.items() if k not in {
            SUBMISSION_FIELD, "delivery_reason", "revision_observation", "content_changed_since_last_export",
        }}
        if facts.get("quality_status_basis") in {"author_declared", "prior_author_declaration"}:
            # An already applicable declaration retains its original ledger reference.
            # The action still reports whether this particular call repeated the declaration.
            facts["quality_status_basis"] = "author_declared"
            facts.pop("author_explicit_stage", None)
            facts.pop("previous_author_stage", None)
        return facts

    for meta in (previous, current):
        if not meta.get("delivery_snapshot") or submission_receipt_errors(meta, content_hash, author_node):
            return False
        if meta[SUBMISSION_FIELD]["submitted_by_run_id"] != author_run:
            return False
    return _metadata_digest(version_facts(previous)) == _metadata_digest(version_facts(current))


def source_manifest_revision(manifest: dict) -> str:
    """One canonical digest for producer and consumer manifest schemas.

    v1 addresses files. v2 additionally addresses the selected compilation root,
    entrypoint/cwd and lookup inventory. Neither schema certifies scientific truth.
    """
    files = manifest.get("files")
    if not isinstance(files, list):
        raise ValueError("Source manifest files must be a list")
    schema = manifest.get("schema_version", 1)
    if type(schema) is not int:
        raise ValueError("Unsupported source manifest schema")
    if schema == 1:
        payload = files
    elif schema == 2:
        if not isinstance(manifest.get("project"), dict) or not isinstance(manifest.get("lookup_inventory"), list):
            raise ValueError("Compilation manifest requires its project identity and lookup inventory")
        payload = {"project": manifest["project"], "files": files, "lookup_inventory": manifest["lookup_inventory"]}
        if "lookup_watch" in manifest:
            if not isinstance(manifest["lookup_watch"], dict):
                raise ValueError("Compilation lookup watch must be an object")
            payload["lookup_watch"] = manifest["lookup_watch"]
    else:
        raise ValueError("Unsupported source manifest schema")
    return "sha256:" + hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                                separators=(",", ":")).encode()).hexdigest()


def project_lookup_inventory(workspace: Path, watch: dict) -> list[str]:
    """Project a producer-declared file-name watch, without running its builder.

    This detects new local candidates that can shadow a recorded build input.
    It says nothing about system packages or scientific correctness. Both the
    producer and catalog use this same filesystem projection.
    """
    from core.secrets import is_sensitive_path

    if not isinstance(watch, dict):
        raise ValueError("Lookup watch must be an object")
    base = Path(workspace).resolve()
    raw_root = watch.get("root")
    if not isinstance(raw_root, str) or not raw_root:
        raise ValueError("Lookup watch needs a project-relative root")
    root = (base / raw_root).resolve()
    if Path(raw_root).is_absolute() or not root.is_relative_to(base):
        raise ValueError("Lookup watch root is outside the project")
    if not root.exists():
        return []  # A new author's scaffold need not exist before its first edit.
    if not root.is_dir():
        raise ValueError("Lookup watch root is not a directory")

    def strings(key):
        values = watch.get(key, [])
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ValueError("Lookup watch selectors must be string lists")
        return set(values)

    names, stems, suffixes = strings("names"), strings("stems"), strings("suffixes")
    exclude_parts, exclude_paths = strings("exclude_parts"), strings("exclude_paths")
    exclude_names, exclude_suffixes = strings("exclude_names"), strings("exclude_suffixes")
    inventory = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink() or is_sensitive_path(path):
            continue
        local = path.relative_to(root)
        if any(part in exclude_parts or (watch.get("exclude_hidden") is True and part.startswith("."))
               for part in local.parts):
            continue
        if local.as_posix() in exclude_paths or (len(local.parts) == 1 and local.name in exclude_names):
            continue
        if any(path.name.endswith(suffix) for suffix in exclude_suffixes):
            continue
        if (watch.get("all_files") is True or path.name in names
                or (path.stem in stems and path.suffix.lower() in suffixes)):
            inventory.append(local.as_posix())
    return inventory


def submission_status(record: dict | None, workspace: Path | None = None) -> dict:
    """Authenticate the current record and, when available, its existing file manifest.

    File checks use the producer's existing source_manifest and paired
    *_path/*_sha256 fields. No scientific tests or second delivery ledger live here.
    """
    from .ledger import sha256_text
    if not isinstance(record, dict):
        return {"registered": False, "stage": "", "errors": []}
    meta = delivery_metadata(record)
    receipt = meta.get(SUBMISSION_FIELD)
    if not isinstance(receipt, dict):
        return {"registered": False, "stage": "", "errors":
                ["producer submission was invalidated by an edit"] if SUBMISSION_FIELD in meta else []}
    errors = submission_receipt_errors(meta, record.get("content_hash"), record.get("produced_by_node_type"))
    working_copy_matches = None
    # A producer's assessment is data, not part of the identity predicate.
    # Missing/new labels cannot invalidate otherwise authenticated file bytes.
    raw_stage = meta.get("quality_status")
    stage = raw_stage if isinstance(raw_stage, str) else ""
    if (record.get("content_hash") != sha256_text(record.get("content") or "")
            and "submission no longer matches the artifact version" not in errors):
        errors.append("submission no longer matches the artifact version")
    if workspace is not None:
        root = Path(workspace).resolve()

        def check_file(raw, expected):
            try:
                p = Path(raw)
                p = (root / p).resolve() if not p.is_absolute() else p.resolve()
                if not p.is_relative_to(root):
                    return False
                actual = "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
                return actual == expected
            except (OSError, TypeError, ValueError):
                return False

        snapshot = meta.get("delivery_snapshot")
        snapshot_files = None
        if snapshot is not None:
            try:
                if (not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int
                        or snapshot["schema_version"] != 1
                        or snapshot.get("compilation_revision") != meta.get("source_revision")):
                    raise ValueError("invalid snapshot identity")
                raw_root = snapshot["root"]
                snapshot_root = (root / raw_root).resolve()
                if (not isinstance(raw_root, str) or Path(raw_root).is_absolute()
                        or not snapshot_root.is_relative_to(root) or snapshot_root == root):
                    raise ValueError("snapshot root leaves the project")
                rows = snapshot["source_files"]
                if not isinstance(rows, list):
                    raise ValueError("missing captured source mapping")
                snapshot_files = {}
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get("path"), str) or row["path"] in snapshot_files:
                        raise ValueError("invalid or duplicate captured source")
                    target = row.get("snapshot_path")
                    if target is None:
                        if row.get("sha256") is not None:
                            raise ValueError("missing captured source bytes")
                    elif (not isinstance(target, str) or Path(target).is_absolute()
                          or not (root / target).resolve().is_relative_to(snapshot_root)):
                        raise ValueError("captured source leaves its snapshot")
                    snapshot_files[row["path"]] = row
            except (OSError, TypeError, KeyError, ValueError):
                errors.append("submission delivery snapshot is invalid")
                snapshot_files = {}

        manifest = meta.get("source_manifest")
        if manifest is not None and not isinstance(manifest, dict):
            errors.append("submission source manifest is invalid")
        elif manifest:
            files = manifest.get("files")
            if not isinstance(files, list):
                errors.append("submission source manifest is invalid")
            else:
                try:
                    digest = source_manifest_revision(manifest)
                except ValueError:
                    errors.append("submission source manifest identity is invalid")
                else:
                    if manifest.get("revision") != digest or meta.get("source_revision") != digest:
                        errors.append("submission source revision is inconsistent")
                working_copy_matches = all(isinstance(item, dict) and check_file(item.get("path"), item.get("sha256")) for item in files)
                if "lookup_watch" in manifest:
                    try:
                        current_lookup = project_lookup_inventory(root, manifest["lookup_watch"])
                    except (ValueError, OSError, TypeError):
                        current_lookup = None
                    if current_lookup != manifest.get("lookup_inventory"):
                        working_copy_matches = False
                        if snapshot is None:
                            errors.append("submission build lookup candidates changed or are unavailable")
                if snapshot_files is not None and set(snapshot_files) != {item.get("path") for item in files if isinstance(item, dict)}:
                    errors.append("submission snapshot source mapping is incomplete")
                for item in files:
                    captured = snapshot_files.get(item.get("path"), {}) if isinstance(item, dict) and snapshot_files is not None else None
                    valid = (isinstance(item, dict) and
                             (check_file(item.get("path"), item.get("sha256")) if captured is None else
                              captured.get("sha256") == item.get("sha256") and
                              (captured.get("snapshot_path") is None and item.get("sha256") is None
                               or check_file(captured.get("snapshot_path"), item.get("sha256")))))
                    if not valid:
                        errors.append("submission source bytes changed or are unavailable")
                        break
        for key, value in meta.items():
            if key.endswith("_path") and key[:-5] + "_sha256" in meta:
                expected = meta[key[:-5] + "_sha256"]
                if (value is not None or expected is not None) and not check_file(value, expected):
                    errors.append(f"submission file changed or is unavailable: {key}")
        if isinstance(snapshot, dict) and working_copy_matches is not None:
            outputs = snapshot.get("working_outputs")
            # Optional notes and the mutable convenience ZIP do not determine
            # whether the printed working manuscript is this source/PDF pair.
            printed = {key: row for key, row in (outputs or {}).items() if key == "pdf_path"} if isinstance(outputs, dict) else {}
            working_copy_matches = (working_copy_matches and isinstance(outputs, dict)
                and all(isinstance(row, dict) and check_file(row.get("path"), row.get("sha256")) for row in printed.values()))
    return {"registered": not errors, "stage": stage, "errors": errors,
            "working_copy_matches": working_copy_matches,
            "submitted_by_run_id": receipt.get("submitted_by_run_id"),
            "contract": receipt.get("contract")}
