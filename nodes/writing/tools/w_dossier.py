"""证据卷宗：把用户材料与外来件机械拆成可引用的条目，模型按 id 取用。"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from core.tool_registry import ToolDefinition, register_tool

from .w_common import clip, paper_dir, read_json, worktree_root, write_json
from .w_reference_sources import index_reference_works, structured_references

_INDEX_VERSION = 3
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>)\]]+")
_ARXIV_RE = re.compile(r"(?:arXiv[:\s]*|arxiv\.org/abs/)(\d{4}\.\d{4,5}(?:v\d+)?)", re.I)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FIG_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_REF_ITEM_RE = re.compile(r"^\s*(?:\[(\d+)\]|(\d+)[\.、\)])\s*(.+)$")
_TEXT_EXT = {".md", ".tex", ".txt", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".py", ".bib", ".log"}
_FIG_EXT = {".png", ".jpg", ".jpeg", ".pdf", ".svg"}


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_markdown(doc_id: str, text: str, rel: str) -> tuple[dict[str, dict], list[dict]]:
    entries: dict[str, dict] = {}
    refs: list[dict] = []
    lines = text.splitlines()
    sec_n = tab_n = fig_n = 0
    stack: list[str] = []
    cur_id: str | None = None
    cur_lines: list[str] = []
    in_refs = False
    table_buf: list[str] = []
    table_start = 0

    def flush_section() -> None:
        nonlocal cur_lines
        if cur_id is not None:
            body = "\n".join(cur_lines).strip()
            entries[cur_id]["text"] = body
            entries[cur_id]["chars"] = len(body)
        cur_lines = []

    def flush_table(section_id: str | None) -> None:
        nonlocal table_buf, tab_n
        if len(table_buf) >= 2:
            tab_n += 1
            tid = f"{doc_id}.T{tab_n}"
            entries[tid] = {
                "id": tid, "kind": "table", "doc": doc_id, "path": rel, "line": table_start,
                "section": section_id, "heading": (entries.get(section_id) or {}).get("heading"),
                "text": "\n".join(table_buf), "chars": sum(len(x) for x in table_buf),
                "rows": len([x for x in table_buf if not re.match(r"^\s*\|?\s*:?-{2,}", x)]) - 1,
            }
        table_buf = []

    for line_no, line in enumerate(lines, 1):
        m = _HEADING_RE.match(line)
        if m:
            flush_table(cur_id)
            flush_section()
            level = len(m.group(1))
            title = m.group(2).strip()
            stack = stack[: level - 1] + [title]
            sec_n += 1
            cur_id = f"{doc_id}.S{sec_n}"
            entries[cur_id] = {"id": cur_id, "kind": "section", "doc": doc_id, "path": rel,
                               "level": level, "heading": title, "path_titles": " > ".join(stack)}
            in_refs = bool(re.search(r"参考文献|references|bibliography|文献", title, re.I))
            continue
        # Unheaded text (including a Markdown preamble) is still evidence.  Keep
        # the legacy S1 numbering for documents which begin with a heading.
        if cur_id is None and line.strip():
            cur_id = f"{doc_id}.P0"
            entries[cur_id] = {"id": cur_id, "kind": "section", "doc": doc_id,
                               "path": rel, "level": 0, "heading": "Document text",
                               "path_titles": rel}
        if line.strip().startswith("|"):
            if not table_buf:
                table_start = line_no
            table_buf.append(line)
        else:
            flush_table(cur_id)
        for fm in _FIG_RE.finditer(line):
            fig_n += 1
            fid = f"{doc_id}.F{fig_n}"
            entries[fid] = {"id": fid, "kind": "figure_ref", "doc": doc_id, "path": rel,
                            "section": cur_id, "alt": fm.group(1), "src": fm.group(2)}
        if in_refs and Path(rel).suffix.casefold() not in (".json", ".tsv"):
            rm = _REF_ITEM_RE.match(line)
            if rm:
                num = rm.group(1) or rm.group(2)
                body = rm.group(3).strip()
                doi = _DOI_RE.search(body)
                arx = _ARXIV_RE.search(body)
                rid = f"{doc_id}.R{num}"
                if rid in entries:
                    rid += f".L{line_no}"
                entry = {"id": rid, "kind": "reference", "doc": doc_id, "num": int(num),
                         "path": rel, "line": line_no, "locator": f"L{line_no}",
                         "text": body, "doi": doi.group(0).rstrip(".,;`'\"") if doi else None,
                         "arxiv": arx.group(1) if arx else None}
                entries[rid] = entry
                refs.append(entry)
        cur_lines.append(line)
    flush_table(cur_id)
    flush_section()
    return entries, refs


def _caption_for(stem: str, caps: dict[str, str]) -> str | None:
    """记录名与文件名常互为前缀（fig1_collective_tp ↔ fig1_collective_tp_dbt_ring_ratio；xxx ↔ xxx_v2）。"""
    if stem in caps:
        return caps[stem]
    best: tuple[str, str] | None = None
    for k, v in caps.items():
        if len(k) >= 6 and (stem.startswith(k) or k.startswith(stem)):
            if best is None or len(k) > len(best[0]):
                best = (k, v)
    return best[1] if best else None


def build_dossier(state: Any, *, force: bool = False) -> dict[str, Any]:
    out_path = paper_dir(state) / "dossier.json"
    root = worktree_root(state)
    root = root.resolve() if root else None
    docs: list[dict] = []
    entries: dict[str, dict] = {}
    refs: list[dict] = []
    figures: list[dict] = []
    seen_sha: dict[str, str] = {}
    if root is None:
        dossier = {"docs": [], "entries": {}, "refs": [], "figures": [], "note": "no project worktree"}
        write_json(state, out_path, dossier)
        return dossier
    # 文档 id 按路径持久化：重建（图表服务交图、用户再传文件）不许挪动已发出去的 id ——
    # 提纲里的 evidence id 指着它们。新文档拿下一个空号。
    previous = read_json(out_path) or {}
    doc_ids: dict[str, str] = dict(previous.get("doc_ids") or {})
    used_nums = {int(v[1:]) for v in doc_ids.values() if v.startswith("D") and v[1:].isdigit()}
    # IMG 编号同样按路径持久化：图表服务多交几个文件，已写进提纲的 IMG6 不能变成另一张图（iter4 实测张冠李戴）
    figure_ids: dict[str, str] = dict(previous.get("figure_ids") or {})
    used_img = {int(v[3:]) for v in figure_ids.values() if v.startswith("IMG") and v[3:].isdigit()}
    author_figures = (paper_dir(state) / "manuscript" / "figures").resolve()
    scan_dirs = [root / "sources", root / "notes", root / "figures", author_figures]
    candidates: list[Path] = []
    for d in scan_dirs:
        if d.is_dir():
            candidates.extend(p for p in d.rglob("*") if p.is_file() and not p.name.endswith(".ref")
                              and (d != author_figures or p.suffix.lower() in _FIG_EXT))
    # Index already-opened originals too; an index is not an access boundary.
    for rel in (getattr(state, "hook_state", {}) or {}).get("writing_evidence_paths", []):
        p = (root / rel).resolve()
        if p.is_relative_to(root.resolve()) and p.is_file():
            candidates.append(p)
    # Staged copies must not shadow their originals: the renderer refreshes them
    # from the external source when that source changes. New author plots with
    # distinct stems remain first-class navigation entries in the paper folder.
    external_stems = {p.stem for p in candidates if p.suffix.lower() in _FIG_EXT
                      and not p.resolve().is_relative_to(author_figures)}
    candidates = [p for p in candidates if not p.resolve().is_relative_to(author_figures)
                  or p.stem not in external_stems]
    from core.secrets import is_sensitive_path
    candidates = sorted({p.resolve() for p in candidates
                         if p.resolve().is_relative_to(root.resolve()) and not is_sensitive_path(p)})
    signature = {}
    for path in candidates:
        rel = path.relative_to(root).as_posix()
        size = path.stat().st_size
        suffix = path.suffix.lower()
        # Only content that can enter the dossier needs a byte identity.
        # Large opaque inputs remain available for explicit reading.
        indexed = suffix in _FIG_EXT or (
            suffix in _TEXT_EXT and (size < 4_000_000 or rel.startswith("figures/figure__"))
        )
        signature[rel] = _sha(path) if indexed else size
    if not force and previous.get("index_version") == _INDEX_VERSION and previous.get("source_signature") == signature:
        return previous
    unreadable: list[dict] = []
    # 图记录完整性（#1200，框架侧代改，owner: qinp）：读图与图题这一步跑一次完整的
    # validate_figure_record —— 伪造的记录、指纹对不上、铸完又被换过的图文件不当真图用：
    # 图题不收、文件不进清单，原因（哪张、哪道检查、怎么修）进 withheld_figures 摆给模型。
    from shared.lib.publication_figures import audit_figure_files
    verified_figure_paths: set[str] = set()
    try:
        audit = audit_figure_files(root, [p.relative_to(root).as_posix() for p in candidates])
        refused = audit.refused
        verified_figure_paths = {
            str(item.get("path") or "").replace("\\", "/")
            for item in (audit.current_files or [])
            if isinstance(item, dict) and item.get("path")
        }
        withheld = [f.as_dict() for f in refused.values()]
    except Exception as exc:  # noqa: BLE001 —— 核不成不许让卷宗读不出来；收尾时框架再核一次
        refused, withheld = {}, [{"check": "audit_failed", "message": f"图记录完整性没核成（{exc}）：清单里的图未经伪造/指纹校验"}]
    figure_captions: dict[str, str] = {}
    # 第一遍：先把图表服务记录里的图题收齐（按路径排序时 fig1_*.png 排在 figure__*.md 前面，一遍扫会挂空）
    for p in sorted(candidates):
        rel = p.relative_to(root).as_posix()
        if rel in refused:
            continue
        if rel.startswith("figures/") and p.suffix.lower() in _TEXT_EXT and p.name.startswith("figure__"):
            rec = p.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"^Caption:\s*(.+)$", rec, re.M)
            if m:
                cap = m.group(1).strip()[:300]
                stems = {p.name[len("figure__"):-3]}
                # 记录里显式指向的文件（markdown 图片链接）也挂上
                stems |= {Path(x).stem for x in re.findall(r"\]\(([^)\s]+\.(?:png|pdf|svg|jpe?g))\)", rec, re.I)}
                for s_ in stems:
                    figure_captions[s_] = cap
    for p in sorted(candidates):
        rel = p.relative_to(root).as_posix()
        # figures/ 下的 .md 是图表服务的记录与说明，不是证据文档
        if rel in refused or (rel.startswith("figures/") and p.suffix.lower() in _TEXT_EXT):
            continue
        figure_location = rel.startswith("figures/") or p.is_relative_to(author_figures)
        is_document = p.suffix.lower() in _TEXT_EXT or (p.suffix.lower() == ".pdf" and not figure_location)
        if is_document and p.stat().st_size < 4_000_000:
            sha = signature[rel]
            if sha in seen_sha:
                docs.append({"doc_id": None, "path": rel, "duplicate_of": seen_sha[sha]})
                continue
            doc_id = doc_ids.get(rel)
            if not doc_id:
                n = 1
                while n in used_nums:
                    n += 1
                used_nums.add(n)
                doc_id = f"D{n}"
                doc_ids[rel] = doc_id
            try:
                from .w_author import source_text
                raw = p.read_bytes()
                if hashlib.sha256(raw).hexdigest() != sha:
                    raise ValueError("source changed during indexing, reopen the dossier")
                text, extraction = source_text(p, raw=raw)
            except Exception as exc:
                unreadable.append({"path": rel, "reason": f"{type(exc).__name__}: {exc}"})
                continue
            if not text.strip():
                unreadable.append({"path": rel, "reason": "No extractable text; use a native reader or OCR"})
                continue
            seen_sha[sha] = doc_id
            ents, rs = _parse_markdown(doc_id, text, rel)
            structured, warnings = structured_references(doc_id, rel, text, ents)
            if warnings:
                unreadable.append({"path": rel, "reason": "Reference navigation: " + " | ".join(warnings[:5])})
            rs.extend(structured)
            for ref in rs:
                ref["source_sha256"] = sha
                ents[ref["id"]] = ref
            entries.update(ents)
            refs.extend(rs)
            docs.append({"doc_id": doc_id, "path": rel, "chars": len(text), "sha": sha[:12], "extraction": extraction,
                         "sections": sum(1 for e in ents.values() if e["kind"] == "section"),
                         "tables": sum(1 for e in ents.values() if e["kind"] == "table"),
                         "refs": len(rs)})
        elif p.suffix.lower() in _FIG_EXT and "/build/" not in rel and "latex_build" not in rel \
                and "/figure_src/" not in rel and not p.name.startswith("_preview"):
            img_id = figure_ids.get(rel)
            if not img_id:
                n = 1
                while n in used_img:
                    n += 1
                used_img.add(n)
                img_id = f"IMG{n}"
                figure_ids[rel] = img_id
            if rel in verified_figure_paths:
                provenance_kind = "postprocess_verified"
            elif rel.startswith(("sources/", "materials/")):
                provenance_kind = "source_upload"
            elif p.is_relative_to(author_figures) or rel.startswith(("paper/", "writing/")):
                provenance_kind = "author_local"
            elif rel.startswith("figures/"):
                provenance_kind = "postprocess_unverified"
            else:
                provenance_kind = "experiment_diagnostic"
            figures.append({"id": img_id, "path": rel, "name": p.name,
                            "format": p.suffix.lower().lstrip("."), "bytes": p.stat().st_size,
                            "provenance_kind": provenance_kind,
                            "inventory_only": True,
                            "caption": _caption_for(p.stem, figure_captions)})
        else:
            unreadable.append({"path": rel, "reason": "Too large for automatic indexing" if is_document else "Not automatically indexed; inspect with its native reader"})
    dossier = {"docs": docs, "doc_ids": doc_ids, "figure_ids": figure_ids, "entries": entries, "refs": refs, "figures": figures,
               "withheld_figures": withheld, "unindexed": unreadable,
               "reference_works": index_reference_works(refs),
               "index_version": _INDEX_VERSION, "source_signature": signature,
               "scope": "Navigation over sources/notes/figures and explicitly opened sources; not a complete project inventory or verification."}
    write_json(state, out_path, dossier)
    return dossier


def _index_text(dossier: dict, max_chars: int) -> str:
    lines = ["## 文档"]
    for d in dossier.get("docs", []):
        if d.get("doc_id"):
            lines.append(f"- {d['doc_id']}: {d['path']}（{d['chars']} 字符，{d['sections']} 节，{d['tables']} 表，{d['refs']} 篇文献）")
        else:
            lines.append(f"- （重复，同 {d.get('duplicate_of')}）{d['path']}")
    lines.append("\n## 条目（id | 类型 | 标题 | 字符数）")
    for e in dossier.get("entries", {}).values():
        if e["kind"] == "section":
            lines.append(f"- {e['id']} | 节 | {e.get('path_titles') or e.get('heading')} | {e.get('chars', 0)}")
        elif e["kind"] == "table":
            lines.append(f"- {e['id']} | 表 | 在「{e.get('heading')}」下，{e.get('rows')} 行 | {e.get('chars', 0)}")
    n_refs = len(dossier.get("refs", []))
    with_doi = sum(1 for r in dossier.get("refs", []) if r.get("doi") or r.get("arxiv"))
    lines.append(f"\n## 参考文献：{n_refs} 条，其中 {with_doi} 条带 DOI/arXiv（用 part='refs' 取全文）")
    lines.append(f"## 图文件：{len(dossier.get('figures', []))} 个（用 part='figures' 取清单）")
    if dossier.get("withheld_figures"):
        lines.append(f"## 不能当真图用的图：{len(dossier['withheld_figures'])} 个（part='figures' 末尾有原因与修法）")
    lines.append("\n## 未自动索引（原件仍可直接读取）")
    for item in dossier.get("unindexed", []):
        path = item["path"]
        note = ("ZIP 不是文本。若这是用户指定的 LaTeX 工程或模板，直接调用 "
                f"configure_manuscript_project(source_path={path!r})"
                if Path(path).suffix.lower() == ".zip" else item["reason"])
        lines.append(f"- {path}: {note}")
    lines.append("索引不证明主张成立；用 read_writing_source 或 read_file 核查原件。")
    return clip("\n".join(lines), max_chars)


def _reference_text(ref: dict, *, details: bool = False) -> str:
    location = f"{ref['path']}#{ref['locator']}"
    if ref.get("table"):
        location += f" ({ref['table']})"
    text = f"- {ref['id']} [{ref['num']}] {ref['text']} · {location}"
    if ref.get("work_id"):
        text += f" · {ref['work_id']}"
    elif ref.get("doi"):
        text += f" (doi:{ref['doi']})"
    if ref.get("arxiv"):
        text += f" (arXiv:{ref['arxiv']})"
    if details:
        text += f" · SHA-256 {ref['source_sha256']}"
        if "schema_version" in ref:
            text += f" · schema_version={ref['schema_version']}"
    if reported := ref.get("source_reported"):
        preview = reported if details else {k: reported[k] for k in ("reading_state", "topic") if k in reported}
        if preview:
            text += " · 来源自述（未独立核验）" + json.dumps(preview, ensure_ascii=False)
    return text


async def _dossier_payload(state: Any, part: str = "index", ids: list[str] | None = None,
                        query: str = "", max_chars: int = 24000, rebuild: bool = False,
                        **_: Any) -> dict:
    dossier = build_dossier(state, force=bool(rebuild))
    def register_sources(selected: list[dict]) -> None:
        root = worktree_root(state)
        if not root:
            return
        docs = {d.get("doc_id"): d.get("path") for d in dossier.get("docs", [])}
        paths = state.hook_state.setdefault("writing_evidence_paths", [])
        for entry in selected:
            path = entry.get("path") or docs.get(entry.get("doc"))
            if path:
                state.files_read.add(str((root / path).resolve()))
                if path not in paths:
                    paths.append(path)
    max_chars = max(2000, min(int(max_chars or 24000), 60000))
    if part == "index":
        return {"status": "success", "index": _index_text(dossier, max_chars)}
    if part == "refs":
        refs = dossier.get("refs", [])
        register_sources(refs)
        text = "\n".join(_reference_text(r) for r in refs)
        return {"status": "success", "refs": clip(text, max_chars), "count": len(refs),
                "work_count": len(dossier.get("reference_works", {})),
                "scope": "Work count uses stable identifiers only. Read entries by ID for source-reported checks."}
    if part == "figures":
        text = "\n".join(f"- {f['id']} {f['path']} ({f['format']}, {f['bytes']} B)" + (f" · 图题：{f['caption']}" if f.get("caption") else "")
                         for f in dossier.get("figures", []))
        withheld = dossier.get("withheld_figures") or []
        if withheld:   # #1200（框架侧代改，owner: qinp）：没过完整性校验的图，说清哪张、为什么、怎么修
            text += "\n\n## 不能当真图用（不在上面的清单里，提纲不能引用）\n" + "\n".join(f"- {w['message']}" for w in withheld)
        return {"status": "success", "figures": clip(text, max_chars), "count": len(dossier.get("figures", [])),
                "withheld": len(withheld)}
    if part == "search":
        q = (query or "").strip()
        if not q:
            return {"status": "error", "error": "search 需要 query"}
        hits = []
        for e in dossier.get("entries", {}).values():
            t = e.get("text") or ""
            i = t.find(q)
            if i >= 0:
                register_sources([e])
                hits.append(f"- {e['id']}（{e.get('heading') or e['kind']}）…{t[max(0, i-120):i+200].replace(chr(10), ' ')}…")
        return {"status": "success", "hits": clip("\n".join(hits) or "（无命中）", max_chars), "n": len(hits)}
    if part == "entries":
        ids = [str(x) for x in (ids or []) if str(x).strip()]
        if not ids:
            return {"status": "error", "error": "entries 需要 ids 列表"}
        chunks, missing = [], []
        for i in ids:
            e = dossier.get("entries", {}).get(i)
            if not e:
                missing.append(i)
                continue
            register_sources([e])
            head = f"### {i} · {e.get('path_titles') or e.get('heading') or e['kind']}"
            body = _reference_text(e, details=True) if e["kind"] == "reference" else e.get("text") or ""
            chunks.append(head + "\n" + body)
        text = "\n\n".join(chunks)
        return {"status": "success", "entries": clip(text, max_chars), "missing": missing,
                "total_chars": len(text)}
    return {"status": "error", "error": "part 只能是 index / entries / search / refs / figures"}


async def _read_dossier(state: Any, **kwargs: Any) -> dict:
    from shared.lib.external_content import frame_payload
    return frame_payload(await _dossier_payload(state, **kwargs), via="resources", source="project writing dossier")


register_tool(
    ToolDefinition(
        name="read_dossier",
        description=(
            "读证据卷宗。卷宗由框架从用户材料（sources/）与外来件（notes/）机械拆出：节、表、"
            "图引用、参考文献、图文件，每条有 id。先 part='index' 看目录，再 part='entries' 按 id 取正文，"
            "part='refs' 按标识列出参考文献与来源位置，按 id 读取来源自述的核查记录。part='figures' 取图文件清单，part='search' 按关键词找。"
            "这是导航，不是验证结论；也可直接读项目原件。提纲 evidence 可用条目 id 或现存项目路径#定位。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "part": {"type": "string", "enum": ["index", "entries", "search", "refs", "figures"]},
                "ids": {"type": "array", "items": {"type": "string"}},
                "query": {"type": "string"},
                "max_chars": {"type": "integer"},
                "rebuild": {"type": "boolean"},
            },
            "required": ["part"],
        },
        allowed_node_types=["writing"],
        replayable_read=True,
    ),
    _read_dossier,
)
