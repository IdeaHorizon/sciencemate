"""Count two observable definitions on the same supplied cases; do not certify their labels."""
from __future__ import annotations

import hashlib
import json

from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
from core.secrets import is_sensitive_path


def compare_measurements(state, reference):
    try:
        if not isinstance(reference, dict):
            raise ValueError("Provide a JSONL path and two distinct boolean field names.")
        left, right = reference.get("left"), reference.get("right")
        if (not isinstance(left, str) or not isinstance(right, str)
                or not left.strip() or not right.strip() or left == right or "case_id" in (left, right)):
            raise ValueError("Choose different boolean columns on the same records.")
        path_ref = reference.get("path")
        if not isinstance(path_ref, str) or not path_ref:
            raise ValueError("Provide the project path of the case table.")
        path = resolve_tool_path(state, path_ref, write=False)
        if is_sensitive_path(path) or not path.is_file():
            raise ValueError("Case table unavailable.")
        with path.open("rb") as stream:
            raw = stream.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            raise ValueError("Use a bounded case table (up to 16 MiB).")
        seen = set()
        counts = dict(both=0, left_only=0, right_only=0, neither=0)
        examples = {"left_only": [], "right_only": []}
        for line_num, line in enumerate(raw.decode("utf-8-sig").splitlines(), start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            case_id = row.get("case_id") if isinstance(row, dict) else None
            if (type(case_id) not in (int, str) or not str(case_id).strip()
                    or len(str(case_id)) > 256 or str(case_id) in seen):
                raise ValueError(f"Missing or duplicate case identifier on line {line_num}.")
            if type(row.get(left)) is not bool or type(row.get(right)) is not bool:
                raise ValueError(f"Both measurements must be boolean on line {line_num}.")
            seen.add(str(case_id))
            cell = {(True, True): "both", (True, False): "left_only",
                    (False, True): "right_only", (False, False): "neither"}[row[left], row[right]]
            counts[cell] += 1
            if cell in examples and len(examples[cell]) < 3:
                examples[cell].append({"line": line_num, "case_id": case_id})
        if not seen:
            raise ValueError("The case table is empty.")
        return {"status": "counted", "path": state._artifact_display_path(path),
                "sha256": hashlib.sha256(raw).hexdigest(), "left": left, "right": right,
                "cases": len(seen), "counts": counts, "disagreements": examples}
    except (OSError, UnicodeError, ValueError, ProjectWorkspaceError, RecursionError) as exc:
        return {"status": "unverified", "reason": str(exc)[:350]}


PAIRED_MEASUREMENT = {
    "type": "object",
    "description": "If a decision depends on whether two success definitions coincide, supply paired real cases. "
                   "One JSON object per line with unique case_id and two boolean columns, computed from the same "
                   "observations. The host counts agreements and exposes counterexamples. Case selection, labels "
                   "and independence remain scientific judgments.",
    "properties": {key: {"type": "string"} for key in ("path", "left", "right")},
    "required": ["path", "left", "right"],
}
