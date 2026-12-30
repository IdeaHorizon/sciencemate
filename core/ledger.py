"""研究记录 = 原生文件 + 一份账本（RFC 2026-09-12 §6，取代 JSON 信封与 .versions/）。

## 为什么不再是信封

2026-09-12 之前每份产物是一个 JSON：正文塞在 `"content"` 字段里，外面包着类型、
名字、版本、出处。后果三条，都是同一个根：

1. 文件对人不可读、对工具不可用 —— 右栏要专门拆信封，git diff 一份论文是一行
   转义过的 JSON，项目打包给同行看不懂。
2. 冻结在**原地改写**文件（写 `metadata.frozen`），于是账本钉的是改写后的文件
   哈希而 `content_hash` 只描述正文，两个哈希天然分叉。
3. `.versions/` 快照与 git 历史存同一内容，两套版本账。

现在：**正文就是文件**（`plan/pre_registration__Q1.md`、`paper/manuscript__X.tex`），
框架事实进 `.research/ledger/records.jsonl`。文件哈希 = 正文哈希，冻结不再碰文件，
版本历史归 git（run 内的撤销快照落 run 目录，随 run 生灭）。

## 账本行

append-only、行间哈希链（`prev_row_sha256`）。三种行：

    save    {id, type, name, path, version, sha256, prev_sha256?, created_at,
             provenance, produced_by_node_type, produced_by_run_id, metadata,
             amendment?, by_node, by_run}
    freeze  {id, version, path, sha256, frozen_at, by_node, by_run, metadata_patch}
    retire  {id, version, path, reason, at, by_node, by_run}

`freeze` 行的 `metadata_patch` 就是冻结时曾经写进文件的那几个键（frozen /
frozen_at / freeze_reason / run_role 声明…）；读记录时折进有效 metadata。
于是消费方看到的 record 形状与从前**完全一样**：
`{type, name, content, metadata, created_at, provenance, produced_by_*, version,
content_hash, prev_content_hash?, amendment?}`。

## 判读

「当前版本」= 最后一条 save 行 + 盘上那个文件（head）。「哪版被钉死」=
freeze 行钉 `path@sha256`，其后的带 amendment 的 save 解除（冻结的字节在 git
历史里，checkpoint 改不了历史）。这是**唯一**的账本判读实现；平台的 commit 闸
有一份纯 stdlib 镜像（platform/backend/app/services/frozen_register.py），契约测试
把两边钉在同一份 fixture 上。
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial, wraps
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from core.naming import artifact_id_aliases, canonical_artifact_name, canonical_artifact_type

log = logging.getLogger("ledger")

_read_indexes = ContextVar("ledger_read_indexes", default=None)


@contextmanager
def indexed_ledger_reads():
    """Reuse a ledger fold inside one synchronous history traversal."""
    token = _read_indexes.set({})
    try:
        yield
    finally:
        _read_indexes.reset(token)

#: 工作区账本（相对 worktree 根）。目录带点：文件树把它折进「平台记账」。
LEDGER_RELATIVE = ".research/ledger/records.jsonl"

#: 只有 freeze 行能写的 metadata 键（读时由账本折进 record）。save 行一律剥掉。
FREEZE_OWNED_METADATA = ("frozen", "frozen_at", "frozen_version", "freeze_reason", "selected_test")

#: 正文的落盘格式：类型 → 扩展名。表里没有的按正文形状判（见 `extension_for`）。
#: 只登记**形状不能从正文看出来**的类型；markdown 是默认值不用登记。
_FORMAT_BY_TYPE: dict[str, str] = {
    "manuscript": ".tex",
    "build_env": ".sh",
}

_BODY_FORMATS = {"markdown": ".md", "text": ".txt", "json": ".json"}


_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def record_version(record: dict) -> int:
    """record 的版本号；缺失/非法按 1 算。"""
    try:
        v = int(record.get("version") or 0)
    except (TypeError, ValueError):
        v = 0
    return v if v >= 1 else 1


def extension_for(artifact_type: str, content: str) -> str:
    """这份正文该以什么扩展名落盘。

    类型表优先（manuscript 是 LaTeX，正文未必以 `\\documentclass` 起手）；其余按
    正文形状：能整段解析成 JSON 的是 `.json`，`#!` 起手是 shell，`%` / `\\` 起手
    是 LaTeX，其余 markdown。判一次、记进账本行的 path 里 —— 读者永远不再猜。
    """
    if artifact_type in _FORMAT_BY_TYPE:
        return _FORMAT_BY_TYPE[artifact_type]
    head = (content or "").lstrip()
    if head.startswith(("{", "[")):
        try:
            json.loads(content)
            return ".json"
        except ValueError:
            pass
    if head.startswith("#!"):
        return ".sh"
    if head.startswith(("%", "\\")):
        return ".tex"
    return ".md"


def compute_amendment_diff(old: dict, new_content: str, new_metadata: dict) -> dict:
    """冻结版 → 修订稿的机械差异：改了哪些 metadata 键 + 正文 unified diff 摘录。"""
    old_meta = old.get("metadata") if isinstance(old.get("metadata"), dict) else {}
    changed_keys = sorted(
        k for k in (set(old_meta) | set(new_metadata or {}))
        if old_meta.get(k) != (new_metadata or {}).get(k)
        and k not in ("frozen", "frozen_at", "freeze_reason")
    )
    old_content = str(old.get("content") or "")
    excerpt = ""
    if old_content != (new_content or ""):
        diff_lines = difflib.unified_diff(
            old_content.splitlines(), (new_content or "").splitlines(),
            fromfile=f"v{record_version(old)}", tofile="revision", lineterm="", n=2,
        )
        excerpt = "\n".join(diff_lines)[:4000]
    return {
        "changed_metadata_keys": changed_keys,
        "content_changed": old_content != (new_content or ""),
        "content_diff_excerpt": excerpt,
        "old_content_hash": sha256_text(old_content),
        "new_content_hash": sha256_text(new_content or ""),
    }


@dataclass
class Head:
    """一个身份折账后的当前状态。`metadata` 已折进冻结补丁。"""

    artifact_id: str
    artifact_type: str
    name: str
    path: str                     # 相对 store.root
    version: int
    sha256: str
    created_at: str
    provenance: dict
    produced_by_node_type: str
    produced_by_run_id: str
    metadata: dict
    delivery_observation: dict | None = None
    prev_sha256: str | None = None
    amendment: dict | None = None
    frozen: bool = False
    frozen_at: str = ""
    frozen_version: int = 0
    frozen_sha256: str = ""
    retired: bool = False
    saves: list[dict] = field(default_factory=list)    # 全部 save 行，版本升序


def _serialized(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        from shared.lib.filelock import exclusive
        from core.paths import home
        identity = hashlib.sha256(os.fsencode(self.ledger_path.resolve())).hexdigest()
        with exclusive(home() / "locks" / "artifact-records" / identity):
            return method(self, *args, **kwargs)
    return invoke


def study_blob_path(digest: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid study version digest")
    return f".research/ledger/study-versions/{digest}"


def _replace_bytes(path: Path, body: bytes) -> None:
    # Keep the native working file readable throughout an update.
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(body)
        if path.exists():
            os.chmod(name, path.stat().st_mode & 0o777)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class RecordStore:
    """一份账本 + 它管辖的正文文件。

    两种实例：工作区（`root=worktree`，账本 `.research/ledger/records.jsonl`，
    正文落各节点目录）和 run 本地（`root=<run>/artifacts`，账本 `<run>/records.jsonl`，
    随 run 生灭）。判读、写法完全相同。
    """

    def __init__(self, root: Path | str, ledger_path: Path | str,
                 snapshot_dir: Path | str | None = None) -> None:
        self.root = Path(root)
        self.ledger_path = Path(ledger_path)
        #: run 内覆盖前的快照落这里（撤销用）；None = 不留快照。
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None
        self._git_cache: dict[tuple[str, str], str | None] = {}

    # ── 行 ──────────────────────────────────────────────────────────────

    def rows(self) -> list[dict]:
        """全部账本行（坏行跳过 —— 判读是观察，不该被一行坏数据打断）。

        账本**不存在** = 没有记录；账本**读不了**（权限、I/O）不是"没有记录"，
        静默成空会让"没有回执"看起来像"没有提交过"，run 就完成得毫无根据 ——
        这种情况抛出去，让读者自己决定停不停。
        """
        try:
            lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return self._decode_rows(lines)

    @staticmethod
    def _decode_rows(lines) -> list[dict]:
        out = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out

    def _read_index(self):
        indexes = _read_indexes.get()
        if indexes is None:
            return None
        try:
            file = self.ledger_path.open(encoding="utf-8")
        except FileNotFoundError:
            return [], {}
        with file:
            def stamp():
                stat = os.fstat(file.fileno())
                return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

            before = stamp()
            cached = indexes.get(self.ledger_path)
            if cached is not None and cached[0] == before:
                return cached[1]
            rows = self._decode_rows(file.read().splitlines())
            index = rows, self.heads(include_retired=True, rows=rows)
            if stamp() == before:
                indexes[self.ledger_path] = before, index
            return index

    def strict_rows(self) -> list[dict]:
        """全部账本行，任何一行坏就抛 —— 给"宁可停也不猜"的读者（提交凭据）。"""
        try:
            lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ValueError(f"record ledger is unreadable: {type(exc).__name__}") from exc
        out: list[dict] = []
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"record ledger line {number} is invalid") from exc
            if not isinstance(row, dict):
                raise ValueError(f"record ledger line {number} is invalid")
            out.append(row)
        return out

    def _append(self, row: dict) -> dict:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        prev = None
        try:
            lines = [ln for ln in self.ledger_path.read_text(encoding="utf-8").splitlines()
                     if ln.strip()]
            if lines:
                prev = hashlib.sha256(lines[-1].encode("utf-8")).hexdigest()
        except OSError:
            pass
        if prev:
            row = {**row, "prev_row_sha256": prev}
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    # ── 折账 ─────────────────────────────────────────────────────────────

    def heads(self, *, include_retired: bool = False, rows: list[dict] | None = None) -> dict[str, Head]:
        """`{artifact_id: Head}`，按账本顺序折出来。"""
        heads: dict[str, Head] = {}
        for row in self.rows() if rows is None else rows:
            event = str(row.get("event") or "")
            artifact_id = str(row.get("id") or "").strip()
            if not artifact_id:
                continue
            if event == "save":
                head = Head(
                    artifact_id=artifact_id,
                    artifact_type=canonical_artifact_type(str(row.get("type") or "")),
                    name=canonical_artifact_name(str(row.get("type") or ""),
                                                 str(row.get("name") or artifact_id)),
                    path=str(row.get("path") or ""),
                    version=int(row.get("version") or 1),
                    sha256=str(row.get("sha256") or ""),
                    created_at=str(row.get("created_at") or ""),
                    provenance=dict(row.get("provenance") or {}),
                    produced_by_node_type=str(row.get("produced_by_node_type") or ""),
                    produced_by_run_id=str(row.get("produced_by_run_id") or ""),
                    metadata=dict(row.get("metadata") or {}),
                    prev_sha256=row.get("prev_sha256") or None,
                    amendment=dict(row["amendment"]) if isinstance(row.get("amendment"), dict) else None,
                )
                previous = heads.get(artifact_id)
                # Only the final head escapes this fold. Extend its history in place.
                head.saves = previous.saves if previous else []
                head.saves.append(row)
                if previous and previous.frozen and head.amendment is None:
                    # 不该发生：冻结后的覆盖必须带 amendment（State 在写入前拒绝）。
                    # 账本里若真出现，如实保留冻结状态在旧版上，head 是未冻结的新版。
                    pass
                if previous and previous.frozen_version:
                    # 修订：冻结的那一版仍是"最近冻结版"，head 是草稿。
                    head.frozen_version = previous.frozen_version
                    head.frozen_sha256 = previous.frozen_sha256
                    head.frozen_at = previous.frozen_at
                heads[artifact_id] = head
            elif event == "manuscript_delivery_observation":
                head = heads.get(artifact_id)
                if (head and head.artifact_type == "manuscript" and not head.retired
                        and row.get("version") == head.version and row.get("sha256") == head.sha256
                        and row.get("by_node") == head.produced_by_node_type
                        and row.get("by_run") == head.produced_by_run_id):
                    from .artifact_delivery import same_submitted_files
                    meta = row.get("metadata")
                    if isinstance(meta, dict) and same_submitted_files(head.saves[-1]["metadata"], meta,
                            content_hash=head.sha256, author_node=row["by_node"], author_run=row["by_run"]):
                        head.delivery_observation = row
            elif event == "freeze":
                head = heads.get(artifact_id)
                if head is None:
                    continue
                patch = row.get("metadata_patch")
                if isinstance(patch, dict):
                    head.metadata = {**head.metadata, **patch}
                head.frozen = True
                head.frozen_at = str(row.get("frozen_at") or "")
                head.frozen_version = int(row.get("version") or head.version)
                head.frozen_sha256 = str(row.get("sha256") or head.sha256)
            elif event == "retire":
                head = heads.get(artifact_id)
                if head is not None:
                    head.retired = True
        if include_retired:
            return heads
        return {k: v for k, v in heads.items() if not v.retired}

    def head(self, artifact_id: str, *, include_saves: bool = True) -> Head | None:
        index = self._read_index()
        if index is not None:
            heads = index[1]
            selected = next((heads[k] for k in artifact_id_aliases(artifact_id)
                             if k in heads and not heads[k].retired), None)
            if selected is not None and not include_saves:
                selected = replace(selected, saves=[])
            return copy.deepcopy(selected)
        heads = self.heads()
        selected = next((heads[key] for key in artifact_id_aliases(artifact_id) if key in heads), None)
        return replace(selected, saves=[]) if selected is not None and not include_saves else selected

    def pinned_heads(self) -> list[Head]:
        """冻结且尚未修订的 head —— `pinned` 的同一判据，带着身份与版本。

        会话恢复要按身份把冻结件带走（#1186），只有 {路径: 哈希} 不够；判据仍只此一处。
        """
        return [head for head in self.heads().values()
                if head.frozen and head.frozen_version == head.version and head.path and head.sha256]

    def pinned(self) -> dict[str, str]:
        """{被钉死的相对路径: sha256} —— 冻结且尚未修订的 head。

        checkpoint 闸据此拒绝这些路径的改动入库。修订（带 amendment 的 save）
        解除钉死：冻结的字节在 git 历史里，历史改不了。
        """
        return {head.path: head.sha256 for head in self.pinned_heads()}

    # ── 读 ──────────────────────────────────────────────────────────────

    def abs_path(self, head: Head) -> Path:
        return self.root / head.path

    def _read_content(self, head: Head) -> str | None:
        """正文。文件必须真在本账本管辖的目录树内：指向别处的 symlink 一律不读
        （账本说它在这儿，不等于它就在这儿）。"""
        path = self.abs_path(head)
        try:
            resolved = path.resolve(strict=True)
            if resolved != self.root.resolve() and self.root.resolve() not in resolved.parents:
                return None
            return resolved.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def assemble(self, head: Head, content: str | None) -> dict:
        """把 head + 正文拼成消费方一直在读的那个 record 形状。"""
        record: dict[str, Any] = {
            "type": head.artifact_type,
            "name": head.name,
            "content": content if content is not None else "",
            "metadata": dict(head.metadata),
            "created_at": head.created_at,
            "provenance": dict(head.provenance),
            "produced_by_node_type": head.produced_by_node_type,
            "produced_by_run_id": head.produced_by_run_id,
            "version": head.version,
            "content_hash": head.sha256,
        }
        if head.delivery_observation:
            record["latest_delivery_observation"] = head.delivery_observation
        if head.prev_sha256:
            record["prev_content_hash"] = head.prev_sha256
        if head.amendment is not None:
            record["amendment"] = dict(head.amendment)
        return record

    def record(self, artifact_id: str) -> dict | None:
        """head 的 record；正文读不到（文件没了 / 解析到目录之外 / 不是 UTF-8）
        就是 None —— "账本里有、盘上没有"不是一份内容为空的记录，是读不到的记录。"""
        head = self.head(artifact_id, include_saves=False)
        return self.record_from_head(head) if head is not None else None

    def record_from_head(self, head: Head) -> dict | None:
        """Read the body against a head already selected in this ledger traversal."""
        artifact_id = head.artifact_id
        content = self._read_content(head)
        if content is None:
            return None
        if sha256_text(content) != head.sha256 and self._transaction_marker(artifact_id).is_file():
            # Only the save commit window reads its previous complete version.
            # Ordinary native file edits remain visible, with the ledger hash
            # available to callers that must authenticate accepted bytes.
            previous = self._historical_content(head)
            if previous is None:
                return None
            content = previous
        return self.assemble(head, content)

    def versions(self, artifact_id: str, *, only_version: int | None = None) -> list[dict]:
        """一个身份的全部版本，版本升序，末位 = head。

        旧版正文：先找 run 内快照（`snapshot_dir/<id>@vN.<ext>`），再问 git
        （按账本里那一版的 sha256 在这条路径的历史里找同哈希的 blob）。都找不到
        时 `content` 为空串 —— 但 `content_hash` 永远在，消费方按哈希核对即可。
        """
        return [{**record, "content": read() or ""} for record, read in
                self.version_headers(artifact_id, only_version=only_version)]

    def version_headers(
        self, artifact_id: str, *, only_version: int | None = None,
    ) -> Iterator[tuple[dict, Callable[[], str | None]]]:
        """Yield metadata and its exact body reader from the same ledger fold.

        A header has no content field. The bound reader retains the original
        digest and save row even if another writer publishes a newer head.
        """
        index = self._read_index()
        if index is None:
            rows = self.rows()
            heads = self.heads(include_retired=True, rows=rows)
        else:
            rows, heads = index
        head = next((heads[key] for key in artifact_id_aliases(artifact_id) if key in heads), None)
        if head is None:
            return
        artifact_id = head.artifact_id
        patches = _freeze_patches(rows, artifact_id)
        for row in head.saves:
            version = int(row.get("version") or 1)
            if only_version is not None and version != only_version:
                continue
            frame = Head(
                artifact_id=artifact_id,
                artifact_type=canonical_artifact_type(str(row.get("type") or "")),
                name=canonical_artifact_name(str(row.get("type") or ""),
                                             str(row.get("name") or artifact_id)),
                path=str(row.get("path") or head.path),
                version=version,
                sha256=str(row.get("sha256") or ""),
                created_at=str(row.get("created_at") or ""),
                provenance=dict(row.get("provenance") or {}),
                produced_by_node_type=str(row.get("produced_by_node_type") or ""),
                produced_by_run_id=str(row.get("produced_by_run_id") or ""),
                metadata=dict(row.get("metadata") or {}),
                prev_sha256=row.get("prev_sha256") or None,
                amendment=dict(row["amendment"]) if isinstance(row.get("amendment"), dict) else None,
            )
            # 每一版各自折进冻结它那一行的补丁：v1 冻过、v2 修订、v3 再冻，历史里
            # v1 仍是冻结过的那一版。
            frame.metadata = {**frame.metadata, **patches.get(version, {})}
            header = self.assemble(frame, None)
            del header["content"]
            yield (copy.deepcopy(header) if index is not None else header,
                   partial(self.body_for_save, head, row))

    def body_for_save(self, head: Head, row: dict) -> str | None:
        """Read only the immutable bytes of a selected ledger save."""
        version = int(row.get("version") or 1)
        digest = row.get("sha256") or ""
        if version == head.version and not head.retired:
            content = self._read_content(head)
            if content is not None and sha256_text(content) == digest:
                return content
        frame = replace(head, version=version, sha256=digest, path=row.get("path") or head.path)
        return self._historical_content(frame)

    def latest_frozen(self, artifact_id: str) -> dict | None:
        head = self.head(artifact_id)
        if head is None or not head.frozen_version:
            return None
        for record in reversed(self.versions(artifact_id)):
            if record_version(record) == head.frozen_version:
                return record
        return None

    def _historical_content(self, frame: Head) -> str | None:
        from core.study_history import PLAN_TYPES
        if frame.artifact_type in PLAN_TYPES and re.fullmatch(r"[a-f0-9]{64}", frame.sha256):
            path = self.root / study_blob_path(frame.sha256)
            if path.resolve().is_relative_to(self.root.resolve()):
                try:
                    text = path.read_bytes().decode()
                    if sha256_text(text) == frame.sha256:
                        return text
                except (OSError, UnicodeError):
                    pass
        if self.snapshot_dir is not None:
            stem = Path(frame.path).stem
            ext = _EXT_RE.search(frame.path)
            candidate = self.snapshot_dir / f"{stem}@v{frame.version}{ext.group(0) if ext else ''}"
            try:
                text = candidate.read_bytes().decode("utf-8")
                if sha256_text(text) == frame.sha256:
                    return text
            except (OSError, UnicodeDecodeError):
                pass
        descriptor = self.root / ".research/workspace.json"
        if descriptor.is_file():
            try:
                directory = json.loads(descriptor.read_text()).get("evidence_archive")
                if directory:
                    body = Path(directory) / frame.sha256[:2] / frame.sha256[2:]
                    content = body.read_text(encoding="utf-8")
                    if sha256_text(content) == frame.sha256:
                        return content
            except (OSError, ValueError):
                pass
        return self._git_content(frame.path, frame.sha256)

    def _git_content(self, relative: str, sha256: str) -> str | None:
        """在这条路径的 git 历史里找 sha256 相同的那一版正文。"""
        key = (relative, sha256)
        if key in self._git_cache:
            return self._git_cache[key]
        found: str | None = None
        try:
            commits = subprocess.run(
                ["git", "-C", str(self.root), "log", "--format=%H", "--all", "--", relative],
                check=True, capture_output=True, text=True,
            ).stdout.split()
            for commit in commits:
                shown = subprocess.run(
                    ["git", "-C", str(self.root), "show", f"{commit}:{relative}"],
                    capture_output=True,
                )
                if shown.returncode != 0:
                    continue
                if hashlib.sha256(shown.stdout).hexdigest() == sha256:
                    found = shown.stdout.decode("utf-8", errors="replace")
                    break
        except (OSError, subprocess.SubprocessError):
            found = None
        self._git_cache[key] = found
        return found

    # ── 写 ──────────────────────────────────────────────────────────────

    def write_target(self, *, artifact_id: str, artifact_type: str,
                     content: str, directory: Path,
                     body_format: str | None = None) -> tuple[str, Path]:
        """Validate a body destination without changing its path identity.

        The owner is the originally allocated record directory. Following a
        later symlink must not silently move that allocation to another node,
        outside the store, or into runtime control. This is a host path check,
        not an OS guarantee against concurrent path replacement.
        """
        if body_format is not None and body_format not in _BODY_FORMATS:
            raise ValueError("Unsupported artifact body format")
        raw_root = Path(os.path.abspath(self.root))
        if raw_root.is_symlink():
            raise ValueError("record store root was redirected by a symlink")
        root = raw_root.resolve(strict=False)
        existing = self.head(artifact_id)
        if existing is not None and existing.path:
            relative = existing.path
            target = raw_root / relative
            owner = target.parent
            if body_format is not None:
                expected = root / owner.relative_to(raw_root)
                if not target.resolve(strict=False).is_relative_to(expected):
                    raise ValueError("existing record path resolves outside its allocated owner directory")
                target = target.with_suffix(_BODY_FORMATS[body_format])
                relative = target.relative_to(raw_root).as_posix()
        else:
            target = Path(directory) / f"{artifact_id}{_BODY_FORMATS[body_format] if body_format else extension_for(artifact_type, content)}"
            target = Path(os.path.abspath(target))
            owner = Path(os.path.abspath(directory))
            relative = ""
        try:
            owner_relative = owner.relative_to(raw_root)
        except ValueError as exc:
            raise ValueError(f"record owner must live under the store root: {owner}") from exc
        expected_owner = root / owner_relative
        resolved = target.resolve(strict=False)
        if not resolved.is_relative_to(expected_owner):
            raise ValueError(f"record path resolves outside its allocated owner directory: {target}")
        if not relative:
            relative = resolved.relative_to(root).as_posix()
        return relative, resolved

    def _transaction_marker(self, artifact_id: str) -> Path:
        from core.workspace_runtime import locks_for
        return locks_for(self.root) / "native-transactions" / hashlib.sha256(artifact_id.encode()).hexdigest()

    @_serialized
    def save(self, *, artifact_id: str, artifact_type: str, name: str, content: str,
             metadata: dict, directory: Path, created_at: str, provenance: dict,
             produced_by_node_type: str, produced_by_run_id: str,
             by_node: str, by_run: str, amendment: dict | None = None,
             body_format: str | None = None, plan_change: dict | None = None) -> dict:
        """落一版正文 + 一条 save 行。返回写入的 record（消费方形状）。

        `directory` 是首次落盘的目录；同一身份之后的版本沿用账本里的 path
        （路径即身份，创建即固定）。
        """
        # 冻结的事实只有一个出处：账本上的 freeze 行（读时折进 metadata）。save 行
        # 里不许自带 frozen/frozen_at —— 否则 `metadata.frozen` 就有了第二个真相源，
        # 读者按它判"已冻结"而账本从没钉死过它（模型面的写入口另有 reject_freeze_forgery
        # 当场驳回；这里管的是进程内的调用方和修订时原样抄来的旧 metadata）。
        metadata = {k: v for k, v in dict(metadata or {}).items() if k not in FREEZE_OWNED_METADATA}
        existing = self.head(artifact_id)
        artifact_type = canonical_artifact_type(artifact_type)
        name = canonical_artifact_name(artifact_type, name)
        if existing is not None and existing.path:
            artifact_id = existing.artifact_id
            relative = existing.path
            version = existing.version + 1
            prev_sha = existing.sha256
        else:
            version = 1
            prev_sha = None
        relative, target = self.write_target(artifact_id=artifact_id,
            artifact_type=artifact_type, content=content, directory=directory,
            body_format=body_format)
        payload = (content or "").encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        if artifact_type == "research_plan":
            if plan_change is not None and (
                not isinstance(plan_change, dict) or plan_change.get("kind") not in ("design", "editorial")
                or not isinstance(plan_change.get("reason"), str) or not plan_change["reason"].strip()
            ):
                raise ValueError("plan_change requires kind design or editorial and the actual reason")
            metadata.pop("plan_revision", None)
            same_body = existing is not None and existing.sha256 == digest
            if same_body and provenance.get("kind") == existing.provenance.get("kind") == "produced":
                # Compare the actual saved metadata, before any freeze projection. A different
                # path used to assemble identical bytes does not change the research plan.
                ignored = {"plan_revision", "content_assembled_from"}
                prior = existing.saves[-1].get("metadata") or {}
                same_metadata = ({k: v for k, v in prior.items() if k not in ignored} ==
                                 {k: v for k, v in metadata.items() if k not in ignored})
                if (same_metadata and by_node == existing.produced_by_node_type
                        and self._read_content(existing) == content):
                    return {**self.assemble(existing, content), "reused": True}
            if plan_change and plan_change.get("base_sha256") is not None:
                if existing is None or plan_change["base_sha256"] != existing.sha256:
                    raise ValueError("The research plan changed since the referenced version. Read the current plan before amending it.")
            if not existing:
                kind = "initial"
            elif same_body:
                kind = "metadata_only"
            else:
                kind = plan_change["kind"] if plan_change else "unclassified"
            metadata["plan_revision"] = {"kind": kind, "previous_version": version - 1 or None,
                                         "previous_sha256": prev_sha}
            if plan_change:
                metadata["plan_revision"]["declared_reason"] = plan_change["reason"].strip()
        elif plan_change is not None:
            raise ValueError("plan_change applies only to a research_plan")
        if (artifact_type == "manuscript" and existing and not existing.retired
                and existing.name == name and existing.sha256 == digest
                and provenance.get("kind") == existing.provenance.get("kind") == "produced"):
            from .artifact_delivery import same_manuscript_submission, same_submitted_files
            previous = (existing.delivery_observation or existing.saves[-1])["metadata"]
            if (same_manuscript_submission(previous, metadata,
                                           content_hash=digest, author_node=by_node, author_run=by_run)
                    and self._read_content(existing) == content):
                return {**self.assemble(existing, content), "reused": True}
            if (existing.produced_by_run_id == by_run and existing.produced_by_node_type == by_node
                    and same_submitted_files(previous, metadata, content_hash=digest, author_node=by_node,
                                             author_run=by_run) and self._read_content(existing) == content):
                existing.delivery_observation = self._append({"event": "manuscript_delivery_observation",
                    "id": artifact_id, "type": artifact_type, "version": existing.version,
                    "sha256": digest, "created_at": created_at, "by_node": by_node, "by_run": by_run,
                    "metadata": metadata})
                return {**self.assemble(existing, content), "reused": True}
        target.parent.mkdir(parents=True, exist_ok=True)
        if existing is not None and self.snapshot_dir is not None:
            self._snapshot(existing)
        from core.study_history import PLAN_TYPES
        if artifact_type in PLAN_TYPES:
            history = self.root / study_blob_path(digest)
            if not history.resolve().is_relative_to(self.root.resolve()):
                raise ValueError("Study history path outside the record store")
            history.parent.mkdir(parents=True, exist_ok=True)
            if not history.exists() or history.read_bytes() != payload:
                _replace_bytes(history, payload)
        if amendment and (existing is None or amendment.get("from_version") != existing.version):
            raise ValueError("Amendment parent changed; reload the current version")
        if existing and existing.frozen and existing.frozen_version == existing.version:
            if (amendment or {}).get("from_version") != existing.version:
                raise ValueError("Frozen version changed before save; reload and amend its current version")
        marker = self._transaction_marker(artifact_id)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        try:
            _replace_bytes(target, payload)
            row = {
                "event": "save",
                "id": artifact_id,
                "type": artifact_type,
                "name": name,
                "path": relative,
                "version": version,
                "sha256": digest,
                "created_at": created_at,
                "provenance": provenance,
                "produced_by_node_type": produced_by_node_type,
                "produced_by_run_id": produced_by_run_id,
                "metadata": metadata,
                "by_node": by_node,
                "by_run": by_run,
            }
            if artifact_type in PLAN_TYPES:
                row["study_blob"] = digest
            if prev_sha:
                row["prev_sha256"] = prev_sha
            if amendment is not None:
                row["amendment"] = amendment
            self._append(row)
        finally:
            marker.unlink(missing_ok=True)
        head = self.head(artifact_id)
        assert head is not None
        return self.assemble(head, content)

    @_serialized
    def freeze(self, artifact_id: str, *, metadata_patch: dict, by_node: str, by_run: str,
               frozen_at: str | None = None, expected_version: int | None = None,
               expected_hash: str | None = None) -> dict:
        """冻结 head：一条 freeze 行，文件一个字节不动。返回冻结后的 record。"""
        head = self.head(artifact_id)
        if head is None:
            raise KeyError(artifact_id)
        artifact_id = head.artifact_id
        body = self._read_content(head)
        if (body is None or sha256_text(body) != head.sha256
                or (expected_version is not None and expected_version != head.version)
                or (expected_hash is not None and expected_hash != head.sha256)):
            raise ValueError("Study version or bytes changed before pinning; reread its current version")
        if head.frozen and head.frozen_version == head.version:
            if metadata_patch.get("selected_test") and head.metadata.get("selected_test") != metadata_patch["selected_test"]:
                raise ValueError("This version was already pinned with a different test declaration")
            return self.assemble(head, body)
        stamp = frozen_at or datetime.now(timezone.utc).isoformat()
        patch = {**metadata_patch, "frozen": True, "frozen_at": stamp}
        self._append({
            "event": "freeze",
            "id": artifact_id,
            "version": head.version,
            "path": head.path,
            "sha256": head.sha256,
            "frozen_at": stamp,
            "by_node": by_node,
            "by_run": by_run,
            "metadata_patch": patch,
        })
        return self.record(artifact_id) or {}

    @_serialized
    def carry(self, rows: list[dict], **stamp: Any) -> list[dict]:
        """把**别的账本**里的行接到本账本末尾：行内容一字不改，只按本账本重新接链。

        给平台的会话恢复用（#1186）：恢复出来的会话有自己的 worktree、自己的账本，
        原会话冻结的产物要连同它们的账一起过来 —— save 行带着原产出方的出处，
        freeze 行带着冻结补丁 —— 新会话的 State 才认得它们是谁产的、是冻结的。
        只搬正文不搬账，新会话看到的是一个没有身份的文件，可以被当成新稿随手覆盖。

        `stamp` 的键附在每一行上，说明这一行是怎么到这本账里来的；`prev_row_sha256`
        是本账本的链，按本账本重算。本账本里已有的同一行（去掉链与 stamp 的键后
        逐键相等）不重复接 —— 重放一次恢复不会把账记两遍。返回真正接上的行。
        """
        local_keys = {"prev_row_sha256", *stamp}

        def identity(row: dict) -> str:
            return json.dumps({k: v for k, v in row.items() if k not in local_keys},
                              sort_keys=True, ensure_ascii=False)

        present = {identity(row) for row in self.rows()}
        carried: list[dict] = []
        for row in rows:
            key = identity(row)
            if key in present:
                continue
            present.add(key)
            body = {k: v for k, v in row.items() if k != "prev_row_sha256"}
            carried.append(self._append({**body, **stamp}))
        return carried

    @_serialized
    def retire(self, artifact_id: str, *, reason: str, by_node: str, by_run: str) -> bool:
        """撤下一个未冻结的身份：文件删掉，账本留一行。冻结的拒绝。"""
        head = self.head(artifact_id)
        if head is None:
            return False
        artifact_id = head.artifact_id
        if head.frozen and head.frozen_version == head.version:
            raise PermissionError(f"{artifact_id} 已冻结，不能撤下")
        try:
            self.abs_path(head).unlink()
        except OSError:
            pass
        self._append({
            "event": "retire",
            "id": artifact_id,
            "version": head.version,
            "path": head.path,
            "reason": reason,
            "at": datetime.now(timezone.utc).isoformat(),
            "by_node": by_node,
            "by_run": by_run,
        })
        return True

    def _snapshot(self, head: Head) -> Path | None:
        """覆盖前把当前版本抄进 snapshot_dir —— run 内撤销用，随 run 生灭。"""
        if self.snapshot_dir is None:
            return None
        content = self._read_content(head)
        if content is None:
            return None
        stem = Path(head.path).stem
        ext = _EXT_RE.search(head.path)
        target = self.snapshot_dir / f"{stem}@v{head.version}{ext.group(0) if ext else ''}"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(content.encode("utf-8"))
        return target

    def snapshot_path(self, head: Head) -> Path | None:
        if self.snapshot_dir is None:
            return None
        stem = Path(head.path).stem
        ext = _EXT_RE.search(head.path)
        return self.snapshot_dir / f"{stem}@v{head.version}{ext.group(0) if ext else ''}"

    def _relative(self, target: Path) -> str:
        try:
            return target.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError as exc:
            raise ValueError(f"record must live under the store root {self.root}: {target}") from exc


def _freeze_patches(rows: list[dict], artifact_id: str) -> dict[int, dict]:
    """Index the first freeze patch per version, preserving ledger order."""
    patches = {}
    for row in rows:
        if row.get("event") == "freeze" and str(row.get("id")) == artifact_id:
            patch = row.get("metadata_patch")
            patches.setdefault(int(row.get("version") or 0),
                               patch if isinstance(patch, dict) else {"frozen": True})
    return patches


# ── 工作区级便捷入口 ───────────────────────────────────────────────────────

def workspace_store(worktree: Path | str, snapshot_dir: Path | str | None = None) -> RecordStore:
    root = Path(worktree)
    return RecordStore(root, root / LEDGER_RELATIVE, snapshot_dir)


def iter_heads(worktree: Path | str | None, *, artifact_type: str | None = None) -> Iterator[Head]:
    """工作区里全部记录的 head（可按类型过滤），按 created_at 升序。"""
    if not worktree:
        return
    if artifact_type:
        artifact_type = canonical_artifact_type(artifact_type)
    store = workspace_store(worktree)
    heads = [h for h in store.heads().values() if not artifact_type or h.artifact_type == artifact_type]
    heads.sort(key=lambda h: (h.created_at, h.artifact_id))
    yield from heads


def write_record(worktree: Path | str, *, artifact_type: str, name: str, content: str,
                 directory: str, metadata: dict | None = None,
                 produced_by_node_type: str = "", produced_by_run_id: str = "",
                 created_at: str | None = None, frozen: bool = False,
                 provenance: dict | None = None) -> dict:
    """不经 State 直接落一份记录 —— 给夹具、导入脚本、平台侧工具用。

    走的是同一个 RecordStore：正文落 `<directory>/<type>__<slug>.<ext>`，账本一行；
    `frozen=True` 再追一行 freeze。返回 record（消费方形状）。
    """
    from core.artifact_provenance import produced

    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", (name or "").strip()).strip("_") or "unnamed"
    artifact_id = f"{artifact_type}__{slug}"
    root = Path(worktree)
    store = workspace_store(root)
    node = produced_by_node_type or "framework"
    run = produced_by_run_id or "fixture"
    record = store.save(
        artifact_id=artifact_id, artifact_type=artifact_type, name=name, content=content,
        metadata=dict(metadata or {}), directory=root / directory,
        created_at=created_at or datetime.now(timezone.utc).isoformat(),
        provenance=provenance or produced(node, run),
        produced_by_node_type=node, produced_by_run_id=run, by_node=node, by_run=run,
    )
    if frozen:
        record = store.freeze(artifact_id, metadata_patch={}, by_node=node, by_run=run)
    return {"id": artifact_id, **record}
