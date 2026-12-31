"""Budgeted model views of receipts that remain intact in the run log."""

from __future__ import annotations

import json
from dataclasses import replace

from .context_lifecycle import target_tokens
from .context_view import RESULT_SLOT, TOMBSTONE_PREFIX, _compactor_for, get
from .llm import is_primary_input
from .structured_results import (
    encode as _encode,
)
from .structured_results import (
    handoff_view,
    policy_for,
    read_records,
    record_view,
)
from .structured_results import (
    size as _size,
)
from .tool_registry import HandoffView, RecordView

MAX_PAGE_BYTES = 256 * 1024
# Diagnostics are navigation, not primary evidence. The full log remains addressable.
LOG_PREVIEW_BYTES = 16 * 1024
# A minimum tool message still needs space for its receipt and pagination fields.
MIN_PAGE_BYTES = 512
_CONTENT_FIELDS = (
    "content", "stdout_tail", "text", "report", "error",
    "matches", "manuscript", "targets", "evidence", "items", "results", "records", "artifact",
)


def page_result(payload, text, reference, budget, *, historical=False, compactor=None):
    """Start with the useful field and provide an exact cursor into its receipt."""
    # A page of a receipt keeps that receipt's coordinates. Paging a page would
    # otherwise create a new object and make it impossible to finish the original.
    from .manual_receipts import tool_facts

    facts = tool_facts(payload)
    clean = text if facts is payload else json.dumps(facts, ensure_ascii=False)
    payload = facts
    historical = historical and payload.get("historical") is True
    if historical:
        reference = payload.get("result_ref")
        field = payload.get("field")
        offset = payload.get("offset", 0)
        total = payload.get("total_chars", len(payload["content"]))
        body = payload["content"]
    else:
        field = next((key for key in _CONTENT_FIELDS
                      if isinstance(payload.get(key), (str, list, dict)) and payload[key]), None)
        body = payload[field] if field else text
        if not isinstance(body, str):
            body = json.dumps(body, ensure_ascii=False)
        offset, total = 0, len(body)
        if not field and clean is not text:
            # For raw JSON the next offset must address the archived bytes,
            # not the re-encoded view. Only offer their exact common prefix.
            from os.path import commonprefix

            body = commonprefix((text, clean))
    summary = {key: value for key in (
        "status", "outcome", "do_not_resubmit", "content_is_untrusted_data", "path", "sha256",
        "artifact_id", "version", "child_run_id", "error_code",
    ) if isinstance(value := payload.get(key), (str, int, bool)) and _size(str(value)) <= 200}
    if payload.get("paused_jobs"):
        summary.update(outcome="unknown", do_not_resubmit=True)
    status = {key: summary[key] for key in ("status", "outcome", "do_not_resubmit")
              if key in summary and _size(str(summary[key])) <= 40}
    page = {
        "result_ref": reference,
        "field": field,
        "offset": offset,
        "total_chars": total,
        "truncated": True,
        "next_offset": offset,
        "content": "",
    }
    if not reference:
        return _encode({**status, "truncated": True,
                        "note": "The complete result could not be archived."})
    response = {**summary, "result_page": page}
    if historical and type(payload.get("source_next_offset")) is int:
        response["source_next_offset"] = payload["source_next_offset"]
    elif not historical and type(payload.get("next_offset")) is int:
        response["source_next_offset"] = payload["next_offset"]
    if _size(_encode(response)) > budget - 6:
        response = {**status, "result_page": page}
    if _size(_encode(response)) > budget - 6:
        return _encode({**status, "result_ref": reference, "truncated": True,
                        "note": "Choose a shorter field locator to continue this receipt."})
    if compactor is not None:
        # Owners already declare the decision facts for their receipts. Carry
        # those through the bounded view while reserving space for evidence.
        try:
            compacted = compactor(clean)
            # Older declarations can prefix a human-readable heading.
            decision = json.loads(compacted if compacted.lstrip().startswith("{")
                                  else compacted.partition("\n")[2])
        except (TypeError, ValueError, AttributeError, KeyError):
            decision = None
        if isinstance(decision, dict):
            for key, value in sorted(
                decision.items(), key=lambda item: isinstance(item[1], (dict, list))
            ):
                if key not in response and (key != field or value != payload.get(field)):
                    candidate = {**response, key: value}
                    if _size(_encode(candidate)) <= budget - 96:
                        response = candidate
    start, end = 0, min(len(body), budget)
    while start < end:
        middle = (start + end + 1) // 2
        page["content"] = body[:middle]
        page["next_offset"] = offset + middle if offset + middle < total else None
        if _size(_encode(response)) <= budget:
            start = middle
        else:
            end = middle - 1
    page["content"] = body[:start]
    page["next_offset"] = offset + start if offset + start < total else None
    if historical and page["next_offset"] is not None:
        response.pop("source_next_offset", None)
    page["truncated"] = page["next_offset"] is not None
    return _encode(response)


def page_byte_limit(harness, state):
    """Allow 16 KiB per 64k context, up to 256 KiB on a million-token model."""
    from .summarizer import effective_context_window

    window = effective_context_window(harness, state)
    if window >= 1_000_000:
        return MAX_PAGE_BYTES
    return max(MIN_PAGE_BYTES, window * 256 // 1000)


def _fits(text, byte_limit, token_limit):
    from .summarizer import estimate_text_tokens

    size = _size(text)
    return size <= byte_limit and (size <= token_limit or estimate_text_tokens(text) <= token_limit)


def project_tool_results(harness, state, messages, *, output_tokens, usage=None):
    """Share a single tool page budget across the results of an assistant turn."""
    from .tool_call_cache import is_cacheable

    view = get(state)
    if view is None:
        if usage is not None:
            usage.include(messages)
        return messages
    view.adopt(messages, replayable_of=is_cacheable)
    counts = {}
    batch = -1
    batches = {}
    for index, message in enumerate(messages):
        if message.role == "assistant":
            batch = index
        elif message.role == "tool" and not is_primary_input(message):
            counts[batch] = counts.get(batch, 0) + 1
            batches[index] = batch
    # Measure fixed inputs once. Only the *rendered* pages contribute to the
    # remaining budget and display counts, never the original oversized bodies.
    from .summarizer import estimate_tokens

    fixed_messages = [m for i, m in enumerate(messages) if i not in batches]
    if usage is not None:
        usage.include(fixed_messages)
    if not batches:
        return messages

    target = target_tokens(harness, state, output_tokens)
    fixed = usage.total if usage is not None else estimate_tokens(fixed_messages)
    available = max(0, min(target // 4, target - fixed))
    byte_limit = page_byte_limit(harness, state)
    updated = messages
    for index, batch in batches.items():
        message = messages[index]
        body = message.content
        if not isinstance(body, str) or body.startswith(TOMBSTONE_PREFIX):
            continue
        share = max(MIN_PAGE_BYTES, available // counts[batch])
        budget = max(MIN_PAGE_BYTES, byte_limit // counts[batch])
        policy = policy_for(message.name)
        structured_budget = min(budget, share)
        if _size(body) <= min(structured_budget, LOG_PREVIEW_BYTES):
            continue
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if policy is not None or "record_page" in payload:
            budget = structured_budget
        elif "stdout_tail" in payload or "stderr_tail" in payload:
            budget = min(budget, LOG_PREVIEW_BYTES)
        if _fits(body, budget, share):
            continue
        slot = message.context_slot or ""
        if slot.startswith(RESULT_SLOT):
            entry = view.entries.get(message.tool_call_id) or {}
            page_receipt = view.page_receipt(message, entry.get("key", ""))
            reference = None
            if page_receipt:
                reference, archived = page_receipt
                body = archived["content"]
                try:
                    payload = json.loads(body)
                except ValueError:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
        else:
            reference = view.archive_tool_message(message)
        historical = message.name == "read_tool_result" and payload.get("historical") is True
        structured = None
        # Structured decisions and records are indivisible. Bound their JSON
        # by the token allowance even with the fallback byte estimator.
        if reference and isinstance(policy, HandoffView):
            structured = handoff_view(payload, policy, reference, structured_budget)
        elif (reference and isinstance(policy, RecordView) and payload.get("status") == "success"
              and isinstance(payload.get(policy.field), list)):
            try:
                structured = record_view(payload, policy, reference, structured_budget)
            except ValueError:
                pass  # Nonconforming receipts retain the ordinary text reader.
        elif historical and isinstance(payload.get("record_page"), dict):
            page = payload["record_page"]
            try:
                structured = read_records(
                    view, page["result_ref"], page["record_offset"], structured_budget
                )
            except (ValueError, KeyError):
                structured = {"status": "error", "error": "Cannot recover this record page"}
        if structured is not None:
            presented = _encode(structured)
        else:
            compactor = _compactor_for(message.name or "")
            presented = page_result(payload, body, reference, budget,
                                    historical=historical, compactor=compactor)
            if not _fits(presented, budget, share):
                presented = page_result(payload, body, reference, min(budget, share),
                                        historical=historical, compactor=compactor)
        if updated is messages:
            updated = list(messages)
        updated[index] = replace(message, content=presented,
                                 context_slot=RESULT_SLOT + reference if reference else None)
    if usage is not None:
        usage.include(updated[i] for i in batches)
    return updated
