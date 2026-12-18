"""Determine who is authorizing which change. Text faithfulness is a separate check.

Only an actual, current request can authorize an edit. Earlier turns may provide
evidence, never an exception to today's limits. A failed inference is recoverable
by quoting a more accurate instruction or by asking for clarification.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

from core.memory_fidelity import check_fidelity, terms


def _pattern(text: str) -> re.Pattern:
    return re.compile(text, re.I)


_TEMP = _pattern(
    r"这(?:个|一)(?:例子|样本|草稿|演示)|这回|"
    r"本[次轮回]|此次|暂时|临时|暂且|仅此|一次性|现在先|先试|试一(?:下|次|张|份|轮)|今天(?!起)|明天|当前这|"
    r"这(?:一)?[次轮张份批]|只针对本轮|这一步|预演|仅作测试|此刻|刚发的|别当成|后续再定|另议|"
    r"(?:不要|不用|别|请勿|不得).{0,10}(?:记住|设成|写入|长期|记为|记成)|"
    r"\b(?:this (?:one|time|round|turn|session|draft|sample)|just (?:this|once)|for now|"
    r"temporar(?:y|ily)|(?:do not|don't|never) (?:remember|save|store)|today(?:'s)?|tomorrow|"
    r"one[- ]off|current draft|(?:pilot|example|report|meeting|draft) only|just for|for this (?:report|chart|draft))\b")
_PERSONAL = _pattern(
    r"(?:所有|全部|任何|一切|各个|每个|跨|其他|不同|其它)(?:的)?(?:科研)?(?:项目|课题|研究)|"
    r"全局|个人(?:偏好|习惯)|我(?:更)?偏好|"
    r"\b(?:(?:all|every|across|other)(?: my| our)? (?:projects?|stud(?:y|ies))|"
    r"global(?:ly)?|personal preference|i prefer)\b")
_PROJECT = _pattern(
    r"(?:本|这个|该|当前)(?:科研)?(?:项目|课题|研究|仓库)|"
    r"\b(?:this|the current) (?:project|study|repo(?:sitory)?|collaboration)\b")
_DURABLE = _pattern(
    r"规矩|铁律|始终|以后|每[次当份轮张]|今后|后续|从下[次一]|长期|默认|务必|必须|永远|一律|一直|记住|"
    r"\b(?:always|never|remember|every|each|whenever|all future|by default|from now on|going forward|throughout)\b")
_CHANGE = _pattern(
    r"改为|改成|改用|换成|切换|替换|改一下|修改|取代|更新|改写|更正|不再执行|"
    r"\b(?:switch|change|replace|revise|update|instead|no longer|correct the)\b")
_DROP = _pattern(
    r"撤销?|删(?:除)?|去掉|不要了|取消|作废|废止|别再|忘掉|"
    r"\b(?:drop|remove|retire|revoke|forget|delete|stop using|rescind|withdraw)\b")
_NEGATED = _pattern(
    r"(?:不要|不用|别|不准|不得|不能|无需|勿|禁止|不许|不想|不必).{0,6}"
    r"(?:撤|删|去掉|取消|作废|忘掉|改|替换|更新)|"
    r"\b(?:do not|don't|never|must not|cannot|should not)\s+(?:\w+\s+)?"
    r"(?:revoke|remove|drop|delete|replace|change|update|withdraw|retire|forget|modify)\b")
# Classify the entire utterance *before* looking for directive verbs. A quoted
# request followed by a refusal outside its clause cannot become consent.
_UNCOMMITTED = _pattern(
    r"尚未|未同意|没(?:有)?同意|不同意|请勿执行|不要执行|不采纳|暂不|暂时别|仅作背景|"
    r"有人(?:说|建议)|只是引用|转述|仅为示例|举例|例如[：:]|评审(?:问|建议)|"
    r"再讨论|商量|待定|考虑一下|你怎么看|要不要|是否应该|考虑(?:一下)?是否|你觉得|能否讨论|后来否定|原以为|上一版|"
    r"\b(?:a colleague|my coauthor|the reviewer|someone said|suggested|just an example|"
    r"not an instruction|no agreement|not agreed|not yet|i disagree|what do you think|"
    r"should we|would that|we found|we observed|we used|the previous|not decided|undecided|"
    r"do not (?:follow|act|apply|execute)|quoted|the note says|please critique|for illustration|for example)\b|"
    r"(?:本|该|这个)(?:项目|研究|课题)(?:的)?(?:数据|样本|结果|发现|曾经|之前)(?:是|为|有|了|显示|发现)")
_GOAL = _pattern(
    r"(?:研究|项目|长期|最终|课题)(?:的)?(?:研究)?(?:目标|问题|目的)|目标(?:是|定为)|"
    r"要回答的问题|最终(?:改为|交|完成|提交|交付)|"
    r"\b(?:goal|objective|research question|long[- ]term aim|aim of|final deliverable|project aims? to)\b")
_DIRECTED = _pattern(r"铁律|规则|约定|要求|规矩|指令|偏好|忘掉|别再|\b(?:rule|directive|forget|preference|requirement|policy|mandate)\b")


def disputed(message: str) -> bool:
    return bool(_UNCOMMITTED.search(message) or
                (re.search(r"[?？]", message) and not _GOAL.search(message)))


def memory_requested(message: str) -> bool:
    """Mount the existing tools, without giving the discovery hint authority to write."""
    return any(p.search(message) for p in (_PERSONAL, _PROJECT, _DURABLE, _CHANGE, _GOAL, _DIRECTED)) or bool(
        re.search(r"记忆|记下来|还记得|长期|偏好|手册|\b(?:memory|remember|preferences?|recall)\b", message, re.I))


def temporary(message: str) -> bool:
    return bool(_TEMP.search(message))


def _refusal(message: str) -> str | None:
    if temporary(message):
        return "request_only"
    if disputed(message):
        return "authorization_unclear"
    if _PERSONAL.search(message):
        return "personal_review_required"
    return None


def _target(message: str, rules: Sequence[str]) -> int | None:
    """Prefer a complete named rule to topical overlap, never resolve a tie by order."""
    def norm(t):
        return re.sub(r"[\W_]+", "", t.casefold())

    named = [i for i, text in enumerate(rules) if norm(text) and norm(text) in norm(message)]
    if named:
        return named[0] if len(named) == 1 else None
    # In "replace A with B", the new value may share a word with an
    # unrelated existing rule. Select by the old object when explicit.
    replacing = re.search(r"\b(?:replace|change|switch)\s+(.+?)\s+(?:with|to)\s+", message, re.I)
    words = terms(replacing[1] if replacing else message)
    if replacing and not any(terms(t) & words for t in rules):
        words = terms(message)
    scores = []
    for i, text in enumerate(rules):
        nouns = terms(text)
        overlap = len(words & nouns)
        if overlap:
            scores.append((overlap, overlap / len(nouns), i))
    scores.sort(reverse=True)
    if not scores or (len(scores) > 1 and scores[0][0] == scores[1][0]):
        return None
    return scores[0][2]


def permit_retirement(current: str, rules: Sequence[str], index: int) -> bool:
    if _refusal(current) or _NEGATED.search(current):
        return False
    return any(_DIRECTED.search(clause) and _DROP.search(clause) and _target(clause, rules) == index
               for clause in re.split(r"[,，。;；!！?\n]", current))


def check_goal(current: str, text: str) -> str | None:
    reason = _refusal(current)
    if reason:
        return reason
    if not _GOAL.search(current) or not text.strip() or _NEGATED.search(current):
        return "goal_not_established"
    return check_fidelity(current, text)


def check_law(
    utterances: list[str],
    sources: list[str],
    text: str,
    current_rules: Sequence[str],
    replaces: str | None,
) -> str | None:
    current = utterances[-1]
    def compact(s):
        return "".join(s.split())

    if not any(compact(s) in compact(current) for s in sources):
        return "stale_user_source"
    messages = list(dict.fromkeys(
        next(u for u in reversed(utterances) if compact(s) in compact(u)) for s in sources))
    for message in messages:
        reason = _refusal(message)
        if reason:
            return reason
    if temporary(text):
        return "request_only"
    if _PERSONAL.search(text):
        return "personal_review_required"
    change = bool(_CHANGE.search(current))
    if not (_PROJECT.search(current) or _DURABLE.search(current) or
            len(messages) >= 2 or (replaces and change)):
        return "persistence_not_established"
    if replaces and replaces not in current_rules:
        return "stale_law"
    if change and current_rules:
        if _NEGATED.search(current):
            return "correction_not_authorized"
        if not replaces:
            return "replacement_target_required"
        if _target(current, current_rules) != current_rules.index(replaces):
            return "ambiguous_law_target"
    elif replaces:
        return "correction_not_authorized"
    return check_fidelity(current, text, prior=replaces, history=[u for u in messages if u != current])


def check_proposal(current: str, scope: str) -> str | None:
    """Draft only. The private confirmation surface is the final authority."""
    if temporary(current):
        return "request_only"
    if disputed(current):
        return "authorization_unclear"
    if scope == "project" and _PERSONAL.search(current):
        return "personal_review_required"
    if scope == "user" and _PROJECT.search(current) and not _PERSONAL.search(current):
        return "project_only"
    return None


def owner_authorized(state, proposal_id: str, decision: str) -> bool:
    """Model-invoked changes require a current, directed owner instruction."""
    if "_user_utterances" not in state.hook_state:
        # Direct host calls (local settings / CLI), outside an agent loop.
        return True
    if state.node_type != "_orchestrator":
        return False
    said = state.hook_state.get("_user_utterances") or []
    if not said:
        return False
    action = (
        "批准|通过|同意|接受|approve|accept"
        if decision == "accepted"
        else "拒绝|驳回|丢弃|reject|decline"
    )
    # An approval-looking example embedded in a longer message is not consent.
    return bool(
        re.fullmatch(
            rf"(?:请|please )?(?:{action})\s*(?:建议|提案)?\s*{re.escape(proposal_id)}[。.!！]?",
            said[-1].strip(),
            re.I,
        )
    )
