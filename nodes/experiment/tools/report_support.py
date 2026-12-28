"""Optional, version-bound supporting text in the existing raw/clean transaction."""
from pathlib import Path
import re

from core import secrets
from core.project_workspace import resolve_tool_path
from . import content_verification


# Match a setting, not a mention in prose. Leave the value unconsumed so
# that nested JSON fields remain visible even in compact one-line documents.
_ASSIGNMENT = re.compile(
    r"""(?<![\w.-])["']?([a-zA-Z_][\w.-]*)["']?[ \t]*[:=][ \t]*"""
    r"""(?!(?:''|""|null|~)(?=\s|[,}\]]|$))(?=[^\s#;,}\]])"""
)


def _credential_assignment(text):
    """Screen literal configuration assignments as well as registered values."""
    for match in _ASSIGNMENT.finditer(text):
        key = match[1]
        if not secrets.is_secret_name(key):
            continue
        # Core's environment-name test deliberately includes substrings.
        # Research tables also contain key, author, monkey, salt, etc. Require
        # a credential field or a qualified key, not an arbitrary substring.
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key).casefold()
        if re.search(r"(?:^|[._-])(?:password|passwd|token|secret|credentials?|authorization|"
                     r"cookie|(?:api|private|access|secret)[._-]?key)$", name):
            return True
    return False


def verified_text(state, item, check, remaining):
    """Read an explicitly selected producer-bound text file without changing its bytes."""
    evidence = check.get("evidence") or {}
    identity = evidence.get("identity_now") or {}
    if (not check.get("passed") or identity.get("kind") != "file"
            or evidence.get("object_kind") or not evidence.get("producers")):
        return None, "未能确认是本轮产出的文件"
    if identity["size"] > remaining:
        return None, "超出本次 1 MiB 随附预算，需另取同版原件"
    if not identity.get("sha256"):
        return None, "缺少原件内容哈希"
    try:
        path = resolve_tool_path(state, item["path"], write=False)
        root = Path(state.project_worktree or state.root).resolve()
        if (not path.is_relative_to(root) or str(path) != evidence.get("path")
                or secrets.is_sensitive_path(path)):
            return None, "无法确认工作区内可分享的原件"
        observed, data = content_verification.observe(path)
        if data is None or observed != identity:
            return None, "未读到与交付检查相同的原件"
        # Preserve the UTF-8 BOM, CR/LF and whitespace for byte-exact recovery.
        text = data.decode("utf-8")
        body = text.removeprefix("\ufeff")
        if (not body.strip() or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", body)
                or secrets.contains_secret(text)
                or secrets.redact(body) != body or _credential_assignment(body)):
            return None, "文件为空、非纯文本或含敏感内容"
        return text, None
    except (OSError, ValueError, RuntimeError):
        return None, "无法安全读取 UTF-8 原件"


def _source(state, item, check, bodies, remaining):
    """Reuse a version only when finish has independently tied it to this file."""
    evidence = check.get("evidence") or {}
    digest = (evidence.get("identity_now") or {}).get("sha256")
    record = evidence.get("record_reference")
    if (check.get("passed") and record and evidence.get("object_kind") == "runtime_record_reference"
            and digest and record.get("content_hash") == digest):
        return {"status": "versioned", "artifact_id": record["artifact_id"],
                "version": record["version"], "sha256": digest}
    # Two independently checked paths can legitimately refer to identical
    # bytes. Recheck both paths but charge the stored text only once.
    allowance = content_verification.MAX_BYTES if digest in bodies else remaining
    text, reason = verified_text(state, item, check, allowance)
    if text is None:
        return {"status": "unavailable", "reason": reason}
    bodies[digest] = text
    return {"status": "embedded", "sha256": digest, "raw_pointer": "/support_files/" + digest}


def attach(state, raw, clean):
    """One explicit selection per declaration, one bounded read per checked file."""
    selected = [(i, f) for i, f in enumerate(raw["declared_deliverables"])
                if f.get("preserve_source") is True]
    if not selected:
        return
    evaluation = clean["evaluation"]
    checks = evaluation["checks"]
    indices = {i: n for n, check in enumerate(checks)
               if check.get("assessment_kind") == "delivery_object"
               for i in check.get("declaration_indices", [])}
    bodies, by_check, rows = {}, {}, []
    remaining = content_verification.MAX_BYTES
    for index, item in selected:
        n = indices.get(index)
        if n not in by_check:
            check = checks[n] if n is not None else {}
            before = len(bodies)
            row = _source(state, item, check, bodies, remaining)
            if len(bodies) > before:
                remaining -= check["evidence"]["identity_now"]["size"]
            by_check[n] = row
        rows.append({"declaration_index": index, "check_index": n, **by_check[n]})
    if bodies:
        raw["support_files"] = bodies
    evaluation["support_files"] = rows
