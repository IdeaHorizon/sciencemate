"""Located, conditional numerical comparisons for author and reviewer. No scientific verdict."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from decimal import Decimal, DecimalException
from itertools import islice
from pathlib import Path

from .w_claims import _mask_comments, _resolve_source, _source_label
from .w_project import project_spec, project_tex_sources
from .w_result_tables import _manuscript_tables

_NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_FROM_TO = re.compile(rf"\bfrom\s+\$?({_NUMBER})\$?\s+to\s+\$?({_NUMBER})|从\s*({_NUMBER})\s*(?:到|至)\s*({_NUMBER})", re.I)
_WEIGHT = re.compile(r"\b(?:weights?|weighting|weighted|heaviest)\b|权重|加权", re.I)
_RELATIVE = re.compile(r"\d\s*(?:times\b|[×倍])|(?:\\%|%)\s*(?:of|的)|next.heaviest|inverse.variance|逆方差", re.I)
_ERROR_NAMES = {"sigma", "se", "stderr", "standard_error", "standard_errors", "standard_deviation", "sd", "标准误", "标准差"}
_BASELINE = re.compile(r"\b(?:baseline|reference|control)\b|基线|参照|对照", re.I)
_LIMIT = 512 * 1024


def _bytes(path):
    with path.open("rb") as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("exceeds bounded comparison reader")
    return raw, hashlib.sha256(raw).hexdigest()


def _key(value):
    text = str(value).strip()
    if re.fullmatch(_NUMBER, text):
        return Decimal(text)
    return text


def _passages(label, digest, text):
    # Keep the actual sentence, verbatim. The pattern selects locations only.
    for paragraph in re.finditer(r"\S(?:[^\n]|\n(?!\s*\n))*", _mask_comments(text)):
        for match in re.finditer(r".+?(?:[.!?。！？](?=\s|$)|$)", paragraph[0], re.S):
            sentence = match[0].strip()
            if not (_WEIGHT.search(sentence) and _RELATIVE.search(sentence) or _FROM_TO.search(sentence)):
                continue
            start = paragraph.start() + match.start() + len(match[0]) - len(match[0].lstrip())
            yield {"path": label, "line": text.count("\n", 0, start) + 1, "sha256": digest,
                   "text": text[start:start + min(len(sentence), 1400)],
                   "truncated": len(sentence) > 1400}


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field; object identity is ambiguous")
    return obj


def _vectors(obj, path=()):
    if not isinstance(obj, dict) or len(path) > 7:
        return
    for name, value in obj.items():
        if name.casefold().replace(" ", "_") in _ERROR_NAMES and isinstance(value, dict):
            yield (*path, name), value, obj.get("weighting")
        else:
            yield from _vectors(value, (*path, name))


def _table_match(vector, tables):
    named = {_key(key): key for key in vector}
    matches = []
    for table, headers, rows in tables:
        if len(headers) > 32 or len(rows) > 4000:
            continue
        for j, name in enumerate(headers):
            for k, metric in enumerate(headers):
                if j == k:
                    continue
                matched = {}
                for row in rows:
                    key = named.get(_key(row[j]))
                    if key is None:
                        continue
                    error = re.fullmatch(rf"{_NUMBER}\s*(?:\\pm|±)\s*({_NUMBER})", row[k])
                    literal = error[1] if error else row[k] if metric.replace(" ", "_") in _ERROR_NAMES else ""
                    if re.fullmatch(_NUMBER, literal) and Decimal(literal) == Decimal(str(vector[key])):
                        matched.setdefault(key, []).append(row)
                if len(matched) != len(vector) or any(len(items) != 1 for items in matched.values()):
                    continue
                selected = [matched[key][0] for key in sorted(matched)]
                # A repeated name can belong to a different stratum. The named key and
                # shared columns must locate one row per object even without its error.
                shared = {col: selected[0][col] for col in range(len(headers)) if col not in (j, k)
                          and all(row[col] == selected[0][col] for row in selected)}
                population = [row for row in rows if _key(row[j]) in named
                              and all(row[col] == value for col, value in shared.items())]
                if len(population) != len(selected):
                    continue
                matches.append({**table, "object_column": name, "measurement_column": metric,
                                "shared_columns": {headers[c]: value for c, value in shared.items()},
                                "columns": headers, "rows": selected})
    return matches[:2], len(matches)


def _weights(path, vector, tables, definition=None):
    row = {"json_fields": list(path)}
    if (not 2 <= len(vector) <= 16 or len({_key(key) for key in vector}) != len(vector)
            or not all(isinstance(x, (float, int)) and not isinstance(x, bool)
                       and x > 0 and math.isfinite(x) for x in vector.values())):
        return {**row, "limitation": "Need a complete, distinct set of named positive finite errors (2–16 objects)."}
    ranked = sorted(vector, key=lambda key: (vector[key], key))
    leader = ranked[0]
    row["reported_errors"] = {key: vector[key] for key in ranked}
    candidates, count = _table_match(vector, tables)
    row.update(table_matches=candidates, table_match_count=count)
    if count != 1:
        row["table_limitation"] = "No unique table and measurement matches the complete named set."
    if not definition:
        return {**row, "limitation": "The weight definition for these errors is unverified; no ratios calculated."}
    row.update(definition=definition, formula="conditional on w(i)=1/s(i)^2; w(i)/w(j)=(s(j)/s(i))^2")
    if vector[leader] == vector[ranked[1]]:
        return {**row, "largest_weight_objects": [key for key in ranked if vector[key] == vector[leader]],
                "limitation": "Tied largest weights; no unique numerator for a largest-to-next comparison."}
    errors = {key: Decimal(str(value)) for key, value in vector.items()}
    row["numerator"] = leader
    row["next_heaviest_denominators"] = [key for key in ranked[1:] if vector[key] == vector[ranked[1]]]
    row["ratios"] = [{"denominator": key, "weight_ratio": format((errors[key] / errors[leader]) ** 2, ".10g"),
                      "error_ratio": format(errors[key] / errors[leader], ".10g")} for key in ranked[1:]]
    return row


def _baseline_candidates(headers, rows, passages):
    # An endpoint and named metric locate candidate rows. Their numeric proximity is
    # never evidence that two fits used the same population, convention, or treatment.
    cells = [[v.strip().strip("*`") for v in row.strip("|").split("|")] for row in rows]
    results = []
    for col, title in enumerate(headers[1:], 1):
        words = re.findall(r"\w+", title.replace("_", "").casefold())
        if not words:
            continue
        metric = re.compile(r"(?<!\w)" + r"\W+".join(map(re.escape, words)) + r"(?!\w)", re.I)
        baselines = [row for row in cells if len(row) == len(headers) and _BASELINE.search(row[0])
                     and re.fullmatch(_NUMBER, row[col])]
        if len(baselines) != 1:
            continue
        baseline = baselines[0]
        for passage in passages:
            source = passage["text"]
            for match in _FROM_TO.finditer(source):
                before = source[max(0, match.start() - 140):match.start()].replace("_", "").replace("{", "").replace("}", "")
                if not metric.search(before):
                    continue
                start, end = (match[1], match[2]) if match[1] else (match[3], match[4])
                for row in cells:
                    if row == baseline or len(row) != len(headers) or not re.fullmatch(_NUMBER, row[col]):
                        continue
                    if Decimal(row[col]) != Decimal(end):
                        continue
                    results.append({"passage_path": passage["path"], "passage_line": passage["line"],
                        "metric_column": title, "manuscript_from": start, "manuscript_to": end,
                        "baseline_row": baseline[0], "reported_baseline": baseline[col],
                        "candidate_treatment": row[0], "reported_endpoint": row[col],
                        "reported_change_end_minus_baseline": str(Decimal(row[col]) - Decimal(baseline[col]))})
                    if len(results) == 6:
                        return results
    return results


def _report_comparisons(text, passages):
    lines = text.splitlines()
    tables = []
    for index, line in enumerate(lines[1:], 1):
        if not re.fullmatch(r"\s*\|[\s:\-|]+\|\s*", line) or "|" not in lines[index - 1]:
            continue
        rows = []
        for body in lines[index + 1:]:
            if not body.strip().startswith("|"):
                break
            rows.append(body.strip())
        if len(rows) > 1 and any(_BASELINE.search(r.split("|")[1]) for r in rows):
            header = lines[index - 1].strip()
            columns = [v.strip().strip("*`") for v in header.strip("|").split("|")]
            tables.append({"line": index, "header": header, "rows": rows[:10],
                           "endpoint_candidates": _baseline_candidates(columns, rows, passages),
                           "rows_omitted": max(0, len(rows) - 10)})
    if not tables:
        return {}
    excerpts = []
    for match in re.finditer(r"(?m)^>[^\n]*(?:\n>[^\n]*)*", text):
        if _FROM_TO.search(re.sub(r"\n>\s*", " ", match[0])):
            excerpts.append({"line": text.count("\n", 0, match.start()) + 1, "text": match[0][:1400]})
    return {"reported_baseline_tables": tables[:3], "reported_comparison_prose": excerpts[:2]}


def _names_written_file(call, filename):
    if not isinstance(call, ast.Call) or not call.args:
        return False
    path = call.args[0]
    if isinstance(call.func, ast.Name) and call.func.id == "open":
        mode = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "mode"), None)
        if not isinstance(mode, ast.Constant) or mode.value not in ("w", "wb", "wt", "x", "xb", "xt"):
            return False
    elif isinstance(call.func, ast.Attribute) and call.func.attr in {"write_text", "write_bytes"}:
        path = call.func.value
    else:
        return False
    return any(isinstance(n, ast.Constant) and n.value == filename for n in ast.walk(path))


def _weight_definition(sources, result_file, field, declaration):
    if declaration is not None:
        return {"field": "weighting", "value": declaration} if declaration in ("inverse_variance", "inverse variance") else None
    # Static source witnesses, never execution. Require the named output and a
    # literal mapping from the exported error field to the operand in the same scope.
    candidates = []
    for ref, script in sources:
        if result_file not in script:
            continue
        try:
            tree = ast.parse(script)
        except (SyntaxError, RecursionError, ValueError):
            continue
        if not any(_names_written_file(n, result_file) for n in ast.walk(tree)):
            continue
        for scope in [tree, *(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef))]:
            nodes = []
            pending = list(scope.body)
            while pending:
                node = pending.pop()
                if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    nodes.append(node)
                    pending.extend(ast.iter_child_nodes(node))
            aliases = {v.id for n in nodes if isinstance(n, ast.Dict) for k, v in zip(n.keys, n.values)
                       if isinstance(k, ast.Constant) and k.value == field and isinstance(v, ast.Name)}
            for n in nodes:
                if not (isinstance(n, ast.Assign) and isinstance(n.value, ast.DictComp)
                        and any(isinstance(t, ast.Name) and t.id in {"w", "weight", "weights"} for t in n.targets)):
                    continue
                term = n.value.value
                if not (isinstance(term, ast.BinOp) and isinstance(term.op, ast.Div)
                        and isinstance(term.left, ast.Constant) and term.left.value == 1):
                    continue
                power = term.right
                if (isinstance(power, ast.BinOp) and isinstance(power.op, ast.Pow)
                        and isinstance(power.right, ast.Constant) and power.right.value == 2
                        and isinstance(power.left, ast.Subscript) and isinstance(power.left.value, ast.Name)
                        and power.left.value.id in aliases and isinstance(power.left.slice, ast.Name)
                        and isinstance(n.value.key, ast.Name) and n.value.key.id == power.left.slice.id):
                    candidates.append({**ref, "line": n.lineno, "expression": ast.get_source_segment(script, n)[:350]})
    return candidates[0] if len(candidates) == 1 else None


def _read_tables(state, documents):
    spec = project_spec(state)
    source = spec.get("imported_from")
    result = []
    for label, path, text, digest in documents:
        for _, table_label, headers, _, rows in _manuscript_tables([(label, text)]):
            ref = {"manuscript_path": label, "sha256": digest, "label": table_label}
            if spec.get("import_kind") == "directory" and source:
                try:
                    relative = path.relative_to(Path(spec["root"]))
                    original = _resolve_source(state, str(Path(source) / relative))
                    _, original_hash = _bytes(original)
                    if original_hash == digest:
                        ref["matching_import_file"] = _source_label(state, original)
                except (OSError, ValueError):
                    pass
            result.append((ref, headers, rows))
    return result


def author_comparisons(state, answers=None, *, manifest=None):
    from shared.lib.scientific_assessments import for_author_revision

    answers = for_author_revision(state) if answers is None else answers
    if not answers:
        return {}
    documents, passages, gaps = [], [], []
    expected = {item["path"]: str(item.get("sha256", "")).removeprefix("sha256:")
                for item in (manifest or {}).get("files", [])}
    for path in project_tex_sources(state, {"source_manifest": manifest} if manifest else None):
        label = _source_label(state, path)
        try:
            raw, digest = _bytes(path)
            if manifest and digest != expected.get(label):
                gaps.append({"path": label, "reason": "manuscript bytes differ from selected revision"})
                continue
            text = raw.decode()
        except (OSError, UnicodeError, ValueError) as exc:
            gaps.append({"path": label, "reason": str(exc)[:160]})
            continue
        documents.append((label, path, text, digest))
        passages.extend(_passages(label, digest, text))
    if not passages:
        return {}
    weights = any(_WEIGHT.search(p["text"]) for p in passages)
    tables = _read_tables(state, documents) if weights else []
    changes = any(_FROM_TO.search(p["text"]) for p in passages)
    observations = []
    for answer in answers:
        identity = {k: answer.get(k) for k in ("artifact_id", "version", "content_hash")}
        sources = []
        scripts = []
        refs = answer.get("evidence_observations") or []
        if not isinstance(refs, list):
            continue
        if len(refs) > 48:
            gaps.append({**identity, "reason": "Only the first 48 observed file references were considered."})
        for ref in refs[:48]:
            locator = ref.get("path") if isinstance(ref, dict) else None
            if not isinstance(locator, str) or Path(locator).suffix.lower() not in {".md", ".json", ".py"}:
                continue
            try:
                path = _resolve_source(state, locator)
                raw, digest = _bytes(path)
                if ref.get("status") != "available" or digest != ref.get("sha256"):
                    raise ValueError("unavailable or different from Analysis-observed bytes")
                origin = {"path": _source_label(state, path), "sha256": digest}
                if path.suffix.lower() == ".py":
                    if weights:
                        scripts.append((origin, raw.decode()))
                else:
                    sources.append((origin, path, raw))
            except (OSError, ValueError) as exc:
                gaps.append({"path": locator, "reason": str(exc)[:160]})
        for origin, path, raw in sources:
            try:
                data = {}
                if path.suffix.lower() == ".json" and weights:
                    vectors = _vectors(json.loads(raw, object_pairs_hook=_unique_fields))
                    groups = [_weights(name, v, tables, _weight_definition(scripts, path.name, name[-1], declaration))
                              for name, v, declaration in islice(vectors, 4)]
                    if groups:
                        data["inverse_variance_candidates"] = groups
                elif path.suffix.lower() == ".md" and changes:
                    data = _report_comparisons(raw.decode(), passages)
                if data and len(json.dumps(data, ensure_ascii=False)) > 12000:
                    gaps.append({**origin, "reason": "Candidate rows exceed the excerpt budget; inspect the observed file directly."})
                elif data:
                    observations.append({"assessment": identity, **origin, **data})
            except (ValueError, DecimalException, OverflowError, RecursionError) as exc:
                gaps.append({**origin, "reason": str(exc)[:160]})
    # Put the passages with a located comparison ahead of unrelated transitions.
    locations = {(candidate["passage_path"], candidate["passage_line"])
                 for src in observations for table in src.get("reported_baseline_tables", [])
                 for candidate in table["endpoint_candidates"]}
    passages.sort(key=lambda p: not (_WEIGHT.search(p["text"]) and _RELATIVE.search(p["text"])
                                      or (p["path"], p["line"]) in locations))
    return {"passages": passages[:10], "passages_omitted": max(0, len(passages) - 10),
            "evidence": observations[:6], "sources_omitted": max(0, len(observations) - 6), "read_gaps": gaps[:8],
            "scope": "Compare the quoted sentence with each named operand, measurement, population and baseline treatment. "
                     "Ratios are conditional arithmetic on reported errors. The fits, stochastic samples, error model "
                     "and applicability of the comparison remain unverified. Missing or ambiguous rows leave the claim open."}



def author_comparison_notice(comparisons):
    """Small persistent turn projection. The source-reader exposes full rows and provenance."""
    if not comparisons:
        return {}
    noticed = {"inspect_with": "read_claim_context", "scope": comparisons["scope"], "sources": [], "passages": []}
    locations = set()
    for source in comparisons["evidence"]:
        summary = {"path": source["path"]}
        if source.get("inverse_variance_candidates"):
            groups = []
            for group in source["inverse_variance_candidates"][:2]:
                row = {k: group[k] for k in ("json_fields", "formula", "reported_errors", "numerator",
                    "next_heaviest_denominators", "ratios", "limitation", "table_limitation") if k in group}
                row["tables"] = [{k: t[k] for k in ("manuscript_path", "measurement_column", "object_column",
                    "shared_columns", "matching_import_file") if k in t} for t in group.get("table_matches", [])]
                groups.append(row)
            summary["weight_candidates"] = groups
        for table in source.get("reported_baseline_tables", []):
            for row in table["endpoint_candidates"][:2]:
                locations.add((row["passage_path"], row["passage_line"]))
                summary.setdefault("baseline_candidates", []).append(row)
        if len(summary) > 1:
            noticed["sources"].append(summary)
    for p in comparisons["passages"]:
        if (_WEIGHT.search(p["text"]) and _RELATIVE.search(p["text"])
                or (p["path"], p["line"]) in locations):
            noticed["passages"].append({"path": p["path"], "line": p["line"], "text": p["text"][:400]})
    if not noticed["passages"]:
        noticed["passages"] = [{k: p[k] for k in ("path", "line")} for p in comparisons["passages"][:4]]
    # Unusually large labels/sets remain accessible in the tool; never imply that
    # truncated evidence or an absent row establishes a negative scientific finding.
    for key in ("passages", "sources"):
        while len(json.dumps(noticed, ensure_ascii=False)) > 4000 and noticed[key]:
            noticed["more_in_read_claim_context"] = True
            noticed[key].pop()
    return noticed


def claim_comparisons(state):
    if state.node_type == "writing":
        return author_comparisons(state)
    if state.node_type == "_reviewer":
        from nodes._reviewer.tools.submit_review import _subject_id
        from core.review_revision import _record
        inputs = state.hook_state.get("node_inputs") or {}
        subject = _subject_id(state)
        if subject:
            pin = inputs.get("project_review_assignment") or inputs.get("review_subject") or {}
            try:
                record = _record(state, subject, pin.get("version"))
            except ValueError:
                return {}
            if pin and (pin.get("artifact_id"), pin.get("content_hash")) != (subject, record["content_hash"]):
                return {}
            if record.get("type") == "manuscript":
                return (record.get("metadata") or {}).get("numerical_comparisons") or {}
    return {}
