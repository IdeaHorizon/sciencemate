"""Read existing delegation data without asking a model to serialize it again.

The dispatch checkpoint remains the owner of accepted execution inputs. Files
are resolved through the ordinary read boundary; this module creates no task,
approval, registry or prerequisite. A failed read never becomes empty input.
"""
from __future__ import annotations

import hashlib
import json


def field_conflict(inputs, key, value):
    if key in (inputs or {}) and inputs[key] != value:
        return {"status": "error", "error_code": "node_inputs_conflict",
                "conflicting_fields": [key], "child_started": False,
                "error": f"{key} and node_inputs.{key} disagree; select the intended instruction"}
    return None


def resolve(state, inputs, *, task=None, inputs_file=None):
    values = dict(inputs or {})
    observation = None
    if inputs_file:
        from core.project_workspace import resolve_tool_path
        from core.secrets import is_sensitive_path
        try:
            path = resolve_tool_path(state, inputs_file, write=False)
            denied = is_sensitive_path(path)
            if denied:
                raise ValueError(denied)
            raw = path.read_bytes()
            if path.suffix.lower() in {".yaml", ".yml"}:
                import yaml
                try:
                    loaded = yaml.safe_load(raw)
                except yaml.YAMLError as exc:
                    raise ValueError("Invalid YAML structure in the selected input file") from exc
            else:
                loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError("The selected structured input file must contain an object")
            conflicts = [key for key in loaded if key in values and loaded[key] != values[key]]
            if conflicts:
                return None, None, {"status": "error", "error_code": "node_inputs_conflict",
                    "conflicting_fields": conflicts, "child_started": False,
                    "error": "Input file and explicit fields disagree: " + ", ".join(conflicts)}
            values = {**loaded, **values}
            observation = {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(),
                           "bytes": len(raw), "keys": sorted(loaded)}
        except (OSError, ValueError, TypeError) as exc:
            return None, None, {"status": "error", "error_code": "node_inputs_file_unreadable",
                "child_started": False, "error": f"Cannot read the selected input file: {type(exc).__name__}: {exc}"}
    if task is not None:
        if not isinstance(task, str) or not task.strip():
            return None, None, {"status": "error", "error_code": "dispatch_task_invalid",
                "child_started": False, "error": "task must be a nonempty plain-language instruction"}
        if conflict := field_conflict(values, "task", task):
            return None, None, conflict
        values["task"] = task
    return values or None, observation, None
