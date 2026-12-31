"""项目记忆 —— Git worktree 里的一个 Markdown 文件，没有第二个。

## 四层模型（见 docs/RFC_MEMORY_REBUILD_20260821.md）

    层      变化速率    权威            落盘           送达
    ────────────────────────────────────────────────────────────────
    宪法    ~从不      用户            本模块          每轮冻结前缀
    局面    每 run     盘面事实         **不落盘**      现算注入
    手册    缓慢积累    任意节点         本模块          切片 + 首用附单
    日志    追加       框架            已存在三份      从不注入

本模块只管**落盘的那两层**：宪法与手册。局面由 `core.research_situation`
现算（写下来的"现状"必然漂移）；日志已经有 transcript / Git / 决策账本
三份权威载体，不再写第四份。

## 为什么手册没有候选队列

「这条经验值不值得留」的判据，在写下它的那一刻**不具备**。设在出生处的门
只能拦掉一部分放过一部分，两边都不对 —— 实测代价是 47% 的候选从未被加工、
最老积压 49 天。所以手册是**零门禁 + 机械约束 + 惰性维护**：
写入即入册，去重/结构由机械保证，curator 只做维护（合并、退休、呈现矛盾），
不做准入。这与 project 层 KB 是同一条判断。

## 节级所有制

每一节有且只有一个写者，且是**机械核对**的（不是 prompt 约定）：

    研究目标 / 科研铁律   用户（经调度器转录，须引文逐字核对）
    叙事                 调度器（覆写语义，白板心智模型）
    手册·坑 / 手册·方法   任意节点，经 `memory_note` 入册，`memory_review` 复核

通用 `write_file` 对 MEMORY.md **对所有节点拒绝**（含 curator）——
写入口只有本模块，否则所有制就只是注释。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import unicodedata
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Iterable

from core import manual_sources
from shared.lib import filelock

log = logging.getLogger(__name__)

MEMORY_FILENAME = "MEMORY.md"

# ── 节 ──────────────────────────────────────────────────────────────────────

SECTION_GOAL = "goal"                  # 研究目标（用户原话）
SECTION_LAW = "law"                    # 科研铁律（用户立的规矩）
SECTION_NARRATIVE = "narrative"        # 叙事（为什么走这条路）
SECTION_PITFALL = "manual_pitfall"     # 手册·坑
SECTION_METHOD = "manual_method"       # 手册·方法

#: 写者归属。`user` 表示须引文核对；`_orchestrator` 表示单节点覆写；
#: `*` 表示任意节点，经结构化操作入册、更正或撤回。
SECTION_OWNER = {
    SECTION_GOAL: "user",
    SECTION_LAW: "user",
    SECTION_NARRATIVE: "_orchestrator",
    SECTION_PITFALL: "*",
    SECTION_METHOD: "*",
}

SECTION_TITLE = {
    SECTION_GOAL: "研究目标",
    SECTION_LAW: "科研铁律",
    SECTION_NARRATIVE: "叙事",
    SECTION_PITFALL: "手册 · 坑",
    SECTION_METHOD: "手册 · 方法",
}

#: 手册两节 —— 结构化条目，不能自由覆写。
MANUAL_SECTIONS = (SECTION_PITFALL, SECTION_METHOD)

#: 铁律也是结构化条目：每条要能**单独撤销**，并且带自己的出处。
#: 整节覆写会让一条新律顺手抹掉旧律，而铁律恰恰是最不该被顺手抹掉的东西。
ENTRY_SECTIONS = MANUAL_SECTIONS + (SECTION_LAW,)

SECTIONS = (SECTION_GOAL, SECTION_LAW, SECTION_NARRATIVE,
            SECTION_PITFALL, SECTION_METHOD)

# ── 预算 ────────────────────────────────────────────────────────────────────
#
# 手册**不设条数上限**：它是参考区，靠 applies_to 切片送达，不全文注入。
# 真正要守的是各送达通道的常数预算（见 core.memory_delivery）。
# 拒绝新教训来保住文件大小是本末倒置 —— 总量压力由遗忘作业消化。

#: 宪法两节的注入预算。长于这个数说明写的不是宪法。
CONSTITUTION_BYTE_CAP = 2_048
#: 叙事节预算（白板语义：一块板子，不是一本日志）。
NARRATIVE_BYTE_CAP = 2_048

#: 手册条目的最短长度 —— 比这更短的不构成一条教训。
MIN_ENTRY_CHARS = 8
#: 只提示相似候选，不能凭词集重叠决定同一性。
NEAR_DUP_JACCARD = 0.75
#: 独立运行多次报告同一问题才提示人工核查。记录次数不证明故障成立。
DEFECT_RECURRENCE = int(os.getenv("HARNESS_MEMORY_DEFECT_RECURRENCE", "5"))

_OPEN = "<!-- section:{name} -->"
_CLOSE = "<!-- /section:{name} -->"
#: 手册条目的机读尾注。人读正文，机器读这一行。
_META_RE = re.compile(
    r"<!--\s*@\s*(?P<body>.*?)\s*-->", re.DOTALL)


class MemoryError_(RuntimeError):
    """记忆写入被机械约束拒绝。"""


# ── 路径：全框架唯一解析点 ──────────────────────────────────────────────────
#
# 上一代这个不变量只是注释，被绕开了 5 处，造成过"两份互不相干的记忆"。
# 现在它是唯一路径 —— 没有 project_root 分支可绕。


def memory_path(state: Any) -> Path | None:
    """本项目的 MEMORY.md。没绑 worktree 的匿名 run 没有项目记忆。"""
    wt = getattr(state, "project_worktree", None)
    return (Path(wt) / MEMORY_FILENAME) if wt else None


# ── 文档级读写 ──────────────────────────────────────────────────────────────


def read_document(state: Any) -> str:
    p = memory_path(state)
    if p is None or not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        log.debug("read MEMORY.md failed: %s", e)
        return ""


def _block_re(name: str) -> re.Pattern[str]:
    return re.compile(
        re.escape(_OPEN.format(name=name)) + r"\n?(?P<body>.*?)\n?"
        + re.escape(_CLOSE.format(name=name)), re.DOTALL)


@dataclass
class _Document:
    """Per-state immutable source view. Derived indexes never enter hook_state."""
    generation: tuple
    text: str = field(default="", repr=False)

    @cached_property
    def sections(self) -> dict[str, str]:
        return {name: m.group("body").strip() for name in SECTIONS
                if (m := _block_re(name).search(self.text))}

    @cached_property
    def manual(self) -> list[ManualEntry]:
        entries = [entry for name in MANUAL_SECTIONS
                   for entry in parse_entries(self.sections.get(name, ""), name)]
        # An older manual can contain the identical statement at multiple
        # addresses. Apply the same exact-body veto as manual_conflict before
        # indexing by ID, section or tool, without rewriting other records.
        displaced = {d for e in entries for d in e.prior_digests}
        if displaced:
            for entry in entries:
                if _text_digest(entry.text) in displaced:
                    entry.inactive_reason = "superseded_manual"
        return entries

    @cached_property
    def by_tool(self) -> dict[str, list[ManualEntry]]:
        index = {}
        for entry in self.manual:
            for tool in entry.tools:
                index.setdefault(tool, []).append(entry)
        return index

    @cached_property
    def by_id(self) -> dict[str, list[ManualEntry]]:
        index = {}
        for entry in self.manual:
            index.setdefault(entry.entry_id, []).append(entry)
        return index

    @cached_property
    def bound(self) -> tuple[ManualEntry, ...]:
        return tuple(entry for entry in self.manual if entry.source_pins)

    @cached_property
    def audit_candidates(self) -> tuple[ManualEntry, ...]:
        return tuple(entry for entry in self.manual if _audit_match(entry))

    @cached_property
    def runtime_bound(self) -> bool:
        return any(entry.runtime_digest for entry in self.manual)


def _document(state: Any, *, required: bool = False) -> _Document:
    path = memory_path(state)
    if path is None:
        return _Document(())
    try:
        stat = path.stat()
    except FileNotFoundError:
        return _Document(())
    except OSError:
        if required:
            raise
        return _Document(())
    version = (path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    cached = getattr(state, "_memory_document", None)
    if cached is None or cached.generation != version:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            if required:
                raise
            # A best-effort legacy or unavailable view must never populate
            # the cache shared with the mandatory project policy.
            return _Document((), read_document(state))
        cached = _Document(version, text)
        if cached.text and hasattr(state, "__dict__"):
            state._memory_document = cached
    return cached


def read_section(state: Any, name: str) -> str:
    return _document(state).sections.get(name, "")


def open_decisions(state: Any) -> list[dict]:
    """Read opaque, workspace-local forecasts separately from user-authored rules."""
    if not getattr(state, "project_id", None):
        return []
    import sqlite3
    from core.research_learning import Notebook
    try:
        rows = Notebook(state, read_only=True).unresolved(limit=3)
        return [{
            "kind": "decision", "title": "待核决策", "id": "decision-" + row["id"],
            "content": (f'{row["body"]["question"]} → {row["body"]["choice"]}'
                        f'。重新评估条件：{row["body"]["falsifier"]}'),
            "run_id": row["body"]["run"], "reopen_if": row["body"]["falsifier"],
            "created_at": datetime.fromtimestamp(row["at"], timezone.utc).isoformat(),
        } for row in rows]
    except (AttributeError, KeyError, OSError, ValueError, TypeError, sqlite3.Error) as exc:
        # An unavailable optional projection cannot block delivery of user rules.
        log.warning("Cannot read open project decisions: %s", type(exc).__name__)
        return []


def _prologue(document: str) -> str:
    """所有分节之外的正文 —— 人手写的、或本机制之前的历史内容。

    迁移不是删除：老 MEMORY.md 整份是无标记正文，必须原样留着，
    否则第一次分节写入就把历史吃掉了（2026-08-18 真出过这个事故）。
    """
    rest = document or ""
    for n in SECTIONS:
        rest = _block_re(n).sub("", rest)
    return rest.strip()


def legacy_notes(state: Any) -> str:
    """保留未分节的历史正文，过滤模板、标题与注释。历史视图不截断人工记录。"""
    text = re.sub(r"<!--.*?-->", "", _prologue(read_document(state)), flags=re.DOTALL)
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(
            (
                "#",
                "这是这个项目唯一的记忆，由整理后的条目组成。",
                "This is the project's single, curated memory.",
                "This is the canonical, curated memory for the research Project.",
            )
        ):
            continue
        if line in {"- 确定这个项目可以衡量的研究目标。",
                    "- Set the project's measurable research goals.",
                    "- Establish the Project's measurable research goals."}:
            continue
        lines.append(raw)
    return "\n".join(lines).strip()


def legacy_orientation_lines(state: Any) -> list[str]:
    """只取未分节的历史补注。已分节内容由 memory_delivery 按各自来源送达。"""
    lines = []
    for raw in legacy_notes(state).splitlines():
        line = raw.strip()
        if not line:
            continue
        lines.append(line if len(line) <= 240 else "（长条目请读 MEMORY.md 原文）")
        if len(lines) == 8:
            break
    return lines


def _render(document: str, name: str, body: str) -> str:
    """把 name 那一节换成 body，其余（含别的节与无标记正文）原样保留。"""
    block = f"{_OPEN.format(name=name)}\n{body.strip()}\n{_CLOSE.format(name=name)}"
    pat = _block_re(name)
    if pat.search(document or ""):
        return pat.sub(lambda _m: block, document, count=1).strip() + "\n"
    kept: list[str] = []
    pro = _prologue(document or "")
    if pro:
        kept.append(pro)
    for other in SECTIONS:
        if other == name:
            continue
        m = _block_re(other).search(document or "")
        if m and m.group("body").strip():
            kept.append(f"{_OPEN.format(name=other)}\n{m.group('body').strip()}\n"
                        f"{_CLOSE.format(name=other)}")
    kept.append(block)
    return "\n\n".join(kept).strip() + "\n"


def _write_document(state: Any, text: str) -> None:
    p = memory_path(state)
    if p is None:
        raise MemoryError_("本 run 没有绑定 Project worktree —— 没有项目记忆可写")
    p.parent.mkdir(parents=True, exist_ok=True)
    # Readers must see either complete revision, including after interruption.
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent,
                                         prefix=".memory-", suffix=".tmp", delete=False) as stream:
            pending = Path(stream.name)
            stream.write(text if text.endswith("\n") else text + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(pending, p.stat().st_mode & 0o777 if p.exists() else 0o644)
        os.replace(pending, p)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


class _Lock:
    """MEMORY.md 的写锁。

    上一代无锁：read-modify-write 整表重写 vs 并发 append，实测会**静默吞掉**
    记录。并行 subagent 是常态，所以锁不是可选项。
    """

    #: 锁落在项目自己的锁目录里 —— 那里已经是 gitignored 的（建仓时就写死了
    #: `.research/locks/`）。
    #:
    #: 以前锁是 `MEMORY.md.lock`，就摆在 MEMORY.md 边上：一个 0 字节的文件，
    #: **未跟踪、不被忽略**，于是它出现在用户的文件树里、出现在"这一轮改了
    #: 什么"的见证里、也占着 checkpoint 的一行。锁是框架的内务，不是研究产出
    #: —— 内务有自己的地方，把它放到那儿去，比在展示层写一条"别显示这个名字"
    #: 的规则要短，而且新的锁自动落对。
    _LOCKS_RELATIVE = (".research", "locks")

    def __init__(self, path: Path) -> None:
        self._lock_path = path.parent.joinpath(*self._LOCKS_RELATIVE) / f"{path.name}.lock"
        self._fh = None

    def __enter__(self):
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self._lock_path.open("a+")
        filelock.acquire(self._fh)
        return self

    def __exit__(self, *exc) -> None:
        if self._fh is not None:
            filelock.release(self._fh)
            self._fh.close()
            self._fh = None


def _locked(state: Any):
    p = memory_path(state)
    if p is None:
        raise MemoryError_("本 run 没有绑定 Project worktree —— 没有项目记忆可写")
    return _Lock(p)


# ── 节写入（所有制核对在调用方 core.memory_tools，这里是机制）────────────────


def write_section(state: Any, name: str, body: str, *, expected: str | None = None) -> dict:
    """覆写一节。**手册两节不走这里** —— 它们使用结构化写入。"""
    if name not in SECTIONS:
        raise MemoryError_(f"未知节 {name!r}，合法值：{list(SECTIONS)}")
    if name in MANUAL_SECTIONS:
        raise MemoryError_(
            f"{name!r} 是手册节，只能用 memory_note 逐条追加 —— "
            "整节覆写会把别人写的教训一次抹掉")
    if name == SECTION_LAW:
        raise MemoryError_(
            "科研铁律逐条追加（memory_write 会走 append_law），不整节覆写 —— "
            "一条新律不该顺手抹掉旧律")
    cap = CONSTITUTION_BYTE_CAP if name in (SECTION_GOAL, SECTION_LAW) \
        else NARRATIVE_BYTE_CAP
    n = len(body.encode("utf-8"))
    if n > cap:
        raise MemoryError_(
            f"{SECTION_TITLE[name]} 写入 {n} 字节，超预算 {cap}。"
            f"这一节长到这个程度说明写进了不属于它的东西："
            f"经过程细节属手册（memory_note），现状属局面（框架现算，不落盘）。")
    with _locked(state):
        document = read_document(state)
        prior = _block_re(name).search(document)
        if expected is not None and (prior.group("body").strip() if prior else "") != expected:
            raise MemoryError_("项目目标与读取时不同，请核对当前目标和本次委托。")
        _write_document(state, _render(document, name, body))
    return {"status": "success", "section": name, "bytes": n}


# ── 铁律条目 ────────────────────────────────────────────────────────────────


@dataclass
class LawEntry:
    """一条科研铁律：**模型抽象的措辞** + **用户说过的出处**。

    为什么正文不是用户原话：用户的话往往零散、口语、跨好几轮，而且他常常
    不会说"你要长期遵守"，只是**反复强调**同一件事。把它变成一条能在 review
    时逐条回答的规矩，需要抽象、需要写得干练明确 —— 那是模型的活。

    为什么必须带出处：如果正文由模型写、又不要求出处，模型就能凭空立法，
    而铁律会被机械地在每次审查里执行。所以机械层核验的是**出处真实存在**
    （逐条在本 session 的用户消息里能找到），不是正文逐字相符。

    这跟 org 知识卡是同一条判断：晋升是**改写**不是搬运，改写后靠
    `promoted_from` 保住可审计性。判据搞混的代价这个仓库付过 ——
    「出自用户」和「逐字等于用户说的话」是两件事。
    """

    text: str
    derived_from: tuple[str, ...] = ()
    at: str = ""

    def meta_line(self) -> str:
        srcs = " ; ".join(s.replace("|", "/")[:60] for s in self.derived_from)
        bits = [f"derived={len(self.derived_from)}"]
        if self.at:
            bits.append(f"at={self.at}")
        if srcs:
            bits.append(f"src={srcs}")
        return "<!-- @ " + " | ".join(bits) + " -->"

    def render(self) -> str:
        return f"- {self.text.strip()}\n  {self.meta_line()}"

    def as_dict(self) -> dict:
        return {"text": self.text, "derived_from": list(self.derived_from),
                "at": self.at}


def parse_laws(body: str) -> list[LawEntry]:
    out: list[LawEntry] = []
    cur: str | None = None
    for line in (body or "").splitlines():
        meta = _META_RE.search(line)
        if meta and cur:
            m = _parse_meta(meta.group("body"))
            out.append(LawEntry(
                text=cur, at=m.get("at", ""),
                derived_from=tuple(s.strip() for s in (m.get("src") or "").split(";")
                                   if s.strip())))
            cur = None
            continue
        if line.strip().startswith("- "):
            if cur:
                out.append(LawEntry(text=cur))
            cur = line.strip()[2:].strip()
    if cur:
        out.append(LawEntry(text=cur))
    return [e for e in out if e.text]


def project_policy(state: Any, *, required: bool = False) -> tuple[str, list[LawEntry]]:
    """Read goal and rules from a single file version, including after replacement."""
    sections = _document(state, required=required).sections
    return sections.get(SECTION_GOAL, "").strip(), parse_laws(sections.get(SECTION_LAW, ""))


def laws(state: Any) -> list[LawEntry]:
    return parse_laws(read_section(state, SECTION_LAW))


def law_digest(rules: Iterable[LawEntry]) -> str:
    """CAS check for corrections, including rules added by another node."""
    return hashlib.sha256("\n".join(e.render() for e in rules).encode()).hexdigest()


def append_law(state: Any, *, text: str, derived_from: Iterable[str],
               replaces: str | None = None, expected: str | None = None) -> dict:
    """立一条铁律。正文由调用方抽象，出处由框架核验（核验在工具层）。"""
    text = " ".join((text or "").split())
    srcs = tuple(dict.fromkeys(" ".join(s.split()) for s in derived_from if s and s.strip()))
    if not text or not srcs or any("<!--" in s or "-->" in s for s in (text, *srcs)):
        raise MemoryError_("铁律和出处必须有内容，不能带结构标记。")
    with _locked(state):
        doc = read_document(state)
        existing = parse_laws(read_section(state, SECTION_LAW))
        if expected is not None and law_digest(existing) != expected:
            return {"status": "error", "code": "stale_law", "error": "请重新读取现行规则。"}
        if replaces is not None:
            hits = [i for i, rule in enumerate(existing) if rule.text == replaces]
            if len(hits) != 1:
                return {"status": "error", "code": "stale_law", "error": "旧规则已变化或不唯一。"}
            if replaces != text:
                existing.pop(hits[0])
        for e in existing:
            if e.text == text:
                if replaces and replaces != text:
                    return {"status": "error", "code": "conflicting_law", "error": "新规则已经存在。"}
                return {"status": "success", "created": False,
                        "note": "这条铁律已经在了，没有重复添加。"}
        entry = LawEntry(text=text, derived_from=srcs, at=_now()[:10])
        existing.append(entry)
        body = "\n".join(x.render() for x in existing)
        if len(body.encode("utf-8")) > CONSTITUTION_BYTE_CAP:
            raise MemoryError_(
                f"铁律总量超预算 {CONSTITUTION_BYTE_CAP} 字节。"
                "铁律多到这个程度就不是铁律了 —— 先撤掉不再适用的"
                "（memory_write(section='law', retire=<正文前缀>)），"
                "或者把过程细节挪去手册（memory_note）。")
        _write_document(state, _render(doc, SECTION_LAW, body))
    return {"status": "success", "created": True, "entry": entry.as_dict(),
            "replaced": bool(replaces), "revision": law_digest(existing)}


def retire_law(state: Any, prefix: str, *, expected: str | None = None) -> dict:
    """撤一条铁律 —— 只有用户能撤，判据在工具层。

    定位判据是**唯一匹配**，不是前缀长度。长度阈值是个 Latin 中心的坏判据：
    中文五个字往往已经唯一，而英文二十个字符可能还匹配三条。真正要防的是
    "一个前缀撤掉了好几条"，那就直接判它。
    """
    p = _norm(prefix)
    if not p:
        return {"status": "error", "code": "empty_prefix",
                "error": "给一段正文前缀"}
    with _locked(state):
        existing = parse_laws(read_section(state, SECTION_LAW))
        if expected is not None and law_digest(existing) != expected:
            return {"status": "error", "code": "stale_law", "error": "请重新读取现行规则。"}
        hits = [e for e in existing if _norm(e.text).startswith(p)]
        if len(hits) > 1:
            return {"status": "error", "code": "ambiguous_prefix",
                    "error": f"{prefix[:40]!r} 匹配到 {len(hits)} 条铁律 —— "
                             "给更长的前缀，撤错一条比撤不掉贵得多",
                    "matches": [e.text[:60] for e in hits]}
        keep = [e for e in existing if not _norm(e.text).startswith(p)]
        if len(keep) == len(existing):
            return {"status": "error", "code": "not_found",
                    "error": f"没有以 {prefix[:40]!r} 开头的铁律",
                    "current": [e.text[:60] for e in existing]}
        _write_document(state, _render(read_document(state), SECTION_LAW,
                                       "\n".join(x.render() for x in keep)))
    return {"status": "success", "retired": len(existing) - len(keep)}


# ── 手册条目 ────────────────────────────────────────────────────────────────


def _runtime_digest() -> str:
    from core.runtime_build import facts
    return str(facts().get("sourceSha256") or "")


def _legacy_tool_failure(entry: "ManualEntry") -> str:
    # Only literal universal failure claims about a tool already named by the
    # author. Ordinary conditional warnings must survive successful calls.
    if entry.section != SECTION_PITFALL:
        return ""
    for tool in entry.tools:
        if re.search(r"(?<![a-zA-Z0-9_])" + re.escape(tool)
                     + r"(?:\s+therefore)?\s*(?:always (?:fails?|returns? (?:an? )?['\x22‘“]?(?:no |error|failure))"
                       r"|总是失败|始终失败|每次都失败)", entry.text, re.I):
            return tool
    return ""


@dataclass
class ManualEntry:
    """一条手册条目。

    `applies_to` 是**送达的地址**，也是**遗忘的判据** —— 一个字段解两个问题。
    写不出适用面的教训，与写不出 why 的知识卡同理：还没想清楚，不配入册。
    """

    text: str
    tools: tuple[str, ...] = ()
    nodes: tuple[str, ...] = ()
    run_id: str = ""
    commit: str = ""
    seen: int = 1
    last_seen: str = ""
    defect: bool = False
    section: str = SECTION_PITFALL
    entry_id: str = ""
    revision: int = 1
    created_at: str = ""
    updated_at: str = ""
    evidence_runs: tuple[str, ...] = ()
    evidence_commits: tuple[str, ...] = ()
    failure_tool: str = ""
    runtime_digest: str = ""
    counterexample_run: str = ""
    source_pins: manual_sources.Pins = ()
    prior_digests: tuple[str, ...] = ()
    change: str = ""
    change_reason: str = ""
    change_run: str = ""
    inactive_reason: str = ""  # Computed at read time, never authoritative.

    @property
    def source_files(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.source_pins)

    def __post_init__(self) -> None:
        from core.naming import canonical_node_type, canonical_tool_name

        # Addresses are a runtime view; reading an old MEMORY.md leaves its
        # bytes and the lesson text unchanged, including during forgetting.
        self.nodes = tuple(dict.fromkeys(canonical_node_type(node) for node in self.nodes))
        self.tools = tuple(dict.fromkeys(canonical_tool_name(tool) for tool in self.tools))
        if not self.failure_tool:
            self.failure_tool = _legacy_tool_failure(self)
        if not self.entry_id:
            signature = f"{self.section}|{_exact_norm(self.text)}"
            if self.failure_tool:
                signature += f"|failure:{self.failure_tool}"
            self.entry_id = "mem_" + hashlib.sha256(signature.encode()).hexdigest()[:16]
        self.evidence_runs = tuple(dict.fromkeys((*self.evidence_runs, *((self.run_id,) if self.run_id else ()))))
        self.evidence_commits = tuple(dict.fromkeys((*self.evidence_commits, *((self.commit,) if self.commit else ()))))

    @property
    def status(self) -> str:
        if self.inactive_reason == "verified_zero_hit_audit":
            return "archived"
        return "stale" if self.inactive_reason else "active"

    @property
    def repeated_report(self) -> bool:
        """Distinct reporting runs justify a review, never an automatic diagnosis."""
        return (self.section == SECTION_PITFALL and not self.inactive_reason
                and len(self.evidence_runs) >= DEFECT_RECURRENCE)

    def meta_line(self) -> str:
        bits = [f"id={self.entry_id}", f"revision={self.revision}"]
        if self.tools:
            bits.append("tools=" + ",".join(self.tools))
        if self.nodes:
            bits.append("nodes=" + ",".join(self.nodes))
        if self.run_id:
            bits.append("run=" + self.run_id)
        if self.commit:
            bits.append("commit=" + self.commit)
        if self.failure_tool:
            bits.append("failure_tool=" + self.failure_tool)
        if self.runtime_digest:
            bits.append("runtime_digest=" + self.runtime_digest)
        if self.counterexample_run:
            bits.append("counterexample_run=" + self.counterexample_run)
        if self.evidence_runs:
            bits.append("runs=" + ",".join(self.evidence_runs))
        if self.evidence_commits:
            bits.append("commits=" + ",".join(self.evidence_commits))
        if self.created_at:
            bits.append("created=" + self.created_at)
        if self.updated_at:
            bits.append("updated=" + self.updated_at)
        bits.append(f"seen={self.seen}")
        if self.last_seen:
            bits.append("last=" + self.last_seen)
        if self.defect:
            bits.append("defect=1")
        if self.source_pins or self.change or self.prior_digests:
            # Keep the existing pipe-delimited envelope. Reasons and filenames
            # are opaque data, never section markers or additional attributes.
            record = json.dumps([self.source_pins, self.prior_digests, self.change,
                                 self.change_reason, self.change_run], separators=(",", ":"))
            bits.append("schema=2")
            bits.append("record=" + record.replace("|", r"\u007c").replace("<", r"\u003c").replace(">", r"\u003e"))
        return "<!-- @ " + " | ".join(bits) + " -->"

    def render(self) -> str:
        head = "- " + self.text.strip().replace("\n", " ")
        return f"{head}\n  {self.meta_line()}"

    def as_dict(self) -> dict:
        return {"text": self.text, "tools": list(self.tools),
                "nodes": list(self.nodes), "run_id": self.run_id,
                "commit": self.commit, "seen": self.seen,
                "last_seen": self.last_seen, "defect": self.defect,
                "section": self.section, "id": self.entry_id, "revision": self.revision,
                "failure_tool": self.failure_tool, "runtime_digest": self.runtime_digest,
                "counterexample_run": self.counterexample_run,
                "reason": self.inactive_reason, "status": self.status,
                "source_files": list(self.source_files),
                "change": self.change, "change_reason": self.change_reason, "change_run": self.change_run,
                "created_at": self.created_at, "updated_at": self.updated_at,
                "evidence_runs": list(self.evidence_runs), "evidence_commits": list(self.evidence_commits)}


def _parse_meta(raw: str) -> dict:
    out: dict[str, Any] = {}
    for part in raw.split("|"):
        if "=" not in part:
            continue
        k, _, v = part.partition("=")
        out[k.strip()] = v.strip()
    return out


def _manual_record(meta: dict) -> dict:
    if "record" not in meta:
        return {"change": "invalid"} if "schema" in meta else {}
    try:
        pins, prior, change, reason, run = json.loads(meta["record"])
        if (not isinstance(pins, list) or len(pins) > manual_sources.MAX_FILES
                or not isinstance(prior, list) or not all(isinstance(x, str) for x in (reason, run))
                or change not in ("", "correct", "retract", "merge", "retire")
                or any(not isinstance(p, list) or len(p) != 2
                       or not isinstance(p[0], str) or not p[0].startswith("project/")
                       or not re.fullmatch("[0-9a-f]{64}", p[1]) for p in pins)
                or any(not re.fullmatch("[0-9a-f]{64}", item) for item in prior)):
            raise ValueError("Invalid manual record")
        return dict(source_pins=tuple(tuple(p) for p in pins), prior_digests=tuple(prior),
                    change=change, change_reason=reason, change_run=run)
    except (TypeError, ValueError, RecursionError):
        # A damaged binding must never turn into unconditional guidance.
        return {"change": "invalid"}


def parse_entries(body: str, section: str) -> list[ManualEntry]:
    """把一节正文解析回条目。解析不了的行**不丢** —— 当作无元信息的条目留着。"""
    entries: list[ManualEntry] = []
    cur_text: list[str] = []
    cur_meta: dict | None = None

    def flush() -> None:
        if not cur_text:
            return
        text = " ".join(t.strip() for t in cur_text).strip()
        if not text:
            return
        m = cur_meta or {}
        entries.append(ManualEntry(
            text=text,
            tools=tuple(t for t in (m.get("tools") or "").split(",") if t),
            nodes=tuple(t for t in (m.get("nodes") or "").split(",") if t),
            run_id=m.get("run", ""), commit=m.get("commit", ""),
            failure_tool=m.get("failure_tool", ""), runtime_digest=m.get("runtime_digest", ""),
            counterexample_run=m.get("counterexample_run", ""),
            seen=_positive_int(m.get("seen")), last_seen=m.get("last", ""),
            defect=bool(m.get("defect")), section=section,
            entry_id=m.get("id", ""), revision=_positive_int(m.get("revision")),
            created_at=m.get("created", ""), updated_at=m.get("updated", ""),
            evidence_runs=tuple(x for x in (m.get("runs") or "").split(",") if x),
            evidence_commits=tuple(x for x in (m.get("commits") or "").split(",") if x),
            **_manual_record(m),
        ))

    for line in (body or "").splitlines():
        meta = _META_RE.search(line)
        if meta:
            cur_meta = _parse_meta(meta.group("body")) if cur_meta is None else {"record": ""}
            continue
        if re.match(r"\s*<!--\s*@", line):
            # Truncation must not turn a versioned record into a legacy note.
            cur_meta = {"record": ""}
            continue
        if line.strip().startswith("- "):
            flush()
            cur_text = [line.strip()[2:]]
            cur_meta = None
        elif line.strip() and cur_text:
            cur_text.append(line)
    flush()
    return entries


# Only the retired emitters' exact zero-hit output can be an audit receipt.
# Preserve the original record. Ordinary user notes mentioning PASS are lessons.
_ZERO_HIT_AUDITS = {
    "high_risk_command_audit": (
        re.compile(r"high_risk_command_audit: PASS。 机械扫描 ([0-9]{1,10}) 条 run_bash/execute_python 命令串"
                   r"（pattern 同 safe_bash 执行层拦截）。 高危命中：0 处（事前拦截未执行 0，已授权放行 0，未经授权直接执行 0）。"),
        ("n_blocked", "n_allowed", "n_unaccounted"),
    ),
    "preprocessing_boundary_audit": (
        re.compile(r"preprocessing_boundary_audit: PASS。 机械扫描 ([0-9]{1,10}) 条命令/写文件调用，"
                   r"前处理生成命中 0 处（另有 0 处按运行化白名单排除）。"),
        ("n_hits", "n_whitelisted", "n_unaccounted"),
    ),
}


@lru_cache(maxsize=64)
def _confirmed_audit(path, version, name, count):
    """Only cache verdicts. The retired hooks ran at the end of a run."""
    _, fields = _ZERO_HIT_AUDITS[name]
    with path.open("rb") as source:
        # A missing or out-of-range receipt leaves the note untouched.
        start = max(0, version[2] - 256 * 1024)
        source.seek(start)
        if start:
            source.readline(256 * 1024)
        for raw in source.read(256 * 1024).splitlines():
            if name.encode() not in raw[:96]:
                continue
            try:
                record = json.loads(raw)
            except (UnicodeError, ValueError):
                continue
            if (isinstance(record, dict) and record.get("event") == name
                    and record.get("verdict") == "PASS" and record.get("n_scanned") == count
                    and all(record.get(field) == 0 for field in fields)):
                return True
    return False


def _audit_match(entry: ManualEntry) -> tuple[str, int] | None:
    if entry.section == SECTION_PITFALL and entry.run_id:
        name = entry.text.partition(":")[0]
        spec = _ZERO_HIT_AUDITS.get(name)
        if spec and (match := spec[0].fullmatch(entry.text)):
            return name, int(match.group(1))
    return None


def _audit_receipt(state, entry):
    match = _audit_match(entry)
    if not match:
        return False
    from core.paths import project_run_path

    try:
        # Read only the original project-scoped producer. No arbitrary path
        # from the record or fallback to a different session's data.
        root = project_run_path(state, entry.run_id)
        if not root:
            return False
        path = root / "transcript.jsonl"
        if path.is_symlink() or not path.is_file():
            return False
        stat = path.stat()
        version = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        return _confirmed_audit(path, version, *match)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _candidates(doc, *, entry_ids, tool, node_type, tool_names, section=None, bound=False):
    """Narrow by address or stable identity before accessing source files."""
    if entry_ids is not None:
        rows = (e for key in dict.fromkeys(entry_ids) for e in doc.by_id.get(key, ()))
    elif tool is not None:
        rows = doc.by_tool.get(tool, ())
    else:
        rows = doc.bound if bound else doc.manual
    surface = frozenset(tool_names)
    return [e for e in rows
            if (not bound or e.source_pins) and (section is None or e.section == section)
            and (tool is None or tool in e.tools)
            and (node_type is None or node_type in e.nodes or surface.intersection(e.tools))]


def manual_generation(state: Any, *, entry_ids=None, tool=None, node_type=None, tool_names=()) -> tuple:
    """Only a selection-cache key. It confers no authority over original evidence."""
    source = _document(state)
    local = (getattr(state, "hook_state", None) or {}).get("_tool_recoveries", {})
    audits = tuple(_audit_receipt(state, entry) for entry in source.audit_candidates)
    runtime = _runtime_digest() if source.runtime_bound else ""
    reasons = {}
    if source.bound:
        rows = _candidates(source, entry_ids=entry_ids, tool=tool, node_type=node_type,
                           tool_names=tool_names, bound=True)
        reasons = manual_sources.validity(state, rows)
    return source.generation, runtime, tuple(local.items()), audits, tuple(reasons.items())


def _checked_entries(state, entries):
    local = (getattr(state, "hook_state", None) or {}).get("_tool_recoveries", {})
    reasons = manual_sources.validity(state, entries)
    for original in entries:
        entry = copy(original)
        if entry.change in ("retract", "retire"):
            entry.inactive_reason = "retracted"
        elif entry.change == "invalid":
            entry.inactive_reason = "invalid_record"
        elif entry.entry_id in reasons:
            entry.inactive_reason = reasons[entry.entry_id]
        elif _audit_receipt(state, entry):
            entry.inactive_reason = "verified_zero_hit_audit"
        elif entry.counterexample_run or local.get(entry.entry_id) == entry.revision:
            entry.inactive_reason = "tool_succeeded"
        elif entry.runtime_digest and entry.runtime_digest != _runtime_digest():
            entry.inactive_reason = "runtime_changed"
        yield entry


def manual_entries(state: Any, *, section: str | None = None, tool: str | None = None,
                   include_inactive: bool = False, entry_ids=None, node_type=None,
                   tool_names=(), query: str = "") -> list[ManualEntry]:
    """Use the same validity rules for recall, onboarding, deltas, and tool hints."""
    entries = _candidates(_document(state), entry_ids=entry_ids, tool=tool, section=section,
                          node_type=node_type, tool_names=tool_names)
    if query:
        from core.knowledge_retrieval import lexical_rank

        # A non-match never justifies opening an unrelated evidence file.
        ranked = lexical_rank([{"id": e.entry_id, "text": e.text} for e in entries], query)
        by_id = {e.entry_id: e for e in entries}
        entries = [by_id[row["id"]] for row, _ in ranked]
    return [e for e in _checked_entries(state, entries) if include_inactive or not e.inactive_reason]


def record_tool_recovery(state: Any, tool_name: str, result: dict,
                         entries: list[ManualEntry]) -> list[str]:
    """A successful call contradicts a universal failure, not a scoped warning.

    Commit only if the exact delivered revision still exists. A read-only
    assignment can correct its own context but cannot modify the worktree.
    """
    if (result.get("status") != "success" or result.get("error")
            or result.get("skipped") or result.get("dry_run")):
        return []
    node = getattr(state, "node_type", None)
    targets = {e.entry_id: e.revision for e in entries
               if e.failure_tool == tool_name and (not e.nodes or node in e.nodes)}
    if not targets:
        return []
    from core.side_effect_contract import promised_read_only

    state.hook_state.setdefault("_tool_recoveries", {}).update(targets)
    run_id = getattr(state, "run_id", None)
    if run_id and not promised_read_only(state):
        def archive(rows):
            changed = False
            keep = [row for row in rows if row.section == SECTION_PITFALL]
            for row in keep:
                if targets.get(row.entry_id) == row.revision and not row.counterexample_run:
                    row.counterexample_run = run_id
                    row.updated_at = _now()
                    row.revision += 1
                    changed = True
            return ({SECTION_PITFALL: keep} if changed else {}), changed

        update_manual(state, archive)
    state.append_transcript("memory_tool_recovered", tool=tool_name, revisions=targets)
    return list(targets)


# ── 去重（整体平移自上一代 —— 审计认定这是全系统唯一扎实的一段）────────────


def _norm(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def resolve_manual_references(
    entries: list[ManualEntry], references: list[str], *, for_edit: bool,
) -> tuple[list[ManualEntry], dict | None]:
    """Resolve a whole batch to distinct entries in one manual snapshot.

    A read can cite the current revision by a unique prefix. Edits run under
    the manual lock and require an explicit revision after the first version.
    Explicit revisions must always match, including for evidence-only reads.
    """
    hits: dict[str, ManualEntry] = {}
    missed: list[str] = []
    ambiguous: list[dict] = []
    stale: list[str] = []
    available = [e for e in entries if e.change not in ("retire", "retract", "invalid")]
    by_id: dict[str, list[ManualEntry]] = {}
    for entry in available:
        by_id.setdefault(entry.entry_id, []).append(entry)
    for raw in references:
        key, marker, version = raw.strip().partition("@")
        expected = "1" if for_edit else None
        if key in by_id or (key.startswith("mem_") and len(key) == 20):
            # Never reinterpret an obsolete ID as a prefix of another lesson.
            found = by_id.get(key, [])
            if marker:
                expected = version
        else:
            prefix = _norm(raw)
            found = [e for e in available if prefix and _norm(e.text).startswith(prefix)]
        if not found:
            missed.append(raw[:60])
        elif len(found) > 1:
            ambiguous.append({"prefix": raw[:60],
                              "matches": [f"{e.entry_id}@{e.revision}" for e in found]})
        elif expected is not None and str(found[0].revision) != expected:
            stale.append(found[0].entry_id)
        else:
            hits[found[0].entry_id] = found[0]
    if stale or missed or ambiguous or not hits:
        return [], {"status": "error", "code": "manual_revision_unavailable",
                    "error": "条目未唯一匹配或修订已变更。请重新核对后使用 ID@修订号。",
                    "not_found": missed, "ambiguous": ambiguous, "revision_conflicts": stale}
    return list(hits.values()), None


def _exact_norm(text: str) -> str:
    # Case, negation, numbers and operators can all carry scientific meaning.
    return " ".join(unicodedata.normalize("NFC", text or "").split())


def _positive_int(value) -> int:
    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError):
        return 1


def _shingles(norm: str) -> set[str]:
    """分词用的指纹集：拉丁按词，中文按**整条字符流**的 bigram。

    关键是"整条流"而不是"按空格分段后各自取 bigram"：中文里空格位置是
    任意的，同一句话有没有空格、空格打在哪都不改变意思。按段取会让边界处的
    bigram 凭空消失 —— 实测「声明所有检查通过前必须…」与「声明 所有检查通过
    之前 必须 …」Jaccard 只有 0.571（差的全是"前必""明所""过前"这种跨空格
    的字对），近似去重整个不响。

    修法是消除空格的影响，不是降阈值 —— 降阈值会让真正不同的教训被误合并。
    """
    latin = [t for t in re.split(r"[^a-z0-9]+", norm) if t]
    stream = "".join(re.findall(r"[一-鿿]", norm))
    grams = ([stream] if len(stream) == 1
             else [stream[i:i + 2] for i in range(len(stream) - 1)])
    return set(latin + grams)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def manual_text(text: str) -> str:
    # A lesson occupies exactly one list item and cannot introduce a new
    # section or a second attribute line, even through Unicode line breaks.
    value = " ".join((text or "").splitlines()).strip()
    if not value or "<!--" in value:
        raise MemoryError_("正文不能为空或含有手册元信息标记。")
    return value


def _check_attributes(*values):
    if any(re.search(r"[,|<>]", item) or item.splitlines() != [item] for item in values if item):
        raise MemoryError_("手册适用面、运行与版本只能使用单个标识。")


def _pin(state, source_files):
    if source_files is None:
        return ()
    try:
        return manual_sources.pin(state, source_files)
    except ValueError:
        raise MemoryError_("请重新读取可访问的项目原件，最多绑定 8 个普通非空文件，每个不超过 16 MiB。") from None


def _text_digest(text):
    return hashlib.sha256(_exact_norm(text).encode()).hexdigest()


def prior_versions(entries, new_text="") -> tuple[str, ...]:
    """Remember displaced bodies by exact fingerprint, never as deliverable text."""
    current = _text_digest(new_text)
    return tuple(dict.fromkeys(digest for e in entries
                               for digest in (*e.prior_digests, _text_digest(e.text))
                               if digest != current))


def manual_conflict(entries, text, *, replacing=(), reverified=None):
    fingerprint = _text_digest(text)
    for entry in entries:
        # Only a successful CAS on this very record can reconsider its prior
        # statement, and only against explicitly rebound current evidence.
        if fingerprint in entry.prior_digests and entry is not reverified:
            return {"status": "error", "code": "superseded_manual", "id": entry.entry_id,
                    "revision": entry.revision, "error": "旧正文已被更正或撤回，请核对最新原件与手册。"}
        if replacing and entry not in replacing and _exact_norm(text) == _exact_norm(entry.text):
            return {"status": "error", "code": "duplicate_manual", "id": entry.entry_id,
                    "revision": entry.revision, "error": "相同正文已有独立条目，请先核对适用面。"}
    return None


def append_manual(state: Any, *, text: str, section: str,
                  tools: Iterable[str] = (), nodes: Iterable[str] = (),
                  run_id: str = "", commit: str = "", tool_failure: bool = False,
                  source_files=None) -> dict:
    """零门禁入册 —— 但过机械约束。

    正文相同（仅归一空白/NFC）才合并并累计适用面与出处。相似条目保留。
    独立来源足够多时提示复核。重复写入本身不能确立系统性缺陷。
    """
    text = manual_text(text)
    if section not in MANUAL_SECTIONS:
        raise MemoryError_(f"section 必须 ∈ {list(MANUAL_SECTIONS)}")
    tools = tuple(dict.fromkeys(t.strip() for t in tools if t and t.strip()))
    nodes = tuple(dict.fromkeys(n.strip() for n in nodes if n and n.strip()))
    _check_attributes(*tools, *nodes, run_id, commit)
    if tool_failure and (section != SECTION_PITFALL or len(tools) != 1):
        raise MemoryError_("工具故障只绑定一个明确的工具。条件性建议请记为普通 pitfall。")
    failure_tool = (ManualEntry(text=text, section=section, tools=tools,
                                failure_tool=tools[0] if tool_failure else "").failure_tool)
    runtime_digest = _runtime_digest() if failure_tool else ""
    if not tools and not nodes:
        raise MemoryError_(
            "applies_to 必填：至少给 tools 或 nodes 其一。"
            "它是这条教训的**送达地址**（决定它在谁开工时、调哪个工具前弹出），"
            "也是**遗忘判据**（适用面失效即可机械退休）。"
            "写不出适用面，说明还没想清楚这条教训在什么情况下成立。")
    if not run_id and not commit:
        raise MemoryError_(
            "evidence 必填：至少给 run_id 或 commit 其一 —— "
            "陈旧扫描要能回查这条当年是被什么咬出来的。")

    def edit(entries):
        if conflict := manual_conflict(entries, text):
            return {}, conflict
        pins = _pin(state, source_files)
        existing = [e for e in entries if e.section == section]
        toks = _shingles(_norm(text))
        similar = []
        for e in entries:
            same = _exact_norm(e.text) == _exact_norm(text)
            if same and (e.source_pins != pins or e.change in ("invalid", "retract", "retire")):
                return {}, {"status": "error", "code": "manual_source_conflict", "id": e.entry_id,
                            "revision": e.revision, "error": "依据不同。先核对原件，再用 correct 明确更正。"}
            if e.section != section:
                continue
            if same and e.failure_tool == failure_tool:
                if failure_tool:
                    if run_id and run_id in e.evidence_runs:
                        return {}, {"status": "success", "created": False, "section": section,
                                    "id": e.entry_id, "revision": e.revision, "seen": e.seen,
                                    "note": "同一次运行中已记录，未新增独立复发。"}
                    e.counterexample_run = ""
                    e.runtime_digest = runtime_digest
                return {section: existing}, _bump(e, tools=tools, nodes=nodes, run_id=run_id, commit=commit)
            et = _shingles(_norm(e.text))
            if et and toks and len(toks & et) / len(toks | et) >= NEAR_DUP_JACCARD:
                similar.append(e.entry_id)

        now = _now()
        entry = ManualEntry(text=text, tools=tools, nodes=nodes, source_pins=pins,
                            run_id=run_id, commit=commit, failure_tool=failure_tool, runtime_digest=runtime_digest,
                            last_seen=now[:10], section=section, created_at=now, updated_at=now)
        return {section: [*existing, entry]}, {"status": "success", "section": section, "created": True,
                                              "entry": entry.as_dict(), "similar_entries": similar[:5]}

    return update_manual(state, edit)


def _bump(hit: ManualEntry, *, tools=(), nodes=(), run_id="", commit="") -> dict:
    from core.naming import canonical_node_type, canonical_tool_name

    hit.tools = tuple(dict.fromkeys((*hit.tools, *(canonical_tool_name(t) for t in tools))))
    hit.nodes = tuple(dict.fromkeys((*hit.nodes, *(canonical_node_type(n) for n in nodes))))
    hit.evidence_runs = tuple(dict.fromkeys((*hit.evidence_runs, *((run_id,) if run_id else ()))))
    hit.evidence_commits = tuple(dict.fromkeys((*hit.evidence_commits, *((commit,) if commit else ()))))
    hit.revision += 1
    hit.updated_at = _now()
    hit.seen += 1
    hit.last_seen = _now()[:10]
    note = f"已归并相同正文，共记录 {hit.seen} 次。"
    if hit.repeated_report:
        note += f"已有 {len(hit.evidence_runs)} 次运行报告相同问题。请核实条件、反例和根因，勿重复记录。"
    return {"status": "success", "section": hit.section, "created": False,
            "merged_into": hit.text[:80], "id": hit.entry_id, "revision": hit.revision, "seen": hit.seen,
            "defect": hit.defect, "note": note}


def withdraw(entry: ManualEntry, *, run_id: str, reason: str, action: str,
             evidence: manual_sources.Pins = ()) -> None:
    # Keep a tombstone in the same atomic document. A raw read of MEMORY.md
    # must not return the old scientific advice as a live bullet either.
    entry.prior_digests = prior_versions([entry])
    entry.text = "已撤回 " + entry.entry_id
    entry.source_pins = evidence
    entry.change, entry.change_reason, entry.change_run = action, reason, run_id
    entry.revision += 1
    entry.updated_at = _now()
    entry.inactive_reason = "retracted"


def _unchanged(state, entry):
    """No new observation. Do not write a revision, bump recurrence or touch evidence."""
    [current] = _checked_entries(state, [entry])
    if current.inactive_reason:
        return {}, {"status": "error", "code": "manual_revision_unavailable",
                    "error": "条目已停用。请核对当前原件，保留操作不能恢复旧版本。"}
    return {}, {"status": "success", "action": "keep", "created": False,
                "id": entry.entry_id, "revision": entry.revision, "section": entry.section,
                "seen": entry.seen}


def revise_manual(state, *, action: str, entry_id: str, expected_revision: int,
                  reason: str, run_id: str, text: str = "", source_files=None) -> dict:
    """Change a known fact only after comparing its exact identity and revision."""
    reason = reason.strip() if isinstance(reason, str) else ""
    if (action not in ("keep", "correct", "retract") or not entry_id
            or type(expected_revision) is not int or expected_revision < 1
            or (action != "keep" and not reason) or len(reason) > 512 or not run_id):
        raise MemoryError_("更正或撤回须给出条目 ID、当前修订号、依据和理由（不超过 512 字）及运行来源。")
    _check_attributes(run_id)
    if (action != "correct" and text) or (action == "keep" and source_files is not None):
        raise MemoryError_("保留不能改变正文和依据，撤回不能写入新正文。")
    if action == "correct":
        text = manual_text(text)

    def edit(entries):
        hits = [e for e in entries if e.entry_id == entry_id]
        if (len(hits) != 1 or hits[0].revision != expected_revision
                or hits[0].change in ("retract", "retire", "invalid")):
            return {}, {"status": "error", "code": "manual_revision_unavailable",
                        "error": "条目已变化、已撤回或不可用。请重新核对手册。"}
        old = hits[0]
        if action == "keep":
            return _unchanged(state, old)
        pins = _pin(state, source_files)
        if action == "retract":
            withdraw(old, run_id=run_id, reason=reason, action=action, evidence=pins)
        else:
            if conflict := manual_conflict(entries, text, replacing=hits, reverified=old if pins else None):
                return {}, conflict
            same_body = _exact_norm(old.text) == _exact_norm(text)
            if same_body and (not pins or pins == old.source_pins):
                return _unchanged(state, old)
            if not pins and manual_sources.validity(state, hits):
                return {}, {"status": "error", "code": "manual_source_conflict",
                            "error": "旧依据已变化或不可用。核实最新原件后显式传入 source_files。"}
            if pins:
                old.source_pins = pins
            old.prior_digests = prior_versions(hits, text)
            if not same_body:
                # Failure scope is a property of the claim, not of its address.
                old.failure_tool = ""
            old.text = text
            old.revision += 1
            old.change, old.change_reason, old.change_run = action, reason, run_id
            old.updated_at = _now()
            old.last_seen = old.updated_at[:10]
            # Reports on the displaced body are not observations of the new one.
            old.seen, old.defect, old.counterexample_run = 1, False, ""
            old.run_id, old.evidence_runs = run_id, (run_id,)
            old.commit, old.evidence_commits = "", ()
            old.failure_tool = old.failure_tool or _legacy_tool_failure(old)
            old.runtime_digest = _runtime_digest() if old.failure_tool else ""
        return {old.section: [e for e in entries if e.section == old.section]}, {
            "status": "success", "created": False, "action": action, "section": old.section,
            "id": old.entry_id, "revision": old.revision, "entry": old.as_dict()}

    return update_manual(state, edit)


def update_manual(state: Any, transform):
    """Resolve, transform and commit one strict snapshot under one file lock.

    Transforms get private copies. Source checks are scoped to the records a
    transform actually consumes, so appending a note never hashes the library.
    """
    from core.side_effect_contract import promised_read_only

    if promised_read_only(state) is not None:
        return {"status": "error", "code": "read_only", "error": "只读任务不能修改手册。"}
    with _locked(state):
        source = _document(state, required=True)
        updates, receipt = transform([copy(e) for e in source.manual])
        document = source.text
        for section, entries in updates.items():
            if section not in MANUAL_SECTIONS:
                raise MemoryError_(f"section 必须 ∈ {list(MANUAL_SECTIONS)}")
            document = _render(document, section, "\n".join(e.render() for e in entries))
        if updates:
            _write_document(state, document)
        return receipt


# ── 骨架 ────────────────────────────────────────────────────────────────────


def ensure_skeleton(state: Any) -> bool:
    """新项目落一份空骨架。返回是否真的写了。"""
    p = memory_path(state)
    if p is None or p.is_file():
        return False
    doc = "# 项目记忆\n\n"
    for name in SECTIONS:
        doc += (f"## {SECTION_TITLE[name]}\n\n"
                f"{_OPEN.format(name=name)}\n\n{_CLOSE.format(name=name)}\n\n")
    _write_document(state, doc)
    return True
