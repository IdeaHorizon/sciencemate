"""Byte-exact excerpts of an already authorized, current chunk.

No disk reads, tools or separate document store. Offsets refer to the UTF-8
chunk text, never to the serialized KB record or a presumed original file.
"""

from __future__ import annotations

import csv
import hashlib
import re

_PREVIEW = 640
_HEADER = 768
_UNITS = re.compile(r"^\s*(?:#+\s*)?(?:units?\b|单位)", re.I)


def _columns(line, delimiter):
    if not line or delimiter not in line:
        return []
    if delimiter == "|":
        return line.strip().strip("|").split("|")
    try:
        return next(csv.reader([line], delimiter=delimiter, strict=True), [])
    except csv.Error:
        return []


def _header(raw, start, line_number):
    """Walk a contiguous table, without treating an arbitrary previous title as a header."""

    def line(at):
        end = raw.find(b"\n", at, at + _HEADER + 1)
        if end < 0 and len(raw) - at > _HEADER:
            return ""
        return raw[at : end if end >= 0 else None].decode().rstrip("\r")

    current = line(start)
    delimiter = next((d for d in ("\t", "|", ",") if d in current), None)
    if not delimiter:
        return {}
    width = len(_columns(current, delimiter))
    if width < 2:
        return {}
    before, first, following = "", current, ""
    # Bound pathological long/ragged tables. Don't guess a header when the
    # beginning, a cell or a quoted field cannot be recovered intact.
    for _ in range(65536):
        if start == 0:
            break
        start = raw.rfind(b"\n", 0, start - 1) + 1
        before = line(start)
        cells = _columns(before, delimiter)
        if len(cells) != width:
            break
        following, first = first, before
        line_number -= 1
        before = ""
        if delimiter == "|" and all(re.fullmatch(r"\s*:?-+:?\s*", value) for value in cells):
            if start == 0:
                return {}
            top = raw.rfind(b"\n", 0, start - 1) + 1
            heading = line(top)
            before = line(raw.rfind(b"\n", 0, top - 1) + 1) if top else ""
            if len(_columns(heading, delimiter)) != width:
                return {}
            first = heading
            line_number -= 1
            break
    else:
        return {}
    if not any(c.isalpha() for c in first):
        return {}
    context = {"first_line": line_number, "first_row": first}
    # A mixed text/numeric first row might itself be data. Preserve it as
    # source context, never infer a schema, convert units or label a verdict.
    if _UNITS.match(before):
        context["units_before"] = before
    if _UNITS.match(following):
        context["units_after"] = following
    elif following and not any(char.isdigit() for char in following):
        # Some tables put bare units on their own row without a "units" label.
        # Keep the actual adjacent text without assuming that it denotes units.
        context["adjacent_row"] = following
    return context


def _reference(record, digest, offset, limit):
    return {
        "entity": "chunks",
        "kb_id": record["id"],
        "revision": record.get("revision") or 0,
        "text_sha256": digest,
        "text_offset": offset,
        "limit": limit,
    }


def _window(raw, offset, limit):
    if not 0 <= offset < len(raw) or raw[offset] & 0xC0 == 0x80:
        raise ValueError("text_offset must be inside the chunk at a UTF-8 boundary")
    body = raw[offset : offset + limit].decode(errors="ignore")
    end = offset + len(body.encode())
    at = raw.rfind(b"\n", 0, offset) + 1
    first = raw.count(b"\n", 0, at) + 1
    location = {
        "start_byte": offset,
        "end_byte_exclusive": end,
        "first_line": first,
        "last_line": first + body[:-1].count("\n"),
        "total_bytes": len(raw),
        "partial_first_line": at != offset,
        "partial_last_line": end < len(raw)
        and raw[end - 1 : end] != b"\n"
        and raw[end : end + 1] != b"\n",
    }
    if table := _header(raw, at, first):
        location["table_context"] = table
    elif at > 0 and offset == at:
        previous = raw.rfind(b"\n", 0, at - 1) + 1
        if 1 < at - previous <= 256:
            location["previous_line"] = raw[previous : at - 1].decode().rstrip("\r")
    return {"text": body, "location": location}


def excerpt(record, query):
    """Prefer a phrase, then rare matched terms from the authorized lexical pass."""
    text = record.get("text")
    if not query or not isinstance(text, str) or not text:
        return {}
    folded = text.casefold()
    terms = (record.get("retrieval") or {}).get("matched_terms", ())
    for phrase in [query.strip(), *terms]:
        if not phrase or len(phrase) > 512:
            continue
        pos = folded.find(phrase.casefold())
        if pos < 0:
            continue
        if len(folded) != len(text):
            match = re.search(re.escape(phrase), text, re.I)
            if not match:
                continue
            pos = match.start()
        raw = text.encode()
        hit = len(text[:pos].encode())
        line = raw.rfind(b"\n", 0, hit) + 1
        offset = max(line, hit - 160)
        while raw[offset] & 0xC0 == 0x80:
            offset += 1
        return {
            **_window(raw, offset, _PREVIEW),
            "read_ref": _reference(record, hashlib.sha256(raw).hexdigest(), offset, 4096),
        }
    return {}


def read_window(record, digest, offset, limit):
    if not isinstance(record.get("text"), str):
        raise ValueError("No text is available for that chunk.")
    raw = record["text"].encode()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Chunk text changed. Repeat search_kb.")
    page = _window(raw, offset, limit)
    end = page["location"]["end_byte_exclusive"]
    return {
        **page,
        "truncated": end < len(raw),
        "read_ref": _reference(record, digest, end, limit) if end < len(raw) else None,
    }
