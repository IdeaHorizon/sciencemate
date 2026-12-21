"""Lossless row and decision boundaries for the model-facing receipt view."""

from __future__ import annotations

import json

from .llm import utf8_text
from .tool_registry import HandoffView, RecordView, get_tool


def encode(value):
    return utf8_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def size(text):
    return len(text.encode("utf-8"))


def policy_for(name):
    return getattr(get_tool(name), "result_view", None) if name else None


def field_value(payload, field):
    """Preserve literal field names. Accept JSON pointers for nested data."""
    if isinstance(payload, dict) and field in payload:
        return payload[field]
    if field.startswith("/"):
        value = payload
        for segment in field[1:].split("/"):
            key = segment.replace("~1", "/").replace("~0", "~")
            if isinstance(value, dict) and key in value:
                value = value[key]
            elif (
                isinstance(value, list)
                and key.isascii()
                and key.isdecimal()
                and str(int(key)) == key
                and int(key) < len(value)
            ):
                value = value[int(key)]
            else:
                break
        else:
            return value
    raise ValueError("The referenced tool result does not have this field")


def _put_if_fits(response, key, value, budget):
    if size(encode({**response, key: value})) <= budget:
        response[key] = value
        return True
    return False


def record_view(payload, policy, reference, budget, *, start=0, historical=False):
    records = payload.get(policy.field)
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        raise ValueError("The receipt does not contain records")
    if not 0 <= start <= len(records):
        raise ValueError("Record offset outside this receipt")
    page = dict(
        result_ref=reference,
        field=policy.field,
        record_offset=start,
        total_records=len(records),
        next_record_offset=None,
        columns=["index", *policy.columns],
        rows=[],
    )
    response = {"status": payload.get("status", "success"), "record_page": page}
    if historical:
        response.update(historical=True, result_ref=reference)
    if payload.get("content_is_untrusted_data"):
        response["content_is_untrusted_data"] = True
    # Reserve the exact locator for the next row, even at the minimum budget.
    pointer = f"/{policy.field.replace('~', '~0').replace('/', '~1')}/{start}"
    overflow = size(encode({"oversized_field": pointer}))
    if size(encode(response)) + overflow > budget:
        response.pop("result_ref", None)
    if size(encode(response)) + overflow > budget:
        raise ValueError("Record locator exceeds the tool budget")
    metadata = {}
    if type(payload.get("next_offset")) is int:
        metadata["source_next_offset"] = payload["next_offset"]
    for key in policy.metadata:
        try:
            value = field_value(payload, key)
        except ValueError:
            continue
        if value is not None:
            metadata[key.rsplit("/", 1)[-1]] = value
    # Keep producer coordinates separate from positions in this immutable receipt.
    for key, value in metadata.items():
        if size(encode(value)) <= budget // 8:
            _put_if_fits(response, key, value, budget - overflow)
    for index in range(start, len(records)):
        row = [index, *(records[index].get(col) for col in policy.columns)]
        page["rows"].append(row)
        page["next_record_offset"] = index + 1 if index + 1 < len(records) else None
        if size(encode(response)) <= budget:
            continue
        page["rows"].pop()
        if page["rows"]:
            page["next_record_offset"] = index
        else:
            # An oversized row remains individually addressable. Don't count an
            # index or a clipped title as a delivered record.
            page["oversized_field"] = pointer
        break
    return response


def read_records(view, reference, start, budget):
    receipt = view.read_receipt(reference)
    policy = policy_for(receipt["key"].partition("|")[0])
    if not isinstance(policy, RecordView):
        raise ValueError("This tool has no record view")
    payload = json.loads(receipt["content"])
    if not isinstance(payload, dict):
        raise ValueError("Invalid record receipt")
    return record_view(payload, policy, reference, budget, start=start, historical=True)


def handoff_view(payload, policy: HandoffView, reference, budget):
    """Take a complete handoff from the batch allowance before optional prose."""
    result = {"result_ref": reference, "truncated": True}
    for key in ("status", "outcome", "do_not_resubmit", "content_is_untrusted_data"):
        if key in payload and size(encode(payload[key])) <= 64:
            result[key] = payload[key]
    if payload.get("paused_jobs"):
        result.update(outcome="unknown", do_not_resubmit=True)
    fields = {k: payload[k] for k in policy.fields if k in payload and k not in result}
    if size(encode({**result, **fields})) <= budget:
        return {**result, **fields}

    # Never put a partial decision under a key that promises the whole object.
    # Leaf previews use the same locators as read_tool_result(field=...).
    result["incomplete_handoff"] = True
    missing = list(fields)
    if not _put_if_fits(result, "read_fields", missing, budget):
        # Tiny windows may not even hold all field names. The full receipt
        # can still be opened without a field selector.
        result["read_full_receipt"] = True
    for key, value in fields.items():
        candidate = {**result, key: value}
        if "read_fields" in candidate:
            candidate["read_fields"] = [k for k in missing if k != key]
        if size(encode(candidate)) <= budget:
            result = candidate
            missing = [k for k in missing if k != key]
    preview = {}
    for path in policy.priority_paths:
        if path.split("/")[1] not in missing:
            continue
        try:
            value = field_value(payload, path)
        except ValueError:
            continue
        if _put_if_fits(result, "decision_preview", {**preview, path: value}, budget):
            preview[path] = value
    return result


def acknowledge_result(view, message, result):
    """Return a content-free manifest and commit only verifiable, complete rows."""
    name = message.name
    policy = policy_for(name)
    entry = view.entries.get(message.tool_call_id) or {}
    reference = entry.get("result_ref")
    info = {
        "tool_call_id": message.tool_call_id,
        "name": name,
        "visible_bytes": size(message.content),
    }
    if isinstance(policy, HandoffView):
        info.update(
            handoff_fields=[k for k in policy.fields if k in result],
            incomplete_handoff=result.get("incomplete_handoff", False),
        )
    page = result.get("record_page")
    if name == "read_tool_result" and result.get("historical") and isinstance(page, dict):
        reference = page.get("result_ref")
    if not reference:
        return None
    if isinstance(policy, RecordView) or (name == "read_tool_result" and isinstance(page, dict)):
        # Derive identities from the verified producer receipt, never from a
        # model-supplied ID or from text altered by a final projection hook.
        try:
            receipt = view.read_receipt(reference)
            producer = receipt["key"].partition("|")[0]
            policy = policy_for(producer)
            if not isinstance(policy, RecordView):
                return None
            records = json.loads(receipt["content"])[policy.field]
        except (ValueError, TypeError, KeyError):
            return None
        if not isinstance(records, list):
            return None
        if isinstance(page, dict):
            if (
                page.get("result_ref") != reference
                or page.get("field") != policy.field
                or page.get("columns") != ["index", *policy.columns]
                or not isinstance(page.get("rows"), list)
            ):
                return None
            indexes = []
            for row in page["rows"]:
                if not isinstance(row, list) or not row or type(row[0]) is not int:
                    continue
                index = row[0]
                if (
                    0 <= index < len(records)
                    and isinstance(records[index], dict)
                    and row[1:] == [records[index].get(col) for col in policy.columns]
                ):
                    indexes.append(index)
        elif result.get(policy.field) == records:
            indexes = list(range(len(records)))
        else:
            return None
        if policy.seen_key and policy.identity:
            seen = set(view.state.hook_state.get(policy.seen_key, ()))
            seen.update(
                policy.identity(records[i]) for i in indexes if isinstance(records[i], dict)
            )
            view.state.hook_state[policy.seen_key] = sorted(seen)
        info.update(record_indexes=indexes, total_records=len(records), field=policy.field)
    else:
        page = result.get("result_page")
        if name == "read_tool_result" and result.get("historical"):
            page = result
        if isinstance(page, dict) and isinstance(page.get("content"), str):
            reference = page.get("result_ref")
            info.update(
                field=page.get("field"),
                offset=page.get("offset"),
                visible_chars=len(page["content"]),
                total_chars=page.get("total_chars"),
            )
        elif not isinstance(policy, HandoffView):
            return None
    return dict(info, result_ref=reference)
