"""Compare literal keyed TeX tables with row records in the project's result directories."""
from __future__ import annotations

import csv
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import re

from .w_claims import _mask_comments, _resolve_source
from .w_common import worktree_root

_TABLE = re.compile(r"\\begin\{table\*?\}(.*?)\\end\{table\*?\}", re.S)
_TABULAR = re.compile(r"\\begin\{tabular\}\{[a-zA-Z| ]+\}(.*?)\\end\{tabular\}", re.S)
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_NUMBER = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_ALIASES = re.compile(r"\$(\\?[A-Za-z][A-Za-z0-9_]*)\$\s*=\s*\\texttt\{([A-Za-z][A-Za-z0-9_\\]*)\}")


def _manuscript_tables(tex):
    for path, source in tex:
        for match in _TABLE.finditer(_mask_comments(source)):
            block = match[1]
            tabular = _TABULAR.search(block)
            if not tabular:
                continue
            aliases = {name.lower(): field.replace(r"\_", "_").lower() for name, field in _ALIASES.findall(block)}
            rows = []
            for line in re.split(r"\\\\", tabular[1]):
                line = re.sub(r"\\(?:toprule|midrule|bottomrule|hline)\b", "", line).strip()
                if "&" in line:
                    rows.append([item.strip().strip("$").strip() for item in re.split(r"(?<!\\)&", line)])
            if len(rows) < 3:
                continue
            header, *body = rows
            names = [aliases.get(name.lower(), name.lower()) for name in header]
            body = [row for row in body if len(row) == len(names)]
            label = re.search(r"\\label\{([^}]+)\}", block)
            if body:
                yield path, label[1] if label else None, names, set(aliases.values()), body


_DECIMAL = r"[+-]?(?:\d{1,16}(?:\.\d{1,12})?|\.\d{1,12})"
_RANGE = re.compile(rf"({_DECIMAL})\s*(?:--|–|\bto\b)\s*({_DECIMAL})")
_THRESHOLD = re.compile(rf"(?:[\w -]+ )?(failing|violating|passing|meeting|satisfying|with|where) "
                        rf"([a-z][a-z0-9 _-]*?)\s*(<=|>=|≤|≥|<|>)\s*({_DECIMAL})")


def _predicate_side(value, limit, comparison):
    """A rounded printed observation can lie on either side of a nearby cutoff."""
    half_unit = Decimal(5).scaleb(value.as_tuple().exponent - 1)
    if value - half_unit > limit:
        return comparison in (">", ">=", "≥")
    if value + half_unit < limit:
        return comparison in ("<", "<=", "≤")
    return None


def _matching_detail(tables, group_name, metric, groups, aliases):
    # Match an explicit grouping variable, all reported totals, and both extrema
    # for every stratum. Unrelated samples or alternative detail tables are ambiguous.
    symbol = re.search(r"\$(\\?[a-z][a-z0-9_]*)\$?$", group_name)
    raw = symbol[1] if symbol else group_name
    keys = {raw} | aliases.get(raw, set())
    if len(aliases.get(raw, ())) > 1:
        return None
    matched = None
    for path, label, names, _, rows in tables:
        if names.count(metric) != 1 or len(rows) != sum(total for _, _, total in groups.values()):
            continue
        columns = [i for i, name in enumerate(names) if name in keys]
        if len(columns) != 1 or columns[0] == names.index(metric):
            continue
        key_column, value_column = columns[0], names.index(metric)
        values = {key: [] for key in groups}
        for row in rows:
            key, number = row[key_column], row[value_column]
            if key not in values or not re.fullmatch(_DECIMAL, number):
                break
            values[key].append(Decimal(number))
        else:
            if all(len(values[key]) == total and min(values[key]) == low and max(values[key]) == high
                   for key, (low, high, total) in groups.items()):
                if matched is not None:
                    return None
                matched = path, label, values
    return matched


def range_count_questions(tex):
    """Check a literal threshold count against its range or a uniquely matched detailed table."""
    tex = list(tex)
    tables = list(_manuscript_tables(tex))
    aliases = {}
    for _, source in tex:
        for symbol, field in _ALIASES.findall(_mask_comments(source)):
            aliases.setdefault(symbol.lower(), set()).add(field.replace(r"\_", "_").lower())
    questions = []
    for path, label, names, _, rows in tables:
        for column, header in enumerate(names):
            clean = header.replace("$", "")
            clean = re.sub(r"\\leq?\b", "≤", clean)
            clean = re.sub(r"\\geq?\b", "≥", clean)
            threshold = _THRESHOLD.fullmatch(" ".join(clean.split()))
            if not threshold:
                continue
            verb, metric, comparison, cutoff = threshold.groups()
            limit = Decimal(cutoff)
            ranges = [i for i, name in enumerate(names) if name in (metric + " range", "range of " + metric)]
            if len(ranges) != 1:
                continue
            parsed = []
            for row in rows:
                interval = _RANGE.fullmatch(row[ranges[0]])
                fraction = re.fullmatch(r"(\d{1,12})\s*/\s*(\d{1,12})", row[column])
                if interval and fraction:
                    low, high = map(Decimal, interval.groups())
                    count, total = map(int, fraction.groups())
                    if low <= high and 0 <= count <= total and total:
                        parsed.append((row, low, high, count, total))
            groups = {row[0]: (low, high, total) for row, low, high, _, total in parsed}
            detail = (_matching_detail(tables, names[0], metric, groups, aliases)
                      if len(groups) == len(rows) and len(groups) >= 2 else None)
            for row, low, high, count, total in parsed:
                note = {}
                low_side = _predicate_side(low, limit, comparison)
                high_side = _predicate_side(high, limit, comparison)
                if detail:
                    source, detail_label, values = detail
                    sides = [_predicate_side(v, limit, comparison) for v in values[row[0]]]
                    if None in sides:
                        continue
                    satisfying = sum(sides)
                    note["detail"] = {"tex": source, "label": detail_label, "predicate": f"{metric} {comparison} {cutoff}",
                                      "satisfying": satisfying, "violating": total - satisfying}
                elif low_side is not None and low_side == high_side:
                    satisfying = total if low_side else 0
                else:
                    continue
                implied = total - satisfying if verb in ("failing", "violating") else satisfying
                if count != implied:
                    questions.append({"tex": path, "label": label, "row": row[0], "heading": header,
                                      "range": row[ranges[0]], "reported": row[column],
                                      "implied": f"{implied}/{total}", **note})
                    if len(questions) == 16:
                        return questions
    return questions


def threshold_question_text(row):
    reference = row.get("label") or row["tex"]
    detail = row.get("detail")
    if detail:
        source = detail.get("label") or detail["tex"]
        reason = (f"the matching rows of {source} give {detail['satisfying']} satisfying "
                  f"and {detail['violating']} violating {detail['predicate']}")
    else:
        reason = f"the range {row['range']} implies {row['implied']}"
    return (f"Check {reference}, row {row['row']}: {row['heading']} gives {row['reported']}, but "
            f"{reason}. The count for the written heading would be {row['implied']} if both tables "
            "or columns describe the same population. Verify the definition and original results.")


def _source_records(state, root):
    # Only small result exports. Raw data, user uploads and private runtime
    # directories are intentionally outside this discovery step.
    remaining = 12 * 1024 * 1024
    for directory in ("observation/results", "derivation/results", "experiments/results", "data/results"):
        parent = root / directory
        if not parent.is_dir() or parent.resolve() != parent:
            continue
        for path in sorted(parent.iterdir())[:100]:
            if path.suffix.lower() not in {".csv", ".tsv", ".json"} or path.is_symlink():
                continue
            try:
                path = _resolve_source(state, str(path))
                size = path.stat().st_size
                if size > min(remaining, 4 * 1024 * 1024):
                    continue
                with path.open("rb") as stream:
                    raw = stream.read(size + 1)
                if len(raw) != size:
                    continue
                remaining -= size
                if path.suffix.lower() == ".json":
                    records = json.loads(raw)
                else:
                    records = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig")),
                                                  delimiter="\t" if path.suffix.lower() == ".tsv" else ","))
                if isinstance(records, list) and 2 <= len(records) <= 20000 and all(isinstance(r, dict) for r in records):
                    yield str(path.relative_to(root)), hashlib.sha256(raw).hexdigest(), records
            except (OSError, ValueError, csv.Error, RecursionError):
                continue


def _compare(names, aliases, body, records):
    fields = set(records[0])
    keys, values = {}, {}
    for column, name in enumerate(names):
        if name not in fields or not _NAME.fullmatch(name) or names.count(name) != 1:
            continue
        column_values = [row[column] for row in body]
        if name in aliases or all(_NAME.fullmatch(v.lower()) for v in column_values):
            keys[name] = column
        elif all(_NUMBER.fullmatch(v) for v in column_values):
            values[name] = column
    if not keys or not values:
        return None
    lookup = {}
    for row in records:
        key = tuple(str(row.get(field, "")) for field in keys)
        lookup.setdefault(key, []).append(row)
    printed = [tuple(row[col] for col in keys.values()) for row in body]
    if len(set(printed).intersection(lookup)) < 2 or len(printed) != len(set(printed)):
        return None
    findings, count, examined = [], 0, 0
    for row, key in zip(body, printed):
        matched = lookup.get(key)
        difference = {}
        if matched:
            for field, col in values.items():
                expected = {str(item.get(field, "")) for item in matched}
                try:
                    value = Decimal(row[col])
                    tolerance = Decimal(1).scaleb(value.as_tuple().exponent) / 2
                    options = [Decimal(s) for s in expected]
                    if not all(option.is_finite() for option in options):
                        continue
                    examined += 1
                    if all(abs(option - value) > tolerance for option in options):
                        difference[field] = {"written": row[col], "available": sorted(expected)[:6]}
                except (InvalidOperation, ValueError):
                    continue
        if not matched or difference:
            count += 1
            if len(findings) < 6:
                findings.append({"row_key": dict(zip(keys, key)), "absent": not matched, "differences": difference})
    return {"key_fields": list(keys), "compared_value_fields": list(values), "evaluated_cells": examined,
            "manuscript_rows": len(body), "rows_with_differences": count, "examples": findings}


def result_table_observations(state, tex):
    tables = list(_manuscript_tables(tex))
    root = worktree_root(state)
    findings = []
    if root and tables:
        for source, digest, rows in _source_records(state, root.resolve()):
            for path, label, names, aliases, body in tables:
                comparison = _compare(names, aliases, body, rows)
                if comparison and comparison["rows_with_differences"]:
                    findings.append({"tex": path, "label": label, "result_file": source,
                                     "result_sha256": digest, **comparison})
                    if len(findings) >= 12:
                        return findings
    return findings
