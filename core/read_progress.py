"""Coverage of evidence acknowledged by successful model requests."""

from __future__ import annotations

import hashlib
import json

from .context_view import RESULT_SLOT, canonical_key, get
from .llm import is_primary_input
from .tool_call_cache import is_cacheable

_STATE = "read_progress"
# A model gets a corrective turn and an opportunity to choose a new read or act.
MAX_UNCHANGED_BATCHES = 3
_COMPUTE = {"execute_python", "safe_execute_python", "execute_preprocessing_python"}


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False,
                                     default=str).encode()).hexdigest()


def _observations(result):
    sources = result.get("_source_observations")
    if not isinstance(sources, list):
        return
    for source in sources:
        if (isinstance(source, dict) and source.get("path") and source.get("sha256")
                and source.get("role") != "working_memory"):
            unit = source.get("position_unit", "characters")
            start = source.get("offset", 0)
            size = source.get("read_lines" if unit == "numbered_lines" else "read_chars")
            if type(start) is int and type(size) is int and start >= 0 and size > 0:
                yield _key("source", source["path"], source["sha256"], unit), start, start + size


def _spans(name, result, query_key):
    rows = result.get("record_page")
    if isinstance(rows, dict) and isinstance(rows.get("rows"), list):
        for row in rows["rows"]:
            if isinstance(row, list) and row and type(row[0]) is int:
                yield _key("records", rows.get("result_ref"), rows.get("field")), row[0], row[0] + 1
        return
    page = result.get("result_page")
    if page is None and name == "read_tool_result" and result.get("historical") is True:
        page = result
    if isinstance(page, dict) and (reference := page.get("result_ref")):
        content, offset = page.get("content"), page.get("offset", 0)
        if isinstance(content, str) and type(offset) is int and content:
            yield _key("receipt", reference, page.get("field")), offset, offset + len(content)
        return

    observations = list(_observations(result))
    if observations:
        yield from observations
    elif isinstance(result.get("matches"), list) and result["matches"]:
        for match in result["matches"]:
            yield _key("match", result.get("root"), match), 0, 1
    elif name in _COMPUTE:
        yield _key("calculation", result.get("returncode"), result.get("stdout_tail"),
                   result.get("stderr_tail"), result.get("status")), 0, 1
    else:
        # An opaque result does not establish equality across tool queries.
        yield _key(name, query_key, result), 0, 1


def _observation_key(name, result, query_key):
    return _key("observation", sorted(_spans(name, result, query_key)))


def _visible_source_spans(view, name, result):
    page = result.get("result_page")
    if page is None and name == "read_tool_result" and result.get("historical") is True:
        page = result
    if not isinstance(page, dict) or page.get("field") != "content":
        return
    reference, excerpt = page.get("result_ref"), page.get("content")
    if not isinstance(reference, str) or not isinstance(excerpt, str) or not excerpt:
        return
    try:
        original = json.loads(view.read_receipt(reference)["content"])
    except (KeyError, ValueError):
        return
    if not isinstance(original, dict) or not isinstance(text := original.get("content"), str):
        return
    offset = page.get("offset", 0)
    if type(offset) is not int or offset < 0 or text[offset:offset + len(excerpt)] != excerpt:
        return
    sources = original.get("_source_observations")
    if not isinstance(sources, list):
        return
    for source in sources:
        if not isinstance(source, dict) or source.get("content_path") != "content":
            continue
        unit = source.get("position_unit", "characters")
        start, end = offset, offset + len(excerpt)
        if unit == "numbered_lines":
            start = text.count("\n", 0, offset)
            if offset and text[offset - 1] != "\n":
                start += 1
            end = text.count("\n", 0, end)
            if offset + len(excerpt) == len(text) and text and not text.endswith("\n"):
                end += 1
            if original.get("partial_line") and offset + len(excerpt) == len(text):
                end -= 1
        location = source.get("offset", 0)
        if start < end and type(location) is int and source.get("path") and source.get("sha256"):
            yield (_key("source", source["path"], source["sha256"], unit),
                   location + start, location + end)


def _covered(coverage, span):
    key, start, end = span
    return any(left <= start and right >= end for left, right in coverage.get(key, ()))


def next_unread_position(state, reference, field, offset, total, *, unit="receipt"):
    """Return the first undelivered position in the requested unit."""
    coverage = state.hook_state.get(_STATE, {}).get("coverage", {})
    for left, right in coverage.get(_key(unit, reference, field), ()):
        if left <= offset < right:
            return right if total is None or right < total else None
    return offset


def source_gap(state, row):
    """First undelivered interval for these exact bytes in the reader's own unit."""
    unit = row.get("position_unit", "characters")
    end = row.get("total_lines" if unit == "numbered_lines" else "total_chars")
    if type(end) is not int or end <= 0:
        return None
    key = _key("source", row["path"], row["source_sha256"], unit)
    known = state.hook_state.get(_STATE, {}).get("coverage", {}).get(key, ())
    start = 0
    for left, right in known:
        if start < left:
            return [start, min(left, end)]
        start = max(start, right)
        if start >= end:
            return []
    return [start, end]


def source_cursor(state, reference):
    """Report only ranges acknowledged on the wire, even after compaction."""
    pages = state.hook_state.get(_STATE, {}).get("paged_sources", {})
    if reference not in pages:
        return None
    total = pages[reference]
    return {"result_ref": reference, "field": "content", "total_chars": total,
            "next_offset": next_unread_position(state, reference, "content", 0, total)}


def cached_page_hint(state, reference, delivered):
    """A full result in the local cache can be just one page on the wire."""
    hint = source_cursor(state, reference)
    if not hint:
        return None
    visible = any(m.context_slot == RESULT_SLOT + reference for m in delivered or ())
    hint.update(offset=0, already_in_context=False, first_page_visible=visible)
    if hint["next_offset"] is not None:
        hint["note"] = ("只交付了部分内容。用 read_tool_result 传同一 result_ref、"
                        "field=content、offset=next_offset 续读。"
                        "定位指定条目可从 offset=0 用 find。")
    else:
        hint["note"] = ("本次读取范围已分批交付。需要回查时用 read_tool_result 传同一 "
                        "result_ref、field=content 和 find。")
    return hint


def _cover(coverage, span):
    key, start, end = span
    merged = []
    for left, right in sorted([*coverage.get(key, ()), [start, end]]):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(right, merged[-1][1])
        else:
            merged.append([left, right])
    coverage[key] = merged


def acknowledge(state, messages, *, turn=None):
    """Advance coverage only after the provider accepted the actual request."""
    view = get(state)
    if view is None:
        return
    ledger = state.hook_state.setdefault(_STATE, {})
    scope = _key([message.content for message in messages if is_primary_input(message)])
    if ledger.get("scope") != scope:
        ledger["scope"] = scope
        ledger.pop("unchanged_batches", None)
        ledger.pop("last_read_queries", None)
    # Only the latest exchange can add a freshly requested page. Older
    # exchanges, including compaction notices, cannot restart coverage.
    latest = next((i for i in range(len(messages) - 1, -1, -1)
                   if messages[i].role == "assistant"), -1)
    manifests = []
    _record(view, messages[latest + 1:], ledger, manifests=manifests)
    if manifests and turn is not None:
        state.append_transcript("tool_results_delivered", turn=turn, results=manifests)
    # Freeze the accepted view before a tool response mutates the canonical list.
    # Retain only references to messages, never persist a second copy of evidence.
    return tuple(m for m in messages if m.role == "tool")


def _record(view, messages, ledger, *, manifests=None):
    coverage = ledger.setdefault("coverage", {})
    receipts = ledger.setdefault("receipts", {})
    previews = ledger.setdefault("previews", {})
    for message in messages:
        name = message.name
        if message.role != "tool" or not name:
            continue
        try:
            result = json.loads(message.content or "")
        except ValueError:
            continue
        if not isinstance(result, dict) or "repeat_count" in result:
            continue
        if manifests is not None:
            from .structured_results import acknowledge_result
            if manifest := acknowledge_result(view, message, result):
                manifests.append(manifest)
        if name not in _COMPUTE and not is_cacheable(name):
            continue
        entry = view.entries.get(message.tool_call_id) or {}
        for span in _spans(name, result, entry.get("key")):
            _cover(coverage, span)
        for span in _visible_source_spans(view, name, result):
            _cover(coverage, span)
        page = result.get("record_page") or result.get("result_page")
        if page is None and name == "read_tool_result" and result.get("historical") is True:
            page = result
        page = page if isinstance(page, dict) else None
        has_content = page and (page.get("content") or page.get("rows"))
        reference = page.get("result_ref") if page else None
        if (reference and has_content and name != "read_tool_result"
                and message.context_slot == RESULT_SLOT + reference):
            try:
                receipt = view.read_receipt(reference)
                original = json.loads(receipt["content"])
            except (KeyError, ValueError):
                original = None
            if isinstance(original, dict):
                if (name in {"read_file", "read_writing_source"}
                        and page.get("field") == "content"
                        and isinstance(original.get("content"), str)):
                    ledger.setdefault("paged_sources", {})[reference] = len(original["content"])
                # Requesting the whole observation again would deliver the same
                # initial view. Later pages still advance their own coverage.
                previews[_observation_key(name, original, receipt.get("key"))] = True
        if not reference:
            reference = entry.get("result_ref")
        if reference and (not page or has_content):
            receipts[reference] = True


def _covered_queries(ledger, records, workspace_changed, *, include_archived=False):
    coverage = ledger.get("coverage", {})
    receipts = ledger.get("receipts", {})
    previews = ledger.get("previews", {})
    reads = []
    queries = []
    for record in records:
        name, result = record["name"], record["result"]
        if name == "write_scratchpad":
            continue
        if not isinstance(result, dict):
            break
        if name in _COMPUTE:
            if workspace_changed or "stdout_tail" not in result:
                break
        elif not is_cacheable(name):
            break
        if result.get("status") == "pause":
            break
        query_key = canonical_key(name, record.get("args"))
        queries.append(query_key)
        if "repeat_count" in result and result.get("result_ref"):
            visible = (
                result.get("first_page_visible") or result.get("already_in_context") is not False
            )
            reads.append((visible or include_archived) and result["result_ref"] in receipts)
        elif name != "read_tool_result" and _observation_key(name, result, query_key) in previews:
            reads.append(True)
        else:
            spans = list(_spans(name, result, query_key))
            reads.append(bool(spans) and all(_covered(coverage, span) for span in spans))
    else:
        if reads and all(reads):
            return sorted(queries)
    return None


def read_counts(state, records, delivered, *, include_archived=False):
    """Count reads and repeats, including mixed tool batches.

    The default is immediate visibility. A long-running assignment may also
    ask whether a read covers evidence acknowledged before compaction.
    Neither view counts a new page or a new source revision as a repeat.
    """
    ledger = state.hook_state.get(_STATE, {})
    visible = None
    reads = repeats = 0
    for record in records:
        if not is_cacheable(record["name"]):
            continue
        reads += 1
        if not _covered_queries(ledger, [record], False, include_archived=include_archived):
            continue
        if include_archived:
            repeats += 1
            continue
        if not delivered:
            continue
        if visible is None:
            visible = {}
            _record(get(state), delivered, visible)
        repeats += bool(_covered_queries(visible, [record], False))
    return reads, repeats


def unchanged_batch(state, records, *, workspace_changed, delivered):
    """Historical coverage guides pagination. Only currently visible data can indicate a stall."""
    ledger = state.hook_state.setdefault(_STATE, {})
    queries = _covered_queries(ledger, records, workspace_changed)
    if queries and delivered:
        # Resolve expensive source spans only on a candidate duplicate.
        visible = {}
        _record(get(state), delivered, visible)
        if _covered_queries(visible, records, workspace_changed):
            previous = ledger.get("last_read_queries")
            ledger["last_read_queries"] = queries
            if queries == previous and all(r["name"] not in _COMPUTE for r in records):
                return 0  # Exact calls already have their own cache handling.
            ledger["unchanged_batches"] = ledger.get("unchanged_batches", 0) + 1
            return ledger["unchanged_batches"]
    ledger.pop("last_read_queries", None)
    ledger.pop("unchanged_batches", None)
    return 0
