"""Machine-checkable subset of human delivery constraints.

Only an unambiguous JSON-field statement is compiled. Other prose remains
visible for human review. Never run code, templates or regexes from a rule.
"""

from __future__ import annotations

import json
import math
import operator
import re
from dataclasses import asdict, dataclass

from core import memory
from core.memory_intent import disputed
from core.research_intake import session_human_requests


@dataclass(frozen=True)
class Requirement:
    field: str
    op: str
    value: object
    source: str

    def matches(self, record: dict) -> bool:
        if self.field not in record:
            return False
        if self.op == "present":
            return True
        actual = record[self.field]
        if self.op == "=":
            return actual == self.value and isinstance(actual, bool) == isinstance(self.value, bool)
        if not all(
            type(v) in (float, int) and (type(v) is int or math.isfinite(v))
            for v in (actual, self.value)
        ):
            return False
        return {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt}[self.op](
            actual, self.value
        )


_KEY = r'["\x60“]?([A-Za-z_][\w-]{0,95})["\x60”]?'
_JSON = r"(?i:JSON)\s*(?:中|的|中(?:的)?)?\s*"
_FIELD = r"(?:字段|(?i:field|key)\s+)"
_OP = (
    (">=", r">=|≥|至少(?:为)?|不低于|at least"),
    ("<=", r"<=|≤|最多(?:为)?|不超过|at most"),
    (">", r">|大于|greater than"),
    ("<", r"<|小于|less than"),
    (
        "=",
        r"==?|必须是|设为|改为|使用|应为|等于|固定为|为|取值为|"
        r"(?:equal|equals?|be|set to|change to)\b",
    ),
)
_COMPARE = re.compile(
    _JSON + _FIELD + r"\s*" + _KEY + r"\s*(?:必须|应当|须|应|must(?: be)?\s+|should\s+)?\s*"
    r"(" + "|".join(f"(?:{pat})" for _, pat in _OP) + r")\s*"
    r'("[^"\r\n]{1,128}"|“[^”\r\n]{1,128}”|[+-]?\d+(?:\.\d+)?|[a-zA-Z_][\w-]*)'
    r"(?=\s*(?:[，。,;；!\n]|\.(?:$|\s)|$))",
    re.I,
)
_REQUIRED = re.compile(
    _JSON
    + r"(?:必须|须|应)?(?:包含|提供|包括|must include|must contain)\s*"
    + _FIELD
    + r"\s*"
    + _KEY
    + r"(?=\s*(?:[，。,;；!\n]|\.(?:$|\s)|$))",
    re.I,
)
_CONDITIONAL = re.compile(
    r"只有|仅当|若|如果|除非|可以|禁止|不要|不得|\b(?:if|unless|when|optional|not|never|may)\b",
    re.I,
)


def compile_requirements(text: str, source: str = "project") -> list[Requirement]:
    """Supported examples: 'JSON 字段 size 至少为 25', 'JSON field unit must equal km'."""
    if "json" not in text.casefold() or disputed(text):
        return []
    sentences = re.split(r"(?<=[。；;!！])|(?<=\.)\s+", text)
    return [
        rule
        for line in sentences
        if not _CONDITIONAL.search(line)
        for rule in _sentence_requirements(line, source)
    ]


def _sentence_requirements(text: str, source: str) -> list[Requirement]:
    checks = []
    for match in _COMPARE.finditer(text):
        key, op, raw = match.groups()
        code = next(code for code, pat in _OP if re.fullmatch(pat, op, re.I))
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw.strip('“”"')
        if code != "=" and type(value) not in (int, float):
            continue
        checks.append(Requirement(key, code, value, source))
    checks.extend(Requirement(m[1], "present", None, source) for m in _REQUIRED.finditer(text))
    return checks


def exact_contract(text: str) -> bool:
    """A translation may change every word except the typed predicate."""
    remainder = _REQUIRED.sub("", _COMPARE.sub("", text))
    remainder = re.sub(
        r"(?:本|这个|当前)(?:项目|课题)|每[次份](?:交付|输出|返回)(?:的)?|(?:请)?(?:现在)?记住(?:这个)?(?:项目)?(?:约定|规则)?|"
        r"\b(?:for|in|this|project|every|response|output|please|remember|rule|the)\b",
        "",
        remainder,
        flags=re.I,
    )
    return not re.search(r"[^\s.,，。;；!！]", remainder)


def current_request(state) -> str:
    if not state.hook_state.get("human_intake_ref"):
        return ""
    entries = session_human_requests(state)
    return entries[-1]["text"] if entries and entries[-1].get("source") == "user" else ""


def effective_requirements(state, *, laws=None, request=None) -> tuple[list[Requirement], int]:
    """A current explicit value overrides the same field, never an unrelated field."""
    rules = memory.laws(state) if laws is None else laws
    recent = current_request(state) if request is None else request
    explicit = compile_requirements(recent, "request")
    replaced = {x.field for x in explicit if x.op != "present"}
    checks, unverified = [], 0
    for rule in rules:
        parsed = compile_requirements(rule.text)
        # A paraphrase cannot acquire a new enforceable obligation on its own.
        asserted = {r for quote in rule.derived_from for r in compile_requirements(quote)}
        grounded = [r for r in parsed if r in asserted]
        if not grounded:
            unverified += 1
        checks.extend(x for x in grounded if x.field not in replaced)
    return [*checks, *explicit], unverified


def _object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def validate_output(state, output: str | dict) -> dict:
    """Inspect a JSON result, without approving any unrecognized narrative constraints."""
    checks, unverified = effective_requirements(state)
    record = output
    if isinstance(output, str):
        try:
            record = json.loads(output, object_pairs_hook=_object)
        except (ValueError, RecursionError):
            record = None
    results = [{**asdict(x), "ok": isinstance(record, dict) and x.matches(record)} for x in checks]
    status = (
        "unverified" if not results else "pass" if all(x["ok"] for x in results) else "violation"
    )
    return {"status": status, "checks": results, "unchecked_rules": unverified}


def final_output_issue(state, text: str, *, repairing: bool = False) -> str | None:
    """Run only on a final coordinator JSON delivery, never on prose discussing a rule."""
    if state.node_type != "_orchestrator" or not text.strip():
        return None
    stripped = text.lstrip()
    strict_json = False
    if not repairing and not stripped.startswith(("{", "[", chr(96) * 3)):
        strict_json = bool(
            re.search(
                r"只(?:需)?(?:输出|返回)(?:一个)?\s*JSON|"
                r"(?:return|output) (?:only|just) (?:one |a )?JSON",
                current_request(state),
                re.I,
            )
        )
        if not strict_json:
            return None
    if stripped.startswith(chr(96) * 3):
        match = re.fullmatch(
            chr(96) * 3 + r"(?:json)?\s*(\{.*\}|\[.*\])\s*" + chr(96) * 3,
            stripped.strip(),
            re.S | re.I,
        )
        if match:
            text = match[1]
        elif not repairing:
            return None
    result = validate_output(state, text)
    if result["checks"]:
        state.append_transcript(
            "memory_output_checked",
            status=result["status"],
            checked=len(result["checks"]),
            unchecked=result["unchecked_rules"],
        )
    if result["status"] == "violation":
        missing = [
            {k: x[k] for k in ("field", "op", "value")} for x in result["checks"] if not x["ok"]
        ]
        return (
            "JSON 未满足用户明确指定的字段要求。请核对依据并修正，不能为了通过校验伪造结果。"
            + json.dumps(missing, ensure_ascii=False)
        )
    return None
