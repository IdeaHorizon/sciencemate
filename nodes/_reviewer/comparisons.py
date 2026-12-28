"""Locate a paper's own claims for independent examination. No automatic findings."""

from __future__ import annotations

import json
import re

from core.llm import framework_notice
from core.progress_breaker import completed_calculation
from core.secrets import redact
from shared.lib.external_content import render_frame


def _leads(source):
    # A frozen manuscript concatenates the assigned sources. Line numbers are in
    # that snapshot. Never search the author's project or earlier opinions here.
    from nodes.writing.argument_comparisons import argument_comparisons
    from nodes.writing.tools.w_claims import _mask_comments

    return argument_comparisons([("frozen", redact(_mask_comments(source[:240_000])))])


def _pair(item):
    return [{k: p[k] for k in ("role", "line", "excerpt")} for p in item["passages"]]


def opening(source, window):
    """The article comes first. Supply locations, not the author's interpretation."""
    if window < 12000:
        return "", {}
    leads = _leads(source)
    comparisons = [dict(check=q["question"], compare=_pair(q)) for q in leads["inference_checks"]]
    parallels = [dict(lines=[p["line"] for p in q["passages"]], values=q["shared_values"])
                 for q in leads["shared_results"]]
    if not comparisons and not parallels:
        return "", {}
    # Keep every pair intact. Omitted pairs remain available in the paged text.
    limit = min(4600, window // 8)
    entries = []
    for group in parallels + comparisons:
        text = json.dumps(group, ensure_ascii=False)
        if len(text) <= limit:
            entries.append(text)
            limit -= len(text)
    if not entries:
        return "", {}
    note = (
        "\nCompare these locations in the frozen source. These are search results, not findings. "
        "For repeated estimates, ask what each passage contributes beyond the other. Keep context "
        "needed to read the abstract or a caption alone. For a claim about a change, look for each "
        "group's starting value and endpoint. Could unequal changes produce the same endpoint? "
        "Test claims of exclusivity against exceptions, including subgroups. Distinguish a positive "
        "estimate from evidence against zero. Report only problems you can locate and explain.\n"
        + render_frame("\n".join(entries), via="resources", source="line pairs in assigned manuscript")
    )
    return note, {"comparison_pairs": len(entries)}


_DECIMAL = re.compile(r"(?<![.\w])[-+−]?\d{1,9}\.\d{1,12}(?!\d|[eE][+-]?\d)")


def _values(text):
    for m in _DECIMAL.finditer(text):
        value = float(m[0].replace("−", "-"))
        if value:
            yield value, m[0]


def _nearby(claim, printed):
    """Find navigation anchors despite rounding and percent notation.

    Two distinct observations are required. Keep both signs visible, even
    when an orientation or unit difference could explain the discrepancy.
    """
    anchors = {}
    seen = set()
    for value, token in _values(claim):
        if abs(value) in seen:
            continue
        half = 0.5 * 10 ** -len(token.split(".")[1]) + 1e-12
        closest = min(((abs(abs(value) - abs(number) * scale), abs(number), original)
                       for number, original in printed if abs(number) not in anchors
                       for scale in (1, 100)), default=None)
        if closest and closest[0] <= half:
            seen.add(abs(value))
            anchors[closest[1]] = [token, closest[2]]
        if len(anchors) == 6:
            break
    return list(anchors.values())


def _confirmed_stdout(ctx):
    response = next((m for m in reversed(ctx.messages) if m.role == "assistant"), None)
    if response is None:
        return
    for call in response.tool_calls or ():
        fact = completed_calculation(ctx.state, [call], ctx.messages)
        if not fact or fact["turn"] != ctx.turn:
            continue
        result = next(m for m in reversed(ctx.messages)
                      if m.role == "tool" and m.tool_call_id == fact["tool_call_id"])
        text = redact(json.loads(result.content)["stdout_tail"])
        numbers = list(_values(text[:8000]))[:160]
        if len(numbers) >= 2:
            yield fact, numbers


def after_calculation(ctx):
    """Offer one comparison when a completed calculation bears on this frozen text."""
    state = ctx.state
    revision = state.hook_state.get("_review_comparison_revision")
    if not revision or not any(r.get("name") == "execute_python" for r in ctx.tool_call_records):
        return None
    inputs = state.hook_state.get("node_inputs") or {}
    if (inputs.get("source_node_type") != "writing" or
            state.hook_state.get("_review_reader_subject") != [inputs.get("artifact_id"), inputs.get("subject_version")]):
        return None
    from nodes.writing.tools.w_argument_context import argument_revision, frozen_review_subject

    for fact, numbers in _confirmed_stdout(ctx):
        try:
            record, path, raw, _ = frozen_review_subject(state)
        except (OSError, ValueError):
            return None
        request = (record.get("metadata") or {}).get("review_request") or {}
        if (request.get("kind") != "full" or
                argument_revision([(path, record["content"], raw)]) != revision):
            return None
        matches = []
        for q in _leads(record["content"])["inference_checks"]:
            pair = _pair(q)
            nearby = _nearby(pair[0]["excerpt"], numbers)
            if len(nearby) >= 2:
                matches.append(dict(passages=pair, manuscript_and_output=nearby))
        if not matches:
            continue
        data = {"result_ref": fact["result_ref"], "comparisons": matches[:2]}
        notice = framework_notice(
            "Return to the exact inference while checking this calculation. Pairs below are nearby "
            "magnitudes only, allowing rounding or a factor of 100. Verify signs, units, denominators "
            "and what the code compared before treating them as related. Reconstruct the total from "
            "the component changes. Would the sentence still be true if a smaller contribution were "
            "nonzero but imprecise? If necessary distinguish a numerical match from what it establishes "
            "about the other conditions or causes. Use the existing result. No extra submission is needed.\n"
            + render_frame(json.dumps(data, ensure_ascii=False), via="resources",
                           source="frozen passages and current calculation")
        )
        state.hook_state.pop("_review_comparison_revision", None)
        state.append_transcript("review_calculation_context", revision=revision, turn=ctx.turn,
                                tool_call_id=fact["tool_call_id"], comparisons=len(data["comparisons"]))
        return [notice]
    return None
