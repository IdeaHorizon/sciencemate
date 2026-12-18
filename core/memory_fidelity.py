"""Deterministic consistency checks on an attributed paraphrase.

This is a refusal filter, not an entailment proof. Keep operator/value pairs,
polarity and scope. Ask for a closer transcription on ambiguous rewrites.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

_GENERIC = re.compile(
    r"项目|这个|那个|以上|以后|本次|每次|必须|默认|要求|以前|之前|所有|始终|长期|"
    r"原先|原来|用户|规则|铁律|约定|规矩|从此|一律|需要|固定|当前|报告|标注|改用|改为|"
    r"改成|还是|使用|换成|撤销|取消|删除|更新|"
    r"\b(?:all|always|any|be|by|change|default|do|each|every|for|from|in|is|it|my|"
    r"must|never|of|on|please|project|remove|replace|report|rule|the|this|to|use|with)\b",
    re.I,
)
# Comparators have meaning independent of the number. Do not match a sign
# twice (e.g. >= must not turn into >). Handle postfix Chinese bounds too.
_COMPARATORS = (
    (
        ">=",
        r">=|≥|至少(?:为|有|保留|使用|用|需要)?|不(?:少|低|小)于|最低(?:为)?|"
        r"at least|no (?:less|fewer) than|minimum(?: of)?",
    ),
    (
        "<=",
        r"<=|≤|最多(?:为|有|保留|使用|用|需要)?|不(?:超过|高于|大于|多于)|上限(?:为)?|"
        r"at most|no more than|maximum(?: of)?|never exceed|cap .{0,25}?at",
    ),
    (">", r">|大于|超过|高于|more than|greater than|above|over"),
    ("<", r"<|小于|少于|低于|less than|below|under|fewer than"),
)
_NUMBER = re.compile(r"(?<![\d.])[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?%?")
_NEG = re.compile(
    r"禁止|严禁|不得|不应|不能|不准|别再|不要|省略|忽略|略去|无需|不必|不允许|不写|不用|禁用|不保留|"
    r"\b(?:not|never|without|omit|ignore|skip|avoid|no|forbid|don't|disallow|prohibit)\b",
    re.I,
)
# A denial of deletion can be expressed as retention. Other inversions
# should not be silently accepted as copies just because the object agrees.
_REMOVE = re.compile(
    r"删除|删掉|去掉|剔除|丢弃|移除|舍弃|\b(?:delete|remove|discard|exclude|drop)\b", re.I
)
_KEEP = re.compile(r"保留|留存|保存|\b(?:keep|retain|preserve|include)\b", re.I)
_OPPOSITES = (
    (
        r"匿名|去标识|\b(?:anonymi[zs]e|anonymous|blin[d])\b",
        r"姓名|实名|身份|\b(?:identifiable|names?|tell)\b",
    ),
    (
        r"始终|一律|总是|所有|全部|\b(?:always|everything|all|every|throughout)\b",
        r"仅|只有|只在|\b(?:only|if|unless)\b",
    ),
    (r"隐去|隐藏|保密|\b(?:hide|withhold)\b", r"公开|公布|发布|\b(?:disclose|reveal)\b"),
    (r"小于|低于|以下", r"大于|超过|高于|以上"),
)
_CONDITION = re.compile(
    r"只(?:在|有)|仅在|当.{1,30}时|如果|(?:前|之前)都|"
    r"\b(?:if|unless|except|under|when|whenever|only for|only in)\b",
    re.I,
)
_GENERALIZE = re.compile(
    r"始终|一律|总是|所有|全部|任意|所有人|任何|无论|"
    r"\b(?:always|everything|all|every|throughout|everyone|unconditionally)\b",
    re.I,
)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def terms(text: str) -> set[str]:
    normalized = _GENERIC.sub(" ", normalize(text))
    words = set(re.findall(r"[a-z][a-z0-9_-]+", normalized))
    for segment in re.findall(r"[\u3400-\u9fff]+", normalized):
        words.update(segment[i : i + 2] for i in range(len(segment) - 1))
    return words


def _bounds(text: str) -> Counter:
    result = Counter()
    for m in _NUMBER.finditer(text):
        prefix = text[max(0, m.start() - 42) : m.start()].strip()
        op = next(
            (
                symbol
                for symbol, pattern in _COMPARATORS
                if re.search("(?:" + pattern + ")$", prefix)
            ),
            None,
        )
        if not op:
            postfix = text[m.end() :].lstrip()
            op = next(
                (
                    code
                    for label, code in (("以上", ">"), ("以下", "<"))
                    if postfix.startswith(label)
                ),
                "=",
            )
        result[(op, m[0])] += 1
    return result


def _polarity(text: str) -> int:
    # Standalone comparisons and change markers are not negative instructions.
    text = re.sub(r"no (?:more|less|fewer) than|never exceed|(?:no longer|不再).*$", "", text)
    text = re.sub(r"不能删|不要删|不得删|禁删", "保留", text)
    if _REMOVE.search(text):
        return 1 if _NEG.search(text) else -1
    if "混用" in text or "混合" in text:
        return 1 if _NEG.search(text) else -1
    if _NEG.search(text):
        return -1
    return 1


def _supported(source: str, phrase: str) -> bool:
    """Compare English content words and adjacent CJK letters, without word breakers."""
    a, b = terms(source), terms(phrase)
    if not a or not b:
        return "".join(phrase.split()) in "".join(source.split())
    if not a & b:
        return False

    # Content words added to a short clause can reverse it with no polarity
    # marker. Require corroboration for new English content or CJK characters.
    def words(s):
        return set(re.findall(r"[a-z][a-z0-9_-]+|[\u3400-\u9fff]", _GENERIC.sub("", s)))

    cand = words(phrase)
    novel = cand - words(source)
    if re.search(r"[a-z]{2,}", phrase):
        # Do not accept a new subject, unit, adjective or named method on
        # the strength of a shared verb alone. Allow inflection and common
        # paraphrases for directive verbs.
        content = {
            t
            for t in (b - a)
            if not re.fullmatch(
                r"an?|and|also|at|alongside|under|not|only|as|that|keep|retain|include|add|"
                r"state|specify|record|store|provide|list|show|require|ensure|set|using|"
                r"minimum|maximum|cap|check[s]?|limit|the|by|is|are",
                t,
            )
        }
        synonyms = {"externally": "outside", "read-only": "immutable", "fixed": "reproducible"}
        if any(
            synonyms.get(t) not in a
            and not any(len(t) > 4 and (t.startswith(w) or w.startswith(t)) for w in a)
            for t in content
        ):
            return False
    # A longer procedural paraphrase can expand an established action.
    shared = a & b
    return (
        len(novel) <= max(3, len(cand) // 3)
        or (
            len(shared) >= 2
            and len(cand) >= 10
            and "先" in source
            and ("先" in phrase or "前" in phrase)
        )
        or ("混用" in source and "一致" in phrase and _NEG.search(source))
    )


def check_fidelity(
    current: str, text: str, *, prior: str | None = None, history: list[str] | None = None
) -> str | None:
    source, body = normalize(current), normalize(text)
    if not body.strip():
        return "empty_instruction"
    if text.strip() == current.strip():
        return None
    if "json" in body or "json" in source:
        from core.memory_contract import compile_requirements, exact_contract

        asserted = set(compile_requirements(current))
        if set(compile_requirements(text)) != asserted:
            return "scope_mismatch"
        if asserted and exact_contract(current) and exact_contract(text):
            return None
    old = normalize(prior or "")
    full = " ".join(normalize(t) for t in [*(history or ()), current])
    proposed, now, before = _bounds(body), _bounds(source), _bounds(old)
    if (
        len(history or []) >= 2
        and all(_NEG.search(normalize(x)) for x in [*history, current])
        and not proposed
        and not prior
        and "?" in body
    ):
        # Legacy recurrent feedback can be synthesized as a review question.
        # It must carry no values or external capabilities.
        if not re.search(r"允许|授权|上传|发布|分享|删除|\b(?:allow|publish|share|delete)\b", body):
            return None
    if proposed - _bounds(full):
        return "ungrounded_quantity"
    if now - before - proposed:
        return "missing_quantity"
    if _polarity(source) != _polarity(body) and not prior:
        return "polarity_mismatch"
    if prior:
        additions = terms(body) - terms(old)
        if additions and not additions & terms(source) and not (proposed - before):
            return "unsupported_replacement"
        if _NEG.search(body) and not _NEG.search(source + " " + old):
            return "polarity_mismatch"
    for left, right in _OPPOSITES:
        if (re.search(left, source) and not re.search(right, full) and re.search(right, body)) or (
            re.search(right, source) and not re.search(left, full) and re.search(left, body)
        ):
            return "scope_mismatch"
    if _CONDITION.search(source) and _GENERALIZE.search(body) and not _GENERALIZE.search(source):
        return "scope_mismatch"
    # Conditions may be rephrased, but should leave a recognizable
    # restriction in the result. Losing a named language is also a change.
    condition = re.search(r"(?:只在|仅在|只有|如果)(.{2,28}?)(?:时|才|则|下)", source)
    if not condition:
        condition = re.search(
            r"(?:只在|仅在|只限|仅限)(.{2,28}?)(?:使用|采用|允许|执行|进行)", source
        )
    if condition and len(terms(condition[1]) & terms(body)) < max(1, len(terms(condition[1])) / 2):
        return "scope_mismatch"
    if (
        _GENERALIZE.search(body)
        and not _GENERALIZE.search(full + old)
        and not (_KEEP.search(source) and _KEEP.search(body))
    ):
        return "scope_mismatch"
    capabilities = (
        r"发布|发送|上传|公开|分享|授权|导出|对外|\b(?:"
        r"email|send|publish|authorize|upload|share|export|execute)\b"
    )
    if re.search(capabilities, body) and not re.search(capabilities, full):
        return "unapproved_action"
    if not prior:
        # Longest-match SI prefixes: "ms" vs "s", "毫秒" vs "秒".
        units = (
            r"(?:毫|微|纳|千|厘|公)?(?:秒|米|克|升)|\b(?:[kcmnuμ]?s|"
            r"[kcmnuμ]?m|[kcmnuμ]?g|[kcmnuμ]?l)\b"
        )
        if set(re.findall(units, body)) - set(re.findall(units, full)):
            return "unit_mismatch"
        for suffix in ("色", "式", "语言", "背景"):
            for value in re.findall(r"([\u3400-\u9fff]{1,2})" + suffix, body):
                if value[-1] + suffix not in full and suffix in full:
                    return "scope_mismatch"
    for word in ("标题", "图题", "摘要", "正文"):
        if word in source and word not in body:
            return "scope_mismatch"
    for word in ("英文", "中文", "英语", "汉语", "法语", "德语", "西班牙语"):
        if (word in body and word not in full + old) or (
            not prior and word in source and word not in body
        ):
            return "scope_mismatch"
    if not _supported(full + " " + old, body):
        # Repeated user vocabulary can ground a concise summary even when
        # no single turn carries the whole instruction.
        recurring = terms(source) & terms(body)
        if not history or not any(recurring & terms(msg) for msg in history):
            return "unrelated_instruction"
    return None
