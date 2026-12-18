"""Private, owner-reviewed PROFILE.md drafts.

Works in a worker and in the authenticated settings API. Callers must supply
the real owner's profile path. Personal proposals never use a project's KB.
Only pending drafts retain their text. Both approval and file editing share
one lock and compare against a specific version of the user-written file.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path

from core.directives_loader import append_to_section
from shared.lib.filelock import exclusive
from shared.lib.private_files import mkdir_private, write_private_bytes

MAX_PENDING = 20
MAX_BYTES = 200_000


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def read_version(path: Path) -> str:
    if path.is_symlink():
        raise ValueError("unsafe_instruction_file")
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _atomic(path: Path, value: str) -> None:
    tmp = path.with_name(f".{uuid.uuid4().hex}.partial")
    try:
        write_private_bytes(tmp, value.encode(), overwrite=False)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def edit(current: str, extra: dict) -> str:
    """Transform only the reviewed block. Do not copy RESEARCH_SETTINGS.md."""
    operation = extra["operation"]
    section = extra["section"].strip()
    content = extra["new_content"].strip()
    if not content or not re.fullmatch(r"## [^\r\n]+", section):
        raise ValueError("invalid_instruction_section")
    if extra.get("target_node"):
        node = extra["target_node"]
        if (
            extra.get("scope") != "project"
            or operation != "append"
            or section != "## 节点级指令"
            or not re.fullmatch(r"[a-z_][a-z0-9_-]*", node)
            or re.search(r"^#", content, re.MULTILINE)
            or "<!-- platform:node-instructions" in current
        ):
            raise ValueError("unsupported_node_edit")
        if re.search(rf"^### {re.escape(node)}\s*$", current, re.MULTILINE):
            raise ValueError("node_section_already_exists")
        content = f"### {node}\n{content}"
    if operation == "append":
        if content in {line.strip() for line in current.splitlines()}:
            return current
        updated = append_to_section(current, section, content)
    elif operation == "replace_section":
        pattern = re.compile(
            rf"^{re.escape(section)}[ \t]*(?=\n|\Z).*?(?=^##\s+|\Z)",
            re.DOTALL | re.MULTILINE,
        )
        if len(pattern.findall(current)) != 1:
            raise ValueError("ambiguous_or_missing_section")
        updated = pattern.sub(lambda _: f"{section}\n\n{content}\n\n", current)
    elif operation == "replace_all":
        updated = content
    else:
        raise ValueError("invalid_instruction_operation")
    if extra.get("scope") == "project":
        from core.directives_loader import extract_relevant_project_directives

        node = extra.get("target_node") or "_orchestrator"
        try:
            visible = extract_relevant_project_directives(updated, node) or ""
        except RuntimeError as exc:
            raise ValueError("invalid_project_instructions") from exc
        if operation == "append" and content not in visible:
            raise ValueError("invisible_project_instruction")
    if len(updated.encode()) > MAX_BYTES:
        raise ValueError("instruction_too_long")
    return updated


class Inbox:
    def __init__(self, profile: Path, owner: str):
        if not owner:
            raise ValueError("personal_identity_required")
        self.profile = profile
        self.path = profile.parent / "personal-drafts" / f"{digest(owner)}.json"
        self.lock = profile.parent / ".personal-instructions.lock"

    def _read(self) -> list[dict]:
        return json.loads(read_version(self.path) or "[]")

    def _save(self, drafts: list[dict]) -> None:
        mkdir_private(self.path.parent)
        _atomic(self.path, json.dumps(drafts, ensure_ascii=False))

    @staticmethod
    def token(row: dict) -> str:
        return digest(json.dumps(row, ensure_ascii=False, sort_keys=True))

    def pending(self) -> list[dict]:
        current = digest(read_version(self.profile))
        return [
            {**row, "digest": self.token(row), "stale": row["base"] != current}
            for row in self._read()
        ]

    def propose(self, row: dict, *, supersedes: str | None = None) -> str:
        mkdir_private(self.profile.parent)
        with exclusive(self.lock):
            current = read_version(self.profile)
            if edit(current, row["extra"]) == current:
                raise ValueError("already_effective")
            row = {**row, "base": digest(current)}
            drafts = self._read()
            for prev in drafts:
                if prev["base"] == row["base"] and prev["extra"] == row["extra"]:
                    return prev["id"]
            if supersedes:
                prev = next((d for d in drafts if d["id"] == supersedes), None)
                if not prev or prev["target_id"] != row["target_id"]:
                    raise ValueError("stale_proposal")
                drafts.remove(prev)
            if len(drafts) >= MAX_PENDING:
                raise ValueError("personal_inbox_full")
            self._save([*drafts, row])
            return row["id"]

    def resolve(self, proposal_id: str, token: str, *, accept: bool) -> str:
        with exclusive(self.lock):
            drafts = self._read()
            row = next((d for d in drafts if d["id"] == proposal_id), None)
            if not row or self.token(row) != token:
                raise ValueError("stale_proposal")
            current = read_version(self.profile)
            if accept:
                if digest(current) != row["base"]:
                    raise ValueError("stale_profile")
                current = edit(current, row["extra"])
                _atomic(self.profile, current)
            self._save([d for d in drafts if d is not row])
            return current

    def update(self, content: str, *, expected: str | None = None) -> None:
        if len(content.encode()) > MAX_BYTES:
            raise ValueError("instruction_too_long")
        mkdir_private(self.profile.parent)
        with exclusive(self.lock):
            current = read_version(self.profile)
            if expected is not None and expected != digest(current):
                raise ValueError("stale_profile")
            _atomic(self.profile, content)
