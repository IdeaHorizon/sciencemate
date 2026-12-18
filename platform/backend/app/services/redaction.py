"""Fail-closed transcript redaction performed before event persistence."""

from __future__ import annotations

import re
import json
from dataclasses import dataclass
from functools import cache
from typing import Any

REDACTED = "[REDACTED]"
REDACTED_CONNECTION = "[REDACTED_CONNECTION_STRING]"
MAX_DEPTH = 12
MAX_COLLECTION_ITEMS = 200
MAX_STRING_LENGTH = 4_000
#: 有意携带的长文本（diff 正文）。4000 字符是给**任意**字符串兜底的上限，
#: 套在这类字段上等于把证据剪掉一大半 —— 而且是静默剪：调用方照样报
#: "未截断"，读者会把断口当成"改动到此为止"。它们的体积由产出方各自限额，
#: 这里只留一个防爆的天花板（与 ProjectRepository.diff 的 200KB 对齐）。
MAX_LONG_TEXT_LENGTH = 200_000
LONG_TEXT_KEYS = {"patch"}

#: 协议单行读上限 —— 与"最大合法事件"同源推导，别在两边各写一个数。
#:
#: 2026-08-19 事故：发送端按上面的 200K 字符放行 diff 正文（设计上合法的
#: 流量），接收端 socket 却吃 asyncio 的 64KB 默认 limit —— stdio 那条管子
#: 当年设了 4MB，P0-2 换 socket 时这个数字没跟过来。一条 76 分钟的研究 run
#: 被一行合法事件杀死。同一个契约两份抄件，分叉时两边都不报错。
#:
#: 4MB = 200K 字符 × 4 字节（UTF-8 最坏）× 若干长文本字段 + 信封余量。
#: import 时校验这层推导关系：谁改了脱敏上限而没顾及传输，当场炸。
PROTOCOL_LINE_LIMIT_BYTES = 4 * 1024 * 1024

assert PROTOCOL_LINE_LIMIT_BYTES >= MAX_LONG_TEXT_LENGTH * 4 + 65_536, (
    "传输单行上限必须容得下最大合法脱敏事件（MAX_LONG_TEXT_LENGTH×4 + 信封）"
)

_SENSITIVE_KEYS = {
    "accesskey",
    "accesstoken",
    "apikey",
    "apitoken",
    "authorization",
    "authtoken",
    "bearertoken",
    "clientsecret",
    "connectionstring",
    "cookie",
    "credential",
    "databaseurl",
    "dsn",
    "idtoken",
    "password",
    "passwd",
    "privatekey",
    "refreshtoken",
    "secret",
    "token",
}
_SENSITIVE_KEY_SUFFIXES = (
    "accesskey",
    "accesstoken",
    "apikey",
    "apitoken",
    "authorization",
    "authtoken",
    "bearertoken",
    "clientsecret",
    "connectionstring",
    "cookie",
    "credential",
    "databaseurl",
    "dsn",
    "idtoken",
    "password",
    "passwd",
    "privatekey",
    "refreshtoken",
    "secret",
    "token",
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_API_TOKEN = re.compile(r"\b(?:sk|pk)_[A-Za-z0-9_-]{8,}\b|\bsk-[A-Za-z0-9_-]{8,}\b")
_CONNECTION = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqp)://[^\s]+"
)
# Each header has a literal dash delimiter. Search the footer once, rather
# than restarting an unbounded .*? scan for every unmatched BEGIN header.
_PRIVATE_KEY_START = re.compile(r"-----BEGIN [^-]*PRIVATE KEY(?:-----|(?=\r?\n|$))")
_PRIVATE_KEY_END = re.compile(r"-----END [^-]*PRIVATE KEY-----")
#: AWS access key id。补丁正文从前在仓库层另扫一遍这类模式再把整个文件扣下
#: （`_secret_like`）；"人能看见什么"只在这一层判，仓库层只管写边界。
_AWS_ACCESS_KEY = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
#: GitHub 的个人 / OAuth / 应用 token 与细粒度 PAT（``ghp_…``、``github_pat_…``）。
_GITHUB_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b")
_WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]")


#: 「长得像密钥的值」按这个次序替换。界面入库（``RedactionPolicy``）与诊断包
#: （``session_diagnostics``）共用这一张表 —— 两边各写一份，新加的形状就只有一边认得。
_SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_AWS_ACCESS_KEY, REDACTED),
    (_GITHUB_TOKEN, REDACTED),
    (_CONNECTION, REDACTED_CONNECTION),
    (_BEARER, REDACTED),
    (_API_TOKEN, REDACTED),
)
# Input and recursive decoded-string budgets are fail-closed, not evidence
# truncation. Diagnostics also runs this work in an independently killable process.
MAX_TEXT_REDACTION_CHARS = 64 * 1024 * 1024
MAX_DECODED_STRING_DEPTH = 12


def _json_fragment(text: str) -> bool:
    fragment = text.lstrip()
    if fragment.startswith("{"):
        return fragment[1:].lstrip().startswith(('"', "}"))
    if fragment.startswith("["):
        first = fragment[1:].lstrip()
        return bool(first) and (first[0] in '"{[]-0123456789' or first.startswith(("true", "false", "null")))
    return False


def is_sensitive_key(key: object) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return normalized in _SENSITIVE_KEYS or normalized.endswith(_SENSITIVE_KEY_SUFFIXES)


def _scrub_private_keys(text: str) -> tuple[str, int]:
    chunks, cursor, count = [], 0, 0
    for header in _PRIVATE_KEY_START.finditer(text):
        if header.start() < cursor:
            continue
        footer = _PRIVATE_KEY_END.search(text, header.end())
        stop = footer.end() if footer else len(text)
        chunks.extend((text[cursor:header.start()], REDACTED))
        cursor, count = stop, count + 1
        if footer is None:
            break  # An incomplete private key must not leave its body visible.
    chunks.append(text[cursor:])
    return "".join(chunks), count


def scrub_secret_values(text: str) -> tuple[str, int]:
    text, count = _scrub_private_keys(text)
    for pattern, replacement in _SECRET_VALUE_PATTERNS:
        text, hits = pattern.subn(replacement, text)
        count += hits
    return text, count


def _string_end(text: str, start: int) -> int | None:
    """Consume a quoted token once; escaped quotes never start suffix rescans."""
    position = start + 1
    while position < len(text):
        char = text[position]
        if char == '"':
            return position + 1
        position += 2 if char == "\\" else 1
    return None


@cache
def _literal_redactor():
    # Resolve the shared implementation once in this process. Re-locating the
    # harness on disk for every JSON key/value exhausted the worker deadline.
    # Never cache credentials, source text, or redacted results.
    from app.services.harness_imports import harness_module

    return harness_module("shared.lib.secret_values").redact_values_counted


def _finish_scrub(text: str, count: int, known_secrets: tuple[str, ...]) -> tuple[str, int]:
    # Identify sensitive keys before replacing literal values: a configured
    # credential named "password" must not hide the password field itself.
    if known_secrets:
        text, known_hits = _literal_redactor()(text, known_secrets)
        count += known_hits
    safe, hits = scrub_secret_values(text)
    return safe, count + hits


def _scrub_text(text: str, known_secrets: tuple[str, ...], depth: int, *, strict_fragment: bool | None = None) -> tuple[str, int]:
    if depth > MAX_DECODED_STRING_DEPTH or len(text) > MAX_TEXT_REDACTION_CHARS:
        return REDACTED, 1
    if strict_fragment is None:
        # A quote in a PDF/PNG or an unfinished ordinary log quotation is not
        # evidence of a secret. Malformed declared JSON remains fail-closed;
        # an identified sensitive field below always masks its whole value.
        strict_fragment = _json_fragment(text)
    count = 0
    if '"' not in text:
        return _finish_scrub(text, count, known_secrets)
    chunks, cursor, position = [], 0, 0
    decoder = json.JSONDecoder()
    while position < len(text):
        if text[position] != '"':
            position += 1
            continue
        stop = _string_end(text, position)
        if stop is None:
            if not strict_fragment:
                chunks.append(text[cursor:])
                return _finish_scrub("".join(chunks), count, known_secrets)
            chunks.extend((text[cursor:position], REDACTED))
            return _finish_scrub("".join(chunks), count + 1, known_secrets)
        token = text[position:stop]
        try:
            decoded = json.loads(token)
        except (ValueError, RecursionError):
            if not strict_fragment:
                position = stop
                continue
            chunks.extend((text[cursor:position], json.dumps(REDACTED)))
            cursor, position, count = stop, stop, count + 1
            continue
        after = stop
        while after < len(text) and text[after].isspace():
            after += 1
        if after < len(text) and text[after] == ":":
            sensitive_value = is_sensitive_key(decoded)
            safe_key, hits = _scrub_text(decoded, known_secrets, depth + 1,
                                         strict_fragment=_json_fragment(decoded))
            if hits:
                chunks.extend((text[cursor:position], json.dumps(safe_key, ensure_ascii=False)))
                cursor, count = stop, count + hits
            if sensitive_value:
                value_start = after + 1
                while value_start < len(text) and text[value_start].isspace():
                    value_start += 1
                try:
                    _, value_end = decoder.raw_decode(text, value_start)
                except (ValueError, RecursionError):
                    value_end = len(text)  # No raw fallback for a partial sensitive value.
                chunks.extend((text[cursor:value_start], json.dumps(REDACTED)))
                cursor, position, count = value_end, value_end, count + 1
                continue
        else:
            # Values and array members may themselves contain escaped JSON or
            # ordinary diagnostic text. Decode only in this bounded recursion;
            # original spelling is retained when nothing needed redaction.
            safe, hits = _scrub_text(decoded, known_secrets, depth + 1,
                                     strict_fragment=_json_fragment(decoded))
            if hits:
                chunks.extend((text[cursor:position], json.dumps(safe, ensure_ascii=False)))
                cursor, count = stop, count + hits
        position = stop
    chunks.append(text[cursor:])
    return _finish_scrub("".join(chunks), count, known_secrets)


def scrub_secrets_in_text(text: str, *, known_secrets=()) -> tuple[str, int]:
    """Bounded lexical redaction for text/JSON/arrays/escaped JSON, without backtracking.

    Any processing error fails closed. It never restores unredacted original
    text because a diagnostic fragment is malformed or exceeds a budget.
    """
    try:
        return _scrub_text(text, tuple(secret for secret in known_secrets if secret), 0)
    except Exception:
        return REDACTED, 1


@dataclass(frozen=True, slots=True)
class RedactionResult:
    value: Any
    warnings: tuple[str, ...]


class RedactionPolicy:
    """Sanitize nested JSON-like values and never pass unsupported values through."""

    def sanitize(
        self, value: Any, *, max_string_length: int = MAX_STRING_LENGTH
    ) -> RedactionResult:
        """脱敏。`max_string_length` 是**顶层**字符串的上限 —— 直接送一份 diff
        进来的调用方（不带 key，所以吃不到 `LONG_TEXT_KEYS`）用它抬限额。"""
        warnings: list[str] = []
        try:
            sanitized = self._sanitize(
                value, path="$", depth=0, warnings=warnings, limit=max_string_length
            )
        except Exception:
            sanitized = {"redacted": True}
            warnings.append("redaction_failed_closed")
        return RedactionResult(sanitized, tuple(dict.fromkeys(warnings)))

    def _sanitize(
        self,
        value: Any,
        *,
        path: str,
        depth: int,
        warnings: list[str],
        limit: int = MAX_STRING_LENGTH,
    ) -> Any:
        if depth > MAX_DEPTH:
            warnings.append("maximum_depth")
            return REDACTED
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return self._sanitize_string(value, path=path, warnings=warnings, limit=limit)
        if isinstance(value, dict):
            output: dict[str, Any] = {}
            for index, (key, child) in enumerate(value.items()):
                if index >= MAX_COLLECTION_ITEMS:
                    warnings.append("object_truncated")
                    break
                safe_key = str(key)[:200]
                child_path = f"{path}.{safe_key}"
                normalized_key = re.sub(r"[^a-z0-9]", "", safe_key.lower())
                if is_sensitive_key(safe_key):
                    output[safe_key] = REDACTED
                    warnings.append("sensitive_field")
                else:
                    output[safe_key] = self._sanitize(
                        child,
                        path=child_path,
                        depth=depth + 1,
                        warnings=warnings,
                        limit=(
                            MAX_LONG_TEXT_LENGTH
                            if normalized_key in LONG_TEXT_KEYS
                            else limit
                        ),
                    )
            return output
        if isinstance(value, (list, tuple)):
            if len(value) > MAX_COLLECTION_ITEMS:
                warnings.append("array_truncated")
            return [
                self._sanitize(
                    child,
                    path=f"{path}[{index}]",
                    depth=depth + 1,
                    warnings=warnings,
                    limit=limit,
                )
                for index, child in enumerate(value[:MAX_COLLECTION_ITEMS])
            ]
        warnings.append("unsupported_type")
        return REDACTED

    def _sanitize_string(
        self, value: str, *, path: str, warnings: list[str], limit: int = MAX_STRING_LENGTH
    ) -> str:
        sanitized, hits = scrub_secret_values(value)
        if hits:
            warnings.append("sensitive_value")

        if sanitized.startswith("/") or _WINDOWS_PATH.match(sanitized):
            normalized = sanitized.replace("\\", "/")
            parts = [part for part in normalized.split("/") if part]
            sanitized = "…/" + "/".join(parts[-2:]) if parts else "…"
            warnings.append("path_minimized")

        if len(sanitized) > limit:
            sanitized = sanitized[:limit] + "…[TRUNCATED]"
            warnings.append("string_truncated")
        return sanitized


DEFAULT_REDACTION_POLICY = RedactionPolicy()
