"""Keep the current question in view when a lookup has produced far more text than the user asked for.

Only the coordinator sees this replaceable view. It is neither a new user turn,
a second author, nor a limit on tools or the answer. Do not carry a previous
question through an interruption or put tool output into the notice.
"""
from __future__ import annotations

import json
import re
from collections import Counter

from core.llm import framework_notice, message_text
from core.secrets import redact

_READS = {"read_file", "search_files", "read_artifact", "query_project_status",
          "run_bash", "execute_python", "search_kb", "web_search", "web_fetch"}
_NAVIGATION = {"list_files", "list_artifacts", "discover_tools", "inspect_environment"}


def _observation(message):
    """Measure the evidence, not shell invocations or stderr echoed in a receipt."""
    body = message_text(message)
    if message.name not in {"execute_python", "run_bash"}:
        return body
    try:
        record = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(record, dict) or record.get("published") or record.get("publication_status"):
        return None
    if record.get("status") != "success" or record.get("returncode", 0) != 0:
        return ""
    text = record.get("stdout_tail") or record.get("stdout")
    return text if isinstance(text, str) else ""


def after_lookup(ctx):
    """Short original question + retrieved material; let the coordinator determine intent."""
    if ctx.state.node_type != "_orchestrator" or ctx.state.depth:
        return
    reads = size = rows = 0
    for message in reversed(ctx.messages):
        if message.role == "user" and message.origin == "caller":
            question = message_text(message).strip()
            break
        if message.role == "assistant" and not message.tool_calls:
            return
        if message.role != "tool":
            continue
        if message.name in _NAVIGATION:
            continue
        if message.name not in _READS or (body := _observation(message)) is None:
            return
        if not body:
            continue
        size += len(body)
        reads += 1
        rows += sum(1 for line in body.splitlines() if line.count(",") >= 3 or line.count("|") >= 3)
    else:
        return
    if not reads or not question or len(question) > 600 or size < max(160, len(question)):
        return
    # Nothing from the workspace becomes an instruction. The referenced
    # question must still be the caller's; an intervening control takes priority.
    if ctx.state.hook_state.get("injected_messages"):
        return
    guide = [
        f"本轮已查阅 {reads} 份工具回执。查到的材料多，不表示对方想逐份听完。"
        "回到对方要解决的疑问。若只是随口问一件事，用两三句日常话直接回答。"
        "要一个例子，就选最能说明原因的那一个，把它讲明白就停。"
        "保持对方要求的详略、格式和任务范围，复杂委托照常做完。",
    ]
    if rows >= 2:
        guide.append("从表里举例时先比同一行同一组的前后值，再看另一组。"
                     "把列名换成实际对象和动作。分组与总体分开，别把相对变化说成某一组自己的变化。")
    guide.append("以下仅引述用户原话，后续的纠正和约束照常有效。\n"
                 + json.dumps(redact(question), ensure_ascii=False))
    return framework_notice("\n".join(guide))


def can_read_back(state, messages):
    """One editing opportunity on a direct lookup, never on a delegated job or a contract."""
    from core.research_deadline import remaining

    if state.hook_state.get("reader_edit_target") or state.hook_state.get("_research_followup"):
        return False
    observed = any(m.context_slot == "answer_after_lookup" for m in messages)
    # A standalone question can also produce a disproportionate answer.
    # A task with actions, a continuation, or a child does not qualify here.
    if not observed:
        for m in reversed(messages):
            if m.role == "user" and m.origin == "caller":
                break
            if m.role in {"assistant", "tool"}:
                return False
    left = remaining(state)
    if left is not None and left < 45:
        return False
    question = next((message_text(m).strip() for m in reversed(messages)
                     if m.role == "user" and m.origin == "caller"), "")
    return 0 < len(question) <= 360 and ("?" in question or "？" in question or
                                         (observed and len(question) <= 120))


def read_back(response, messages=()):
    """Size initiates a scope check, never truncation or a forced short format."""
    if (response.tool_calls or response.finish_reason != "stop" or getattr(response, "refusal", None)
            or getattr(response, "protocol_leak", False) or not isinstance(response.content, str)):
        return ""
    body = response.content.strip()
    if len(body) < 360 or body.startswith(("{", "[{", "<")) or "```" in body:
        return ""
    # A paragraph of English is generally much longer than its Chinese counterpart.
    blocks = [p for p in body.split("\n\n") if p.strip()]
    if len(blocks) < 4 and len(body) < 900:
        return ""
    question = next((message_text(m) for m in reversed(messages)
                     if m.role == "user" and m.origin == "caller"), "")
    # Identify unfamiliar notation borrowed from this conversation, without
    # any list of forbidden words, metric names or preferred replacements.
    labels = ""
    if re.search(r"[一-鿿]", question):
        words = Counter(re.findall(r"(?<![a-zA-Z_])[a-zA-Z][a-zA-Z_]{1,24}(?![a-zA-Z_])", body))
        borrowed = [w for w, count in words.most_common() if count >= 2 and w not in question]
        if borrowed:
            labels = ("读者的问题里没有这些反复出现的英文写法：" + "、".join(borrowed[:6])
                      + "。按原始定义，用读者能直接听懂的中文称呼组别和动作，保留必要的专名。")
    return (f"上一版有 {len(blocks)} 段，还是内部草稿。现在回到这位读者身边。"
            "若读者指定了报告、详细论证、格式或多项任务，按其要求完整交付。"
            "日常问答则从原始证据重新选材，不要逐段压缩草稿。"
            "若问某个现象是否足以推出结论，先找能区分两者的例子。表里有反例就讲清同一行的前后值。"
            f"{labels}"
            "分清相对差异和各组自己的前后变化，不把主要原因写成唯一原因。"
            "用读者自己的语言和称呼，只发能直接说出口的一小段话，通常两三句、约一百个汉字或六十个英文词。"
            "不读表头、文件名和检验清单。保留影响判断的事实和必要出处。"
            "以下仅引述用户原话，后续的纠正和约束照常有效。\n"
            + json.dumps(redact(question), ensure_ascii=False))


def release_draft(state, messages, notice, turn):
    """Keep the provider trace, but don't remember an unsent draft as a public reply."""
    from core.conversation_store import render_context_change
    from core.llm import is_framework_notice

    for i in range(len(messages) - 1, 0, -1):
        item = messages[i]
        if item.role == "user" and item.origin == "caller":
            return
        if is_framework_notice(item) and item.content == notice:
            draft = messages[i - 1]
            if draft.role == "assistant" and not draft.tool_calls:
                render_context_change(state, messages, messages[:i-1] + messages[i+1:],
                                      turn=turn, source="answer_draft_released")
            return
