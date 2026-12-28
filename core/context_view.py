"""Per-run tool receipts and their rendered working set.

The append-only log holds the complete producer output. A current response can
show an exact copy, a budgeted page, or a reference to that receipt. A result
leaving the model window changes its presentation, not its identity or the
evidence the model has already received.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from .conversation_store import conversation_path, conversation_workspace
from .tool_call_recovery import parse_tool_arguments

#: 墓碑前缀 —— 机械可辨，别用来做语义判断以外的事。
TOMBSTONE_PREFIX = "[工具结果已从上下文移出]"
RESULT_SLOT = "tool-result:"
_MAX_RECORD_BYTES = 64 * 1024 * 1024


def canonical_key(tool_name: str, args: dict | None) -> str:
    """与 tool_call_cache.cache_key 同一形状：(工具, 规范化参数)。"""
    try:
        blob = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        blob = repr(args)
    return f"{tool_name}|{blob}"


def _compactor_for(key: str):
    """工具自己声明的结果摘要函数（`ToolDefinition.result_compactor`）。

    有它就用它 —— 作者比框架更知道这份结果里什么可以丢。这是本模块允许的
    **唯一**一种有损转述：它是工具契约的一部分，不是框架自作主张。
    """
    tool, _, _ = key.partition("|")
    if not tool:
        return None
    try:
        from core.tool_registry import get_tool
        td = get_tool(tool)
        return getattr(td, "result_compactor", None) if td else None
    except Exception:
        return None


def _render_tombstone(key: str, size: int, turn: int, *, replayable: bool,
                      ok: bool = True, logged: bool = False, result_ref: str | None = None) -> str:
    """墓碑正文。**按能不能安全重调分岔** —— 这是正确性，不是文案偏好。

    "用同样参数再调一次就能取回"对纯读工具是真话；对 `run_bash` / `save_artifact`
    这类有副作用的工具是**危险的错误建议** —— 照做会真的再执行一次。判据取工具
    自己的 `ToolDefinition.replayable_read` 声明（与 summarizer / tool_call_cache
    同一个真相源，不另写名单）。

    `logged` = 原文在本 run 的 tool_results.jsonl 里 —— 墓碑必须如实说"存在哪、
    怎么拿"，别在原文真的还在时说得像丢了（也别反过来）。
    """
    tool, _, raw = key.partition("|")
    kept = ("原文**完整保存在本 run 的 tool_results.jsonl 里没有丢**"
            if logged else "本 run 未找到这条结果的原文备份")
    head = (f"{TOMBSTONE_PREFIX}\n"
            f"这一条是 {tool}({raw[:200]}) 在 turn {turn} 的结果，原文 {size:,} 字符，"
            f"已从上下文移出以腾出空间。{kept}。\n")
    if result_ref:
        head += _recovery_pointer(result_ref)
    if not ok:
        # 失败结果的墓碑**不能**说"重新取回不算重复"：那句话对成功副本是真的
        # （恢复路径 lookup 会放行且不计数），对失败是假的 —— 失败没有可复用的
        # 副本，重调必然重新执行、必然重新计数，多来几次就熔断。
        # 骗它去撞墙，比不说话糟得多。
        return head + ("⚠️ 这是一条**失败**的结果。重新调用会重新执行，"
                       "大概率再次失败，**而且会被计入重复**（够多次就停机）。"
                       "先换地址、换做法，或者说清楚你要的东西不存在。")
    if result_ref:
        suffix = "" if replayable else "这个工具可能有副作用，不要为了看结果而重跑。"
        return head + "需要更多细节时按字段和位置续读该回执。" + suffix
    if replayable:
        return head + "需要新的观察时可以重新执行读取，并指定所需范围。"
    return head + ("⚠️ 这个工具**有副作用，不要为了看结果而重跑它**。"
                   "后续判断依赖它时先读取原始回执，不要把记忆当作证据。")


def _retained_read(key: str) -> bool:
    tool, _, raw = key.partition("|")
    if tool == "read_tool_result":
        try:
            return json.loads(raw).get("retain") is True
        except (ValueError, AttributeError):
            pass
    return False


def _recovery_pointer(result_ref: str) -> str:
    return (f'历史回执只读取回：read_tool_result(result_ref="{result_ref}")。'
            '这不会重跑原工具；历史状态不代表作业当前状态。\n')


def _record_identity(key: str, tool_call_id: str, content: str) -> tuple[str, str, str]:
    return key, tool_call_id, hashlib.sha256(content.encode("utf-8")).hexdigest()


class ContextView:
    """一个 run 的工作集。挂在 state.hook_state 上，随 run 存活。

    只管工具结果。章程（system prompt）、台账（白板 / 义务）、近期窗由既有的
    hook 每轮注入 —— 那两段本来就是渲染语义，不需要在这里重做一遍。
    """

    def __init__(self, state: Any) -> None:
        self.state = state
        self._workspace = conversation_workspace(state)
        #: key -> tool_call_id，当前持有完整副本的那一条
        self.live: dict[str, str] = {}
        #: tool_call_id -> {key, size, turn, evicted}
        self.entries: dict[str, dict] = {}
        self._log_path: Path | None = None
        #: Exact record identities, lazily rebuilt from the existing append-only log.
        self._logged_reference_cache: dict[tuple[str, str, str], str] | None = None
        self._history_index_cache: tuple | None = None
        self._history_receipt_cache: tuple[str, str] | None = None

    def fork(self) -> ContextView:
        """Prepare eviction on an isolated index; rendering commits the real index."""
        planned = ContextView(self.state)
        planned.live = dict(self.live)
        planned.entries = deepcopy(self.entries)
        planned._log_path = self._log_path
        planned._logged_reference_cache = (
            dict(self._logged_reference_cache) if self._logged_reference_cache is not None else None
        )
        return planned

    # ── 磁盘：全保真 run log ────────────────────────────────────────────

    def _log(self) -> Path | None:
        if self._workspace != conversation_workspace(self.state):
            raise ValueError("Tool result view belongs to a different study")
        if self._log_path is not None and not self._workspace:
            return self._log_path
        # ⚠️ 用 State 真有的属性。第一版写的是 `run_dir` / `base_dir` —— 两个
        # 都不存在于 State 上，于是 run log **一次都没落过盘**，而单元测试全绿：
        # 测试里的替身恰好有这两个属性，把被测实现整个遮住了。
        base = getattr(self.state, "root", None)
        if base is None:
            tp = getattr(self.state, "transcript_path", None)
            base = Path(tp).parent if tp else None
        if base is None:
            return None
        try:
            if self._workspace:
                # An older session-wide log can mix several studies. Keep it
                # intact for audit, never use it as a fallback for this view.
                base = conversation_path(self.state).parent
            p = Path(base) / "tool_results.jsonl"
            if self._workspace and (p.is_symlink() or (p.exists() and p.stat().st_nlink != 1)):
                raise ValueError("Research receipt log was redirected")
            p.parent.mkdir(parents=True, exist_ok=True)
            self._log_path = p
            return p
        except OSError:
            return None

    def _scope(self, version: str) -> str:
        if version == "v1":
            identity = str(self._log().resolve())
        elif version == "v2" and getattr(self.state, "run_id", None):
            keys = {key: str(getattr(self.state, key, None) or "")
                    for key in ("tenant_id", "project_id", "session_id", "run_id")}
            if self._workspace:
                keys["workspace_id"] = self._workspace
            identity = json.dumps(keys, sort_keys=True)
        else:
            raise ValueError("Unsupported tool result reference scope")
        return hashlib.sha256(identity.encode()).hexdigest()[:24]

    def _reference_version(self) -> str:
        # Reader-first rollout: existing releases understand v1 only. Keep
        # writes rollback-safe until the minimum supported reader accepts v2.
        return "v1"

    def _reference(self, offset: int, raw: bytes) -> str:
        version = self._reference_version()
        return f"{version}:{self._scope(version)}:{offset}:{len(raw)}:{hashlib.sha256(raw).hexdigest()}"

    def history_index_ref(self) -> str | None:
        """An immutable ordinary receipt, readable by pre-upgrade releases too."""
        try:
            content = self._history_index()
        except OSError:
            # The direct history receipt is already durable; a derived
            # catalogue must not invalidate that successful archive.
            return None
        if self._history_receipt_cache and self._history_receipt_cache[0] == content:
            return self._history_receipt_cache[1]
        reference = self._append_log(key="context_history_index|{}",
                                     tool_call_id="history-index", turn=0,
                                     content=content, durable=True)
        if reference:
            self._history_receipt_cache = (content, reference)
        return reference

    def _history_index(self) -> str:
        records = []
        retained = {}
        catalogue = None
        path = self._log()
        if path is not None and path.exists():
            signature = self._log_signature()
            if self._history_index_cache and self._history_index_cache[0] == signature:
                return self._history_index_cache[1]
            with path.open("rb") as stream:
                offset = 0
                for raw in stream:
                    try:
                        if not raw.endswith(b"\n") or len(raw) > _MAX_RECORD_BYTES:
                            continue
                        record = json.loads(raw)
                        if (record.get("key") == "context_history|{}"
                                and isinstance(record.get("content"), str)):
                            records.append({"turn": record.get("turn"),
                                            "result_ref": self._reference(offset, raw),
                                            "total_chars": len(record["content"])})
                        elif _retained_read(record.get("key", "")):
                            page = json.loads(record["content"])
                            if page.get("historical") and page.get("content") and page.get("result_ref"):
                                locator = (page["result_ref"], page.get("field"), page.get("offset", 0))
                                retained[locator] = dict(
                                    kind="retained", turn=record.get("turn"), tool_name=page.get("tool_name"),
                                    result_ref=locator[0], field=locator[1], offset=locator[2],
                                    limit=len(page["content"]),
                                )
                        elif (record.get("key") == "context_history_index|{}"
                              and isinstance(record.get("content"), str)):
                            catalogue = (record["content"], self._reference(offset, raw))
                    except (ValueError, AttributeError, KeyError, TypeError):
                        pass  # An interrupted append is never a historical receipt.
                    finally:
                        offset += len(raw)
            # Store only original locators. Never promote quoted tool data to instructions.
            content = json.dumps([*reversed(retained.values()), *records], ensure_ascii=False)
            if catalogue and catalogue[0] == content:
                self._history_receipt_cache = catalogue
            self._history_index_cache = (signature, content)
            return content
        return "[]"

    def _log_signature(self) -> tuple:
        stat = self._log().stat()
        return (stat.st_dev, stat.st_ino, stat.st_size,
                stat.st_mtime_ns, stat.st_ctime_ns)

    def _append_log(self, *, key: str, tool_call_id: str, turn: int, content: str,
                    durable: bool = False) -> str | None:
        """原文落盘。**永不编辑**，只 append —— 它是取回的唯一权威。

        返回当前 run 内绑定字节位置及摘要的引用；写失败返回 None（见
        `enforce_budget`）—— 落了盘的驱逐是无损的，没落盘的才谈得上"真丢"。
        """
        p = self._log()
        if p is None:
            return None
        try:
            raw = (json.dumps(
                    {"key": key, "tool_call_id": tool_call_id,
                     "turn": turn, "content": content},
                    ensure_ascii=False) + "\n").encode("utf-8")
            if len(raw) > _MAX_RECORD_BYTES:
                return None
            with p.open("a+b") as fh:
                fh.seek(0, 2)
                offset = fh.tell()
                if offset:
                    fh.seek(offset - 1)
                    if fh.read(1) != b"\n":
                        # An interrupted previous append is not a record. End
                        # that fragment before writing a new independently
                        # addressable record; never edit the earlier bytes.
                        fh.write(b"\n")
                    offset = fh.tell()
                fh.write(raw)
                if durable:
                    import os
                    fh.flush()
                    os.fsync(fh.fileno())
            return self._reference(offset, raw)
        except OSError:
            return None

    def archive_history(self, messages: list, *, turn: int) -> str | None:
        """Commit exact history before removing any exchange from the model view.

        Use the existing scoped, hash-checked historical receipt reader. A failed
        durable write leaves the working set untouched; recovery never invokes
        the original effectful tools.
        """
        from .conversation_store import msg_to_jsonable

        content = json.dumps([msg_to_jsonable(m) for m in messages], ensure_ascii=False)
        # read_result rejects records larger than this bound; do not create an
        # archive that the advertised recovery interface cannot read.
        if len(content.encode('utf-8')) > 60 * 1024 * 1024:
            return None
        return self._append_log(key='context_history|{}', tool_call_id=f'history-{turn}',
                                turn=turn, content=content, durable=True)

    def _logged_references(self) -> dict[tuple[str, str, str], str]:
        """原文身份 → 字节引用（惰性建一次，之后由 note_result 增量维护）。

        为的是 `adopt`：续跑/respawn 恢复的历史消息不是本进程写的，但同一个
        run 目录的 log 里往往**躺着它们的原文**（session 级 run 目录活过 worker
        重启）。不查一下就当"没备份"，等于把可无损驱逐的东西错判成不可驱逐 ——
        issue #710 的豁免扩大化正是这么来的。
        """
        if self._logged_reference_cache is not None:
            return self._logged_reference_cache
        refs: dict[tuple[str, str, str], str] = {}
        p = self._log()
        if p is not None and p.exists():
            try:
                with p.open("rb") as fh:
                    offset = 0
                    for line in fh:
                        try:
                            if not line.endswith(b"\n") or len(line) > _MAX_RECORD_BYTES:
                                offset += len(line)
                                continue
                            rec = json.loads(line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            offset += len(line)
                            continue
                        if isinstance(rec, dict) and isinstance(rec.get("content"), str):
                            identity = _record_identity(rec.get("key"), rec.get("tool_call_id"), rec["content"])
                            refs[identity] = self._reference(offset, line)
                        offset += len(line)
            except OSError:
                pass
        self._logged_reference_cache = refs
        return refs

    def read_receipt(self, result_ref: str) -> dict:
        """Load a verified record from this run's immutable result log."""
        p = self._log()
        if p is None:
            raise ValueError("No tool result log in this run")
        try:
            version, scope, start, length, digest = result_ref.split(":")
            start, length = int(start), int(length)
            expected_scope = self._scope(version)
            if (scope != expected_scope or start < 0 or length <= 0
                    or length > _MAX_RECORD_BYTES or len(digest) != 64):
                raise ValueError("Invalid tool result reference")
            signature = self._log_signature()
            # A same-size rewrite can retain all observed stat fields. Read
            # and hash the durable record on every page; metadata alone cannot
            # prove that the original receipt is still recoverable.
            with p.open("rb") as fh:
                if start + length > signature[2]:
                    raise ValueError("Tool result reference is outside the log")
                if start:
                    fh.seek(start - 1)
                    if fh.read(1) != b"\n":
                        raise ValueError("Tool result reference is not a record boundary")
                fh.seek(start)
                raw = fh.read(length)
            if not raw.endswith(b"\n") or hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Tool result record integrity mismatch")
            record = json.loads(raw)
            if not isinstance(record["content"], str):
                raise ValueError("Tool result content is not text")
            return record
        except (OSError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise ValueError("Cannot read the referenced tool result") from exc

    def read_result(self, result_ref: str, *, offset: int = 0, limit: int = 16000,
                    field: str | None = None, find: str | None = None) -> dict:
        """Page the original result or one selected field without repeating the tool."""
        if offset < 0 or not 1 <= limit <= 16000:
            raise ValueError("Invalid tool result page")
        if result_ref.startswith("history:"):
            _, version, scope = result_ref.split(":")
            if field is not None or scope != self._scope(version):
                raise ValueError("Invalid history catalogue scope or field")
            record = {"key": "context_history_index", "content": self._history_index()}
        else:
            record = self.read_receipt(result_ref)
        content = record["content"]
        continuation = {}
        if field is not None:
            from .structured_results import field_value
            original = json.loads(content)
            value = field_value(original, field)
            tool = record["key"].partition("|")[0]
            if (tool in {"read_file", "read_writing_source"} and field == "content"
                    and isinstance(original, dict) and type(original.get("next_offset")) is int):
                continuation["source_next_offset"] = original["next_offset"]
            content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if find is not None:
            if not find or len(find) > min(160, limit):
                raise ValueError("Use a nonempty search string that fits the page")
            match = content.find(find, offset)
            if match < 0:
                raise ValueError("Text not found in this receipt field at or after offset")
            offset = max(offset, match - min(120, (limit - len(find)) // 2))
        end = min(offset + limit, len(content))
        return dict(status="success", historical=True, result_ref=result_ref,
                    tool_name=record["key"].partition("|")[0],
                    tool_call_id=record.get("tool_call_id"), turn=record.get("turn"),
                    content=content[offset:end], offset=offset, total_chars=len(content),
                    truncated=end < len(content), next_offset=end if end < len(content) else None,
                    **({"field": field} if field is not None else {}),
                    **(continuation if end == len(content) else {}))

    def recover(self, tool_name: str, args: dict | None) -> str | None:
        """从 run log 取回某个 key 的最新原文。取不到返回 None。"""
        p = self._log()
        if p is None or not p.exists():
            return None
        key = canonical_key(tool_name, args)
        found = None
        try:
            with p.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("key") == key:
                        found = rec.get("content")
        except OSError:
            return None
        return found

    def archive_tool_message(self, message) -> str | None:
        """Return the receipt for these exact producer bytes, including older checkpoints."""
        entry = self.entries.get(message.tool_call_id)
        if entry is None or not isinstance(message.content, str):
            return None
        if entry.get("content_sha256") != hashlib.sha256(message.content.encode()).hexdigest():
            return None
        reference = entry.get("result_ref")
        if not reference:
            reference = self._append_log(
                key=entry["key"], tool_call_id=message.tool_call_id,
                turn=entry["turn"], content=message.content,
            )
            if reference:
                entry.update(result_ref=reference, logged=True)
                if self._logged_reference_cache is not None:
                    identity = _record_identity(entry["key"], message.tool_call_id, message.content)
                    self._logged_reference_cache[identity] = reference
        return reference

    def page_receipt(self, message, key: str) -> tuple[str, dict] | None:
        """Adopt a rendered page by verifying its original result and call key."""
        slot = message.context_slot or ""
        if not slot.startswith(RESULT_SLOT):
            return None
        reference = slot.removeprefix(RESULT_SLOT)
        try:
            receipt = self.read_receipt(reference)
        except ValueError:
            return None
        if receipt.get("key") == key:
            return reference, receipt
        return None

    # ── 不变量：至多一份活副本 ──────────────────────────────────────────

    def is_live(self, tool_name: str, args: dict | None) -> bool:
        """这个 key 的**完整**结果是不是正摆在 context 里。

        这是新的循环判据：答案就在眼前还在问 = 真卡住。被驱逐之后再问不算。
        """
        return canonical_key(tool_name, args) in self.live

    def live_read_content(self, tool_name, args, messages, new_call_id):
        """Exact producer bytes for a cached read that can move to the latest exchange."""
        from .llm import is_primary_input

        key = canonical_key(tool_name, args)
        call_id = self.live.get(key)
        entry = self.entries.get(call_id, {})
        if not call_id or new_call_id in self.entries or not entry.get("ok") or not entry.get("replayable"):
            return None
        for message in reversed(messages):
            if message.role == "tool" and message.tool_call_id == call_id:
                if message.name == tool_name and not is_primary_input(message):
                    content = message.content or ""
                    if hashlib.sha256(content.encode()).hexdigest() == entry.get("content_sha256"):
                        return content
                break
        return None

    def move_live_read(self, tool_name, args, new_call_id):
        """Move the already verified copy. Its receipt and observation age stay with its producer."""
        key = canonical_key(tool_name, args)
        previous_id = self.live[key]
        entry = dict(self.entries[previous_id])
        self._evict(previous_id)
        self.entries[new_call_id] = entry
        self.live[key] = new_call_id

    def note_result(self, *, tool_name: str, args: dict | None, tool_call_id: str,
                    content: str, turn: int, replayable: bool, ok: bool = True) -> None:
        """登记一份新的完整副本：落盘 + 让同 key 的旧副本立刻变墓碑。

        「立刻」很重要：不是等预算不够才收，而是新副本一进来旧的就走。
        这样"读一百次"和"读一次"占用的 context 一样多 —— 控体积不再需要
        任何"惩罚重复"的机制。
        """
        key = canonical_key(tool_name, args)
        result_ref = self._append_log(key=key, tool_call_id=tool_call_id,
                                  turn=turn, content=content)
        if result_ref and self._logged_reference_cache is not None:
            self._logged_reference_cache[_record_identity(key, tool_call_id, content)] = result_ref
        prior = self.live.get(key)
        if prior is not None and prior != tool_call_id:
            self._evict(prior)
        self.live[key] = tool_call_id
        self.entries[tool_call_id] = {
            "key": key, "size": len(content), "turn": turn, "evicted": False,
            "replayable": bool(replayable), "ok": bool(ok), "logged": bool(result_ref),
            "result_ref": result_ref,
            "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            # 只在工具声明了 compactor 时才留原文在内存里 —— 否则墓碑够用，
            # 没必要把已经落盘的东西再拷一份。
            "original": content if _compactor_for(key) is not None else None,
        }

    def _evict(self, tool_call_id: str) -> None:
        e = self.entries.get(tool_call_id)
        if not e or e.get("evicted"):
            return
        e["evicted"] = True
        if self.live.get(e["key"]) == tool_call_id:
            self.live.pop(e["key"], None)

    # ── 渲染：把驱逐过的那些换成墓碑 ────────────────────────────────────

    def apply(self, messages: list) -> list:
        """**渲染**：返回一个新 list，已驱逐的条目换成墓碑。**不改原对象。**

        原地改 `m.content` 看着省事，但它把"渲染视图"退化成"编辑历史"，
        代价有两处，都不报错：

          - 轮事务回滚靠把 messages 截回本轮开始的长度，被原地改过的内容截不
            回去 —— 回滚后拿到的不是"相同的一次尝试"。
          - 调用方拿到的 `out is messages`，任何"改了哪些"的比较恒为空。
            实测把一整片 clear 层的测试骗绿过。

        只动 content，不动条数、不动 tool_call_id —— assistant.tool_calls 与
        tool 消息的配对是 API 硬约束，渲染不许碰它。（这也是为什么驱逐用墓碑
        而不是删消息：删一条就得改上一条 assistant，那才是真的在编辑历史。）
        """
        from core.llm import LLMMessage, is_primary_input

        out: list = []
        for m in messages:
            if getattr(m, "role", None) != "tool" or is_primary_input(m):
                out.append(m); continue
            tcid = getattr(m, "tool_call_id", None)
            e = self.entries.get(tcid or "")
            if not e or not e.get("evicted"):
                out.append(m); continue
            if (m.content or "").startswith(TOMBSTONE_PREFIX):
                out.append(m); continue
            if e.get("content_sha256") != hashlib.sha256((m.content or "").encode("utf-8")).hexdigest():
                # A resumed provider may reuse a call ID. Never attach the
                # newest call's receipt or lifecycle facts to an older body.
                out.append(m); continue
            # 工具自己声明了 `result_compactor` 就用它：**作者比框架更知道
            # 这份结果里什么可以丢**。这是唯一被授权的有损转述形式，且它是
            # 工具契约的一部分，不是框架自作主张。
            rendered = None
            compactor = _compactor_for(e["key"])
            if compactor is not None and e.get("original") is not None:
                try:
                    rendered = compactor(e["original"])
                except Exception:
                    rendered = None
            if rendered and e.get("result_ref"):
                # A compactor can retain a nested decision larger than its original
                # page. Keep a small, valid handoff with a durable recovery route.
                from .structured_results import encode, handoff_view, policy_for
                from .tool_registry import HandoffView
                from .tool_result_view import MIN_PAGE_BYTES

                policy = policy_for(m.name)
                if isinstance(policy, HandoffView):
                    try:
                        payload = json.loads(e["original"])
                    except ValueError:
                        payload = None
                    if isinstance(payload, dict):
                        compact = handoff_view(payload, policy, e["result_ref"], MIN_PAGE_BYTES)
                        out.append(LLMMessage(role="tool", tool_call_id=m.tool_call_id,
                                              name=m.name, content=encode(compact)))
                        continue
            out.append(LLMMessage(
                role="tool", tool_call_id=m.tool_call_id, name=m.name,
                content=(rendered + ("\n" + _recovery_pointer(e["result_ref"])
                                    if e.get("result_ref") else "")) if rendered else _render_tombstone(
                    e["key"], e["size"], e["turn"],
                    replayable=e.get("replayable", False), ok=e.get("ok", True),
                    logged=e.get("logged", False), result_ref=e.get("result_ref")),
            ))
        return out

    def adopt(self, messages: list, *, replayable_of=None) -> int:
        """认领 messages 里在场、但账上没有的 tool 消息。返回认领条数。

        ## 为什么必须有这一步

        工作集只登记**本 run 经 agent_loop 产生**的结果。而 messages 里还可能有
        别的来源：会话续跑恢复的历史、pause/resume 重建的序列、上层直接构造的
        起始消息。它们同样占着 context，同样该受预算约束 —— 不认领的后果是
        续跑一条历史很长的会话时，压缩层**完全失去清除能力**（账上没有条目，
        `enforce_budget` 一条也驱逐不了），而没有任何东西会报错。

        `(tool, args)` 从上一条 assistant 的 `tool_calls` 里配对取得；配不上的
        （历史残缺）用 tool_call_id 兜底成一个自有 key，仍可驱逐。

        认领的条目**先查 run log 再定资格**：session 级 run 目录活过 worker
        重启，恢复的历史消息的原文常常就躺在同一份 log 里 —— 查到了就是可
        无损驱逐的（issue #710）。查不到的按无备份处理，墓碑文案本来就按
        `replayable_read` 分岔：可重调的说"重调取回"，不可重调的说"别重放"。
        """
        pending: dict[str, tuple[str, Any]] = {}
        for m in messages:
            for tc in (getattr(m, "tool_calls", None) or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                tcid = tc.get("id")
                if tcid:
                    pending[tcid] = (fn.get("name") or "", fn.get("arguments"))
        n = 0
        seen = set()
        for m in reversed(messages):
            if getattr(m, "role", None) != "tool":
                continue
            tcid = getattr(m, "tool_call_id", None)
            if not tcid or tcid in seen:
                continue
            seen.add(tcid)
            content = getattr(m, "content", "") or ""
            if content.startswith(TOMBSTONE_PREFIX):
                continue
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            previous = self.entries.get(tcid)
            if previous and (previous["content_sha256"] == content_hash or tcid not in pending):
                continue
            name, raw_args = pending.get(tcid, (getattr(m, "name", "") or "", ""))
            head = content[:200]
            ok = not ('"status": "error"' in head or "'status': 'error'" in head)
            try:
                args = parse_tool_arguments(raw_args)
            except ValueError:
                # A rejected call cannot be the cached result of a no-argument read.
                name, args = "", {}
            key = canonical_key(name, args) if name else f"?|{tcid}"
            if previous and previous["key"] != key:
                continue
            replayable = bool(replayable_of(name)) if (replayable_of and name) else False
            page_receipt = self.page_receipt(m, key)
            if page_receipt is None:
                result_ref = self._logged_references().get(_record_identity(key, tcid, content))
                if previous and result_ref:
                    # An archived body may predate the current use of this ID.
                    continue
                original = content
                turn = 0
            else:
                result_ref, receipt = page_receipt
                original = receipt["content"]
                turn = receipt.get("turn", 0)
            # Continuation replaces the pause body in the original protocol
            # slot. A call ID alone does not identify the result bytes.
            self._evict(tcid)
            self.entries[tcid] = {
                "key": key, "size": len(content), "turn": turn, "evicted": False,
                "replayable": replayable, "ok": ok, "adopted": True,
                # 续跑恢复的历史不是本进程写的，但 session 级 run 目录活过
                # worker 重启 —— log 里常躺着它的原文。查一下再定资格，
                # 别把可无损驱逐的错判成不可驱逐（issue #710）。
                "logged": bool(result_ref), "result_ref": result_ref,
                "content_sha256": content_hash,
                "original": original if _compactor_for(key) is not None else None,
            }
            # Do not mark an adopted page as a complete live producer result.
            n += 1
        return n

    def sync(self, messages: list) -> int:
        """按**当前 messages 现算**哪些副本还在场。返回新判定为不在场的条数。

        任何人动过 messages 之后都该调一次 —— summarizer 整段替换、轮事务回滚、
        pause/resume 重建，都会让某条 tool 消息消失或变成别的东西。

        ## 为什么是"现算"而不是"通知我"

        工作集的 `live` 一旦与真实 messages 脱节，后果不是少省点空间，是**死循环**：
        `is_live` 说"完整答案正摆在眼前"，于是 lookup 回一个指针让模型"往上翻"，
        而那条消息其实已经被摘要吃掉了 —— 模型翻不到，只能再问，再拿到同一个
        指针。框架把它锁死在一个它无法满足的指令上。

        指望每个改动 messages 的地方都记得通知工作集，就是在给这类脱节留门
        （少通知一处 = 一个死循环，且不报错）。判据从现场算，不可能漏。
        """
        present = {
            getattr(m, "tool_call_id", None): hashlib.sha256(
                (getattr(m, "content", "") or "").encode("utf-8")).hexdigest()
            for m in messages
            if getattr(m, "role", None) == "tool"
            and not (getattr(m, "content", "") or "").startswith(TOMBSTONE_PREFIX)
        }
        from .llm import is_primary_input
        primary = {m.tool_call_id for m in messages if m.role == "tool" and is_primary_input(m)}
        n = 0
        for tcid in list(self.entries):
            e = self.entries[tcid]
            e["primary_input"] = tcid in primary
            if not e.get("evicted") and present.get(tcid) != e.get("content_sha256"):
                self._evict(tcid)
                n += 1
        return n

    def enforce_budget(self, messages: list, *, max_bytes: int,
                       protect_turn_ge: int | None = None, rendered=None) -> int:
        """**只做驱逐决策**，不渲染 —— 渲染交给 `apply()`（决策与渲染分离）。

        活副本总量超预算 → 按 LRU（最久没用的先走）驱逐，直到回到预算内。

        使用发送视图计费。模型明确要求保留的短摘录最后驱逐，仍受同一预算约束。
        驱逐后可按历史归档目录里的原始定位符重读。

        `protect_turn_ge`：turn ≥ 此值的条目不驱逐。预算改成"窗口减其余一切
        现算"（issue #710）之后预算可以变得很紧，紧到轮到**上一轮刚返回、
        模型还没读过**的结果 —— 驱逐它是活锁（模型看不到任何结果，只能重调，
        重调的又被驱逐）。最近一轮的结果是本轮的输入，不是可回收的历史。
        """
        # 先与现场对齐：认领账上没有的，销掉已不在场的。别拿一份过期的账算预算。
        from core.tool_call_cache import is_cacheable
        self.adopt(messages, replayable_of=is_cacheable)
        self.sync(messages)
        if max_bytes <= 0:
            # 配置写错时的保护，**不是**"全部驱逐"的开关：预算算成 0 或负数
            # 说明上游算错了，此时什么都不驱逐比清空工作集安全得多。
            return 0
        # ── 驱逐资格 = 可取回性（issue #710 重推）────────────────────────────
        #
        # 旧的两条豁免（失败结果不驱逐；非 replayable 无 compactor 不驱逐）是
        # 从 run log 存在**之前**的清除层原样继承的 —— 那个世界里驱逐即真丢，
        # fail-closed 是对的。步 0 落盘之后，判据换了根：**原文在 run log 里的，
        # 驱逐是无损的**（墓碑指针指向原文，宪法条款满足），与它可不可重放、
        # 成没成功无关 —— "不可重放"约束的是能不能建议模型重跑，不是框架能不能
        # 取回。把两者混为一谈，就是 qinp 会话里 13 份 25k 字符的 blocked 报告
        # 无限累积、直到网关 400 杀 run 的那条路。
        #
        # 仍然保护的只剩一类：**哪儿都取不回**的结果 —— 那才是真丢，
        # fail-closed 原样成立。注意失败结果的"可取回"只能来自 run log：
        # 重放会**重新执行**（对失败既危险又不是取回），compactor 摘要也
        # 不该替失败正文说话 —— 所以失败结果的资格只看 `logged`。
        #
        # 驱逐顺序（越靠前越先走）：可重放的 > 落盘的成功结果 > 落盘的失败结果
        # （失败正文是自纠依据，LRU 天然保住最近一条；老失败在 log 里没有丢），
        # 同类内按 turn 旧的先走。
        def _eligible(e: dict) -> bool:
            if e.get("primary_input"):
                return False
            if protect_turn_ge is not None and e.get("turn", 0) >= protect_turn_ge:
                return False
            if not e.get("ok", True):
                return bool(e.get("logged"))
            return bool(e.get("replayable") or e.get("logged")
                        or _compactor_for(e["key"]) is not None)

        # Use the same character units and projection as derived_tool_budget_bytes.
        # The canonical size is kept for recovery and for callers without a projection.
        costs = {m.tool_call_id: len(m.content or "") for m in
                 (rendered if rendered is not None else messages) if m.role == "tool"}

        def cost(tcid, entry):
            return costs.get(tcid, entry["size"])

        alive = [(bool(e.get("ok") and _retained_read(e["key"])), 0 if e.get("replayable") else 1,
                  0 if e.get("ok", True) else 1,
                  e["turn"], tcid, e)
                 for tcid, e in self.entries.items()
                 if not e.get("evicted") and _eligible(e)]
        # 预算的语义是"**全部**工具活副本占多少"（推导预算按此扣窗口），
        # 不可驱逐/受保护的那部分同样占着窗口 —— 从预算里扣掉，别让它们
        # 在账外白坐（账外坐着 = 预算全绿、窗口照样爆，issue #710 同型）。
        shielded = sum(cost(tcid, e) for tcid, e in self.entries.items()
                       if not e.get("evicted") and not _eligible(e))
        effective_budget = max(0, max_bytes - shielded)
        total = sum(cost(tcid, e) for *_, tcid, e in alive)
        if total <= effective_budget:
            return 0
        alive.sort()                       # 可重调的 > 落盘成功 > 落盘失败；旧的先走
        n = 0
        for *_, tcid, e in alive:
            if total <= effective_budget:
                break
            total -= cost(tcid, e)
            self._evict(tcid)
            n += 1
        return n

    def stats(self) -> dict:
        alive = [e for e in self.entries.values() if not e.get("evicted")]
        return {
            "live_entries": len(alive),
            "live_bytes": sum(e["size"] for e in alive),
            "evicted": sum(1 for e in self.entries.values() if e.get("evicted")),
        }


_VIEW_KEY = "_context_view"


def get(state: Any) -> ContextView | None:
    """取本 run 的工作集（没有 hook_state 的裸 state 返回 None）。"""
    hs = getattr(state, "hook_state", None)
    if hs is None:
        return None
    view = hs.get(_VIEW_KEY)
    if not isinstance(view, ContextView) or view._workspace != conversation_workspace(state):
        view = ContextView(state)
        hs[_VIEW_KEY] = view
    return view
