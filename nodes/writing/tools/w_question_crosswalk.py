"""Non-blocking observer for paper question crosswalk and cross-table count consistency."""
from __future__ import annotations

import re
from typing import Any

_QUESTION_ID_RE = re.compile(r"\b([QH]\d+[a-z]?)\b", re.IGNORECASE)
_TOTAL_ROW_RE = re.compile(r"\b(total|sum|overall|all)\b|合计|总计", re.IGNORECASE)
_COUNT_HEADER_RE = re.compile(
    r"\b(n|count|counts|runs|cases|samples|items|trials|experiments|questions|records|tasks|obs)\b"
    r"|数量|样本|总数|条数|次数|题数|个",
    re.IGNORECASE,
)
_TABLE_ENV_RE = re.compile(r"\\begin\{table\*?\}(.*?)\\end\{table\*?\}", re.S)
_TABULAR_ENV_RE = re.compile(r"\\begin\{tabular\*?\}(?:\[[^\]]*\])?(?:\{[^}]*\})?(.*?)\\end\{tabular\*?\}", re.S)
_CAPTION_RE = re.compile(r"\\caption(?:\[[^\]]*\])?\{((?:[^{}]|\{[^{}]*\})*)\}", re.S)
_LABEL_RE = re.compile(r"\\label\{([^}]+)\}")
_LATEX_CMD_WITH_ARG_RE = re.compile(r"\\(?:textbf|textit|emph|mathrm|mathbf|texttt|text|sc|sf|rm)\{([^{}]*)\}")
_PURE_INT_RE = re.compile(r"^\s*(?:n\s*=\s*)?(\d+)\s*$", re.IGNORECASE)
_COUNT_WITH_PCT_RE = re.compile(r"^\s*(\d+)\s*(?:\([^)]*%[^)]*\)|/\s*\d+)\s*$")


def _strip_tex_comments(text: str) -> str:
    lines = []
    for line in text.splitlines():
        cleaned = re.sub(r"(?<!\\)%.*$", "", line)
        lines.append(cleaned)
    return "\n".join(lines)


def _clean_cell(cell: str) -> str:
    text = cell.strip()
    text = re.sub(r"\\(?:toprule|midrule|bottomrule|hline|cline\{[^}]*\}|cmidrule(?:\([^)]*\))?\{[^}]*\})", "", text)
    text = re.sub(r"\\multicolumn\{\d+\}\{[^}]*\}\{([^{}]*)\}", r"\1", text)
    text = re.sub(r"\\multirow\{\d+\}\{[^}]*\}\{([^{}]*)\}", r"\1", text)
    prev = None
    while prev != text:
        prev = text
        text = _LATEX_CMD_WITH_ARG_RE.sub(r"\1", text)
    text = text.replace("$", "").replace("\\,", "").replace("~", " ")
    text = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?", " ", text)
    text = text.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", text).strip()


def _normalize_qid(raw: str) -> str:
    m = re.fullmatch(r"([QH])(\d+)([a-z]?)", raw.strip(), re.IGNORECASE)
    if not m:
        return raw.strip().upper()
    return f"{m.group(1).upper()}{int(m.group(2))}{m.group(3).lower()}"


def _parse_int_cell(cell: str) -> int | None:
    cleaned = _clean_cell(cell)
    m = _PURE_INT_RE.match(cleaned)
    if m:
        return int(m.group(1))
    m = _COUNT_WITH_PCT_RE.match(cleaned)
    if m:
        return int(m.group(1))
    return None


def _extract_counts_from_tabular(body: str) -> tuple[dict[str, int], int | None]:
    cleaned_body = _strip_tex_comments(body)
    raw_rows = [row.strip() for row in re.split(r"\\\\(?:\[[^\]]*\])?", cleaned_body) if row.strip()]
    if not raw_rows:
        return {}, None

    parsed_rows: list[list[str]] = []
    for raw in raw_rows:
        if "&" not in raw:
            continue
        cells = [_clean_cell(c) for c in raw.split("&")]
        if any(cells):
            parsed_rows.append(cells)

    if not parsed_rows:
        return {}, None

    # Identify preferred count column index from header rows (if any).
    count_col_idx: int | None = None
    header_q_cols: dict[int, str] = {}
    for row in parsed_rows[:2]:
        for idx, cell in enumerate(row):
            if count_col_idx is None and idx > 0 and _COUNT_HEADER_RE.search(cell):
                count_col_idx = idx
            q_matches = _QUESTION_ID_RE.findall(cell)
            if len(q_matches) == 1 and idx > 0:
                header_q_cols[idx] = _normalize_qid(q_matches[0])

    # Case A: Question IDs in rows (e.g. "Q1 | ... | 7 | ...").
    counts: dict[str, int] = {}
    declared_total: int | None = None
    for row in parsed_rows:
        first = row[0]
        if _TOTAL_ROW_RE.search(first):
            if count_col_idx is not None and count_col_idx < len(row):
                val = _parse_int_cell(row[count_col_idx])
                if val is not None:
                    declared_total = val
                    continue
            for cell in row[1:]:
                val = _parse_int_cell(cell)
                if val is not None:
                    declared_total = val
                    break
            continue

        q_matches = _QUESTION_ID_RE.findall(first)
        if len(q_matches) != 1:
            continue
        qid = _normalize_qid(q_matches[0])
        val: int | None = None
        if count_col_idx is not None and count_col_idx < len(row):
            val = _parse_int_cell(row[count_col_idx])
        if val is None:
            for cell in row[1:]:
                parsed = _parse_int_cell(cell)
                if parsed is not None:
                    val = parsed
                    break
        if val is not None:
            counts[qid] = val

    # Case B: Question IDs in header columns (e.g. "Count | Q1 | Q2 | Q3" -> "n | 7 | 8 | 9").
    if len(counts) < 2 and len(header_q_cols) >= 2:
        for row in parsed_rows[1:]:
            if not row:
                continue
            if _COUNT_HEADER_RE.search(row[0]):
                col_counts: dict[str, int] = {}
                for idx, qid in header_q_cols.items():
                    if idx < len(row):
                        val = _parse_int_cell(row[idx])
                        if val is not None:
                            col_counts[qid] = val
                if len(col_counts) >= 2:
                    counts = col_counts
                    break

    return counts, declared_total


def extract_table_question_counts(tex_sources: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """Extract per-question integer counts from LaTeX tables."""
    observed: list[dict[str, Any]] = []
    for source_name, text in tex_sources:
        claimed_spans: list[tuple[int, int]] = []
        for match in _TABLE_ENV_RE.finditer(text):
            claimed_spans.append((match.start(), match.end()))
            block = match.group(1)
            caption_m = _CAPTION_RE.search(block)
            label_m = _LABEL_RE.search(block)
            tab_m = _TABULAR_ENV_RE.search(block)
            if not tab_m:
                continue
            counts, total = _extract_counts_from_tabular(tab_m.group(1))
            if len(counts) >= 2:
                line = text[:match.start()].count("\n") + 1
                observed.append({
                    "source": source_name,
                    "line": line,
                    "label": label_m.group(1).strip() if label_m else "",
                    "caption": _clean_cell(caption_m.group(1))[:160] if caption_m else "",
                    "counts": counts,
                    "sum_of_counts": sum(counts.values()),
                    "declared_total": total,
                })
        # Also catch bare tabular blocks outside a table float.
        for tab_m in _TABULAR_ENV_RE.finditer(text):
            if any(start <= tab_m.start() and tab_m.end() <= end for start, end in claimed_spans):
                continue
            counts, total = _extract_counts_from_tabular(tab_m.group(1))
            if len(counts) >= 2:
                line = text[:tab_m.start()].count("\n") + 1
                observed.append({
                    "source": source_name,
                    "line": line,
                    "label": "",
                    "caption": "",
                    "counts": counts,
                    "sum_of_counts": sum(counts.values()),
                    "declared_total": total,
                })
    return observed


def _load_latest_research_state(state: Any) -> dict[str, Any] | None:
    list_fn = getattr(state, "list_artifacts", None)
    read_fn = getattr(state, "read_artifact", None)
    if not callable(list_fn) or not callable(read_fn):
        return None
    try:
        items = list_fn("research_state") or []
    except Exception:
        return None
    if not items:
        return None
    latest = items[-1]
    art_id = latest.get("id") if isinstance(latest, dict) else None
    if not art_id:
        return None
    try:
        return read_fn(art_id)
    except Exception:
        return None


def _extract_research_state_questions(research_state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(research_state, dict):
        return {}
    meta = research_state.get("metadata") or {}
    rows = meta.get("hypotheses") or []
    if not isinstance(rows, list):
        return {}
    questions: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_id = str(row.get("id") or "").strip()
        if not raw_id:
            continue
        qid = _normalize_qid(raw_id)
        explicit_count: int | None = None
        for key in ("count", "n", "sample_count", "run_count", "case_count"):
            val = row.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                explicit_count = val
                break
        questions[qid] = {
            "id": qid,
            "raw_id": raw_id,
            "count": explicit_count,
            "canonical_id": row.get("canonical_id"),
            "origin_question_ids": row.get("origin_question_ids"),
        }
    return questions


def _crosswalk_entries(outline: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(outline, dict):
        return []
    raw = outline.get("question_crosswalk")
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def audit_question_crosswalk(
    state: Any,
    *,
    brief: dict[str, Any] | None = None,
    outline: dict[str, Any] | None = None,
    tex_sources: list[tuple[str, str]] | None = None,
    research_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically observe cross-table question count drift and crosswalk gaps.

    Strictly non-blocking: reports concrete evidence so authors and independent
    reviewers verify per-question provenance without restricting legal splits/merges.
    """
    sources = tex_sources or []
    tables = extract_table_question_counts(sources)
    rs = research_state if research_state is not None else _load_latest_research_state(state)
    rs_questions = _extract_research_state_questions(rs)
    crosswalk = _crosswalk_entries(outline)
    findings: list[dict[str, Any]] = []

    # 1. Cross-table per-question count consistency (catches same-total per-question drift).
    for i in range(len(tables)):
        for j in range(i + 1, len(tables)):
            t1, t2 = tables[i], tables[j]
            shared = sorted(set(t1["counts"]) & set(t2["counts"]))
            if len(shared) < 2:
                continue
            diffs = {
                qid: {"table_a": t1["counts"][qid], "table_b": t2["counts"][qid]}
                for qid in shared
                if t1["counts"][qid] != t2["counts"][qid]
            }
            if diffs:
                findings.append({
                    "kind": "cross_table_question_count_mismatch",
                    "table_a": {
                        "location": f"{t1['source']}:{t1['line']}",
                        "label": t1["label"],
                        "caption": t1["caption"],
                        "sum_of_counts": t1["sum_of_counts"],
                        "declared_total": t1["declared_total"],
                    },
                    "table_b": {
                        "location": f"{t2['source']}:{t2['line']}",
                        "label": t2["label"],
                        "caption": t2["caption"],
                        "sum_of_counts": t2["sum_of_counts"],
                        "declared_total": t2["declared_total"],
                    },
                    "same_total_masks_drift": (
                        t1["sum_of_counts"] == t2["sum_of_counts"]
                    ),
                    "mismatched_questions": diffs,
                    "observation": (
                        "Two manuscript tables report different per-question counts for the same "
                        "question IDs. Verify counting basis, question mapping, and upstream evidence."
                    ),
                })

    # Index explicit crosswalk mappings by paper_id for provenance checks.
    remapped_paper_ids: dict[str, dict[str, Any]] = {}
    all_declared_sources: set[str] = set()
    for entry in crosswalk:
        pid = _normalize_qid(str(entry.get("paper_id") or "")) if entry.get("paper_id") else ""
        src_ids = [_normalize_qid(str(s)) for s in (entry.get("source_ids") or []) if str(s).strip()]
        all_declared_sources.update(src_ids)
        if pid:
            remapped_paper_ids[pid] = {
                "paper_id": pid,
                "source_ids": src_ids,
                "mapping": str(entry.get("mapping") or ""),
                "counting_basis": str(entry.get("counting_basis") or "").strip(),
                "reason": str(entry.get("reason") or "").strip(),
            }

    # 2. Table counts vs explicit upstream research_state per-question counts.
    rs_counts = {qid: info["count"] for qid, info in rs_questions.items() if info["count"] is not None}
    if rs_counts:
        for table in tables:
            shared = sorted(set(table["counts"]) & set(rs_counts))
            if not shared:
                continue
            unexplained: dict[str, dict[str, int]] = {}
            for qid in shared:
                if table["counts"][qid] == rs_counts[qid]:
                    continue
                cw = remapped_paper_ids.get(qid)
                if cw and cw["mapping"] in {"split", "merge", "renumber"} and cw["counting_basis"]:
                    continue
                unexplained[qid] = {
                    "table_count": table["counts"][qid],
                    "research_state_count": rs_counts[qid],
                }
            if unexplained:
                findings.append({
                    "kind": "table_vs_research_state_count_mismatch",
                    "table": {
                        "location": f"{table['source']}:{table['line']}",
                        "label": table["label"],
                        "caption": table["caption"],
                    },
                    "mismatched_questions": unexplained,
                    "observation": (
                        "Table per-question counts differ from upstream research_state without a "
                        "declared question_crosswalk counting_basis explaining the split/merge/renumber."
                    ),
                })

    # 3. Recycled question labels without disclosed explanation.
    all_upstream_ids = set(rs_questions) | all_declared_sources
    for pid, cw in remapped_paper_ids.items():
        if pid in all_upstream_ids and pid not in cw["source_ids"]:
            if not (cw["counting_basis"] or cw["reason"]):
                findings.append({
                    "kind": "recycled_question_label_unexplained",
                    "paper_id": pid,
                    "source_ids": cw["source_ids"],
                    "mapping": cw["mapping"],
                    "observation": (
                        f"Paper label {pid} reuses an upstream question ID belonging to a different "
                        f"source question (mapped from {cw['source_ids']}) without declaring a reason or counting_basis."
                    ),
                })

    # 4. Crosswalk coverage against compiled TeX sources & required_questions.
    combined_tex = "\n".join(text for _, text in sources)
    mentioned_qids = {_normalize_qid(m) for m in _QUESTION_ID_RE.findall(combined_tex)}
    if crosswalk:
        missing_in_tex = [
            pid for pid, cw in remapped_paper_ids.items()
            if cw["mapping"] != "dropped" and pid not in mentioned_qids
        ]
        if missing_in_tex:
            findings.append({
                "kind": "crosswalk_coverage_gap",
                "missing_paper_ids": sorted(missing_in_tex),
                "observation": (
                    "Non-dropped paper_ids declared in outline.question_crosswalk do not appear in "
                    "the compiled manuscript TeX sources."
                ),
            })
        required_ids = [
            _normalize_qid(str(q["id"]))
            for q in (brief or {}).get("required_questions") or []
            if isinstance(q, dict) and q.get("id")
        ]
        unmapped_required = [qid for qid in required_ids if qid not in all_declared_sources]
        if unmapped_required:
            findings.append({
                "kind": "crosswalk_coverage_gap",
                "unmapped_required_questions": sorted(unmapped_required),
                "observation": (
                    "Required user questions are omitted from outline.question_crosswalk."
                ),
            })

    return {
        "scope": (
            "Cross-table per-question count consistency and question_crosswalk provenance "
            "observation; non-blocking diagnostic for authors and independent reviewers."
        ),
        "blocking": False,
        "tables_observed": len(tables),
        "crosswalk_declared": bool(crosswalk),
        "findings": findings,
    }
