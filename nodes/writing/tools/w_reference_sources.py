"""Read explicitly structured references from already opened text, without following links."""
from __future__ import annotations

import csv
import io
import json
import re
from collections import defaultdict
from pathlib import Path

from shared.contrib.literature_identity import publication_id

from .w_reference_identity import reference_identity

_COLUMNS = {"title": "title", "题名": "title", "标题": "title", "doi": "doi",
            "arxiv_id": "arxiv_id", "arxiv id": "arxiv_id", "arxiv": "arxiv_id",
            "url": "url", "arxiv_url": "arxiv_url", "reading_state": "reading_state",
            "topic": "topic", "decision": "decision", "reason": "reason"}
_REPORTED = ("reading_state", "topic", "decision", "reason", "claim_checks", "unresolved",
             "remaining", "verified_arxiv_id", "pdf_sha256")
_IDENTIFIERS = {"arxiv_id", "doi", "arxiv_url", "url", "pdf_url", "source_url"}


def _unique_object(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate JSON fields")
    return obj


def _index_rows(text):
    index = json.loads(text, object_pairs_hook=_unique_object)
    if not isinstance(index, dict) or "papers" not in index:
        return
    if type(index.get("schema_version")) is not int or index["schema_version"] != 1:
        raise ValueError("unsupported literature index version")
    if not isinstance(index["papers"], list):
        raise ValueError("expected papers array")
    decisions = defaultdict(list)
    seen = set()
    screening = index.get("screening")
    for i, row in enumerate(screening if isinstance(screening, list) else []):
        if not isinstance(row, dict) or not isinstance(row.get("identity"), str):
            continue
        key = publication_id({"doi": row["identity"]})
        decision = (key, *(str(row.get(k, "")) for k in ("topic", "decision", "reason", "remaining")))
        if key and decision not in seen:
            seen.add(decision)
            decisions[key].append({"locator": f"screening[{i}]",
                                   **{k: row[k] for k in ("topic", "decision", "reason", "remaining") if k in row}})
    for i, paper in enumerate(index["papers"]):
        extra = {"schema_version": 1}
        if isinstance(paper, dict):
            screening_rows = decisions.get(publication_id(paper))
            if screening_rows:
                extra["screening"] = screening_rows
        yield f"papers[{i}]", paper, extra


def _table_rows(lines, *, table=None):
    if table:
        rows = ((i, re.split(r"(?<!\\)\|", line.strip().strip("|")))
                for i, line in enumerate(lines, table["line"]))
    else:
        reader = csv.reader(lines, delimiter="\t", strict=True)

        def records():
            while True:
                start = reader.line_num + 1
                row = next(reader, None)
                if row is None:
                    return
                yield start, row
        rows = records()
    _, header = next(rows, (0, []))
    names = [_COLUMNS.get(name.strip().casefold()) for name in header]
    known = [k for k in names if k]
    if "title" not in known or not _IDENTIFIERS.intersection(known):
        raise ValueError("expected title and DOI/arXiv/URL headers")
    if len(set(known)) != len(known):
        raise ValueError("ambiguous reference headers")
    if table:
        _, rule = next(rows, (0, []))
        if len(rule) != len(header) or not all(re.fullmatch(r":?-{2,}:?", cell.strip()) for cell in rule):
            raise ValueError("invalid Markdown delimiter")
    for line, cells in rows:
        if not cells:
            continue
        fields = {k: v.strip() for k, v in zip(names, cells) if k}
        extra = {"line": line}
        if table:
            extra["table"] = table["id"]
        yield f"L{line}", fields if len(cells) == len(names) else None, extra


def _reported(paper, extra, locator):
    # Keep long quotations in their source. An exact locator is sufficient to reopen them.
    result = {}
    for field in (*_REPORTED, "screening"):
        value = extra.get(field) if field == "screening" else paper.get(field)
        if value is None or value == "":
            continue
        if len(json.dumps(value, ensure_ascii=False)) > 1800:
            value = {"locator": "screening" if field == "screening" else f"{locator}.{field}",
                     "truncated": True}
        result[field] = value
    return result


def structured_references(doc, rel, text, entries):
    sources = []
    suffix = Path(rel).suffix.casefold()
    if suffix == ".json":
        sources.append(_index_rows(text))
    elif suffix == ".tsv":
        sources.append(_table_rows(io.StringIO(text, newline="")))
    elif suffix in (".md", ".markdown"):
        for table in entries.values():
            if table["kind"] == "table" and re.fullmatch(r"references|bibliography|参考文献|文献表",
                                                        table.get("heading") or "", re.I):
                sources.append(_table_rows(table["text"].splitlines(), table=table))
    refs, warnings = [], []
    for rows in sources:
        try:
            for locator, fields, extra in rows:
                if not isinstance(fields, dict) or not isinstance(fields.get("title"), str) or not fields["title"].strip():
                    warnings.append(f"{locator}: invalid reference row or title")
                    continue
                if any(fields.get(k) is not None and not isinstance(fields[k], str) for k in _IDENTIFIERS):
                    warnings.append(f"{locator}: invalid identifier field")
                    continue
                identity = reference_identity(fields)
                if identity.error:
                    warnings.append(f"{locator}: {identity.error}")
                    continue
                num = len(refs) + 1
                refs.append({"id": f"{doc}.B{num}", "kind": "reference", "doc": doc, "path": rel,
                             "num": num, "locator": locator, "text": fields["title"].strip()[:500],
                             "doi": identity.doi, "arxiv": identity.arxiv + identity.version,
                             "source_reported": _reported(fields, extra, locator),
                             **{k: extra[k] for k in ("line", "schema_version", "table") if k in extra}})
        except (ValueError, RecursionError, csv.Error) as exc:
            warnings.append(str(exc))
    return refs, warnings


def index_reference_works(refs):
    """DOI and arXiv aliases may agree. Never join distinct DOIs through a shared preprint."""
    aliases = defaultdict(set)
    for ref in refs:
        identity = reference_identity({"doi": ref.get("doi"), "arxiv_id": ref.get("arxiv")})
        if not identity.work_ids:
            continue
        ref["work_id"] = identity.work_ids[0]
        ref["version"] = identity.version
        if identity.doi and identity.arxiv:
            aliases[identity.work_ids[1]].add(identity.work_ids[0])
    works = defaultdict(list)
    for ref in refs:
        if work := ref.get("work_id"):
            if len(aliases.get(work, ())) == 1:
                ref["work_id"] = next(iter(aliases[work]))
            works[ref["work_id"]].append(ref["id"])
    return dict(works)
