"""Compile the author's current TeX project and return factual diagnostics."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from core.tool_registry import ToolDefinition, register_tool
from nodes.writing.renderers import render_template

from .w_brief import load_brief, load_outline, mechanical_clauses
from .w_common import (
    bib_keys,
    clip,
    load_genre,
    manuscript_dir,
    paper_dir,
    render_dir,
    read_json,
    worktree_root,
    write_json,
    checked_write_path,
    ensure_directory,
    write_text,
    copy_file,
)
from .w_dossier import build_dossier
from .w_project import (capture_compilation_inputs, compile_source_snapshot,
                        project_bibliography_sources, project_source_paths,
                        project_spec, project_tex_sources)

_EMPTY_REF_PATTERNS = [
    (r"第\s+节", "第 节"), (r"第\s*节的", "第节的"), (r"(?<![图表])图\s+(?=[所与和、，。])", "图 所示"),
    (r"表\s+(?=[所与和、，。])", "表 所示"), (r"\?\?", "??"), (r"\[\?\]", "[?]"),
]


def _tex_escape(s: str) -> str:
    return s.replace("&", r"\&").replace("%", r"\%").replace("_", r"\_")


def _authors_block(brief: dict) -> str:
    authors = brief.get("authors") or []
    if not authors:
        return ""
    parts = []
    for a in authors:
        if isinstance(a, dict):
            name = _tex_escape(str(a.get("name", "")))
            aff = a.get("affiliation")
            parts.append(name + (rf"\thanks{{{_tex_escape(str(aff))}}}" if aff else ""))
        else:
            parts.append(_tex_escape(str(a)))
    return r" \and ".join(parts)


async def _convert_svg(state: Any, src: Path, dst_pdf: Path) -> dict:
    """Fixed converters use the ordinary scoped process owner, never host exec."""
    from core.sandbox import SandboxLimits
    from shared.lib.cancellable_subprocess import spawn_and_wait, process_tree_receipt
    from .w_claims import _resolve_source

    source = _resolve_source(state, str(src))
    destination = checked_write_path(state, dst_pdf)
    ensure_directory(state, destination.parent)
    from core.execution_target import current
    source_arg, destination_arg = str(source), str(destination)
    wsl = current().kind == "wsl"
    if wsl:
        from core.isolation import target_paths
        source_arg = target_paths().to_linux(source)
        destination_arg = target_paths().to_linux(destination)
    commands = (("rsvg-convert", ["-f", "pdf", "-o", destination_arg, source_arg]),
                ("inkscape", [source_arg, "--export-type=pdf", f"--export-filename={destination_arg}"]))
    errors = []
    for executable, arguments in commands:
        program = executable if wsl else shutil.which(executable)
        if not program:
            continue
        status, rc, stdout, stderr = await spawn_and_wait(
            program, *arguments, state=state, timeout=60, cwd=str(destination.parent),
            # The isolated process may not see host temporary paths unless declared.
            writable_roots=[destination.parent],
            readonly_roots=[Path(state.root).resolve(), source],
            network_access=False, sandbox_home="own",
            sandbox_limits=SandboxLimits(memory_bytes=1024**3, cpus=1, pids=32,
                walltime_seconds=60, storage_bytes=256*1024**2, output_bytes=1024**2))
        if status == "unknown":
            return {"status": "unknown", "outcome": "unknown", "do_not_resubmit": True,
                "safe_to_retry": False, "execution_outcome": "unconfirmed", "returncode": None,
                "process_tree_receipt": process_tree_receipt(stderr), "conversion_path": str(destination),
                "error": "SVG conversion process cleanup is unconfirmed; retain the original owner"}
        if status == "cancelled":
            return {"status": "cancelled", "returncode": rc, "conversion_path": str(destination),
                    "error": "SVG conversion was cancelled"}
        if status == "done" and rc == 0 and destination.is_file():
            # Revalidate the real target before consuming its bytes. The argv and
            # writable mount were already bound to the same canonical target.
            checked_write_path(state, destination)
            if destination.read_bytes().startswith(b"%PDF-"):
                return {"status": "success", "path": str(destination), "converter": executable}
        errors.append({"converter": executable, "status": status, "returncode": rc,
                       "stderr": stderr.decode("utf-8", errors="replace")[-1500:]})
    return {"status": "error", "error": "No scoped SVG converter produced a PDF", "attempts": errors}


async def _stage_figures(state: Any, outline: dict | None, *, refresh_figures: bool = False,
                   auto_layout: bool = False) -> dict:
    """把提纲里用到的图从卷宗位置复制到 manuscript/figures/（svg 转 pdf）。"""
    root = worktree_root(state)
    dossier = build_dossier(state)
    by_id = {f["id"]: f for f in dossier.get("figures", [])}
    by_path = {f["path"]: f for f in dossier.get("figures", []) if f.get("path")}
    by_name = {f["name"]: f for f in dossier.get("figures", [])}
    for f in dossier.get("figures", []):
        by_name.setdefault(f["name"].rsplit(".", 1)[0], f)   # 不带后缀也认（优先 pdf，字典序）
    mdir = manuscript_dir(state)
    from .w_deliver import file_sha
    cache_path = paper_dir(state) / "figure_staging.json"
    cache = read_json(cache_path) or {}
    source_paths = state.hook_state.setdefault("writing_figure_source_paths", [])
    staged, missing, converted, preserved, unstaged_external = [], [], [], [], []

    def author_owns(source: Path, destination: Path, *, converted_svg: bool = False) -> bool:
        if refresh_figures or not destination.is_file() or source.resolve() == destination.resolve():
            return False
        old = cache.get(str(destination)) or {}
        current = file_sha(destination)
        if old:
            changed = current != old.get("staged_sha256")
        else:
            changed = converted_svg or current != file_sha(source)
        if changed:
            preserved.append(destination.name)
        return changed
    wanted = []
    for f in (outline or {}).get("figures") or []:
        src = f.get("file") or f.get("source")
        if src and src != "planned":
            wanted.append(src)
    # 也把 sections 里 includegraphics 引用的文件收进来
    for p in (mdir / "sections").glob("*.tex"):
        for g in re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]*)\}", p.read_text(encoding="utf-8")):
            wanted.append(g.split("/")[-1])
    for src in dict.fromkeys(wanted):
        norm_src = str(src).replace("\\", "/").lstrip("./")
        f = (
            by_id.get(src)
            or by_path.get(norm_src)
            or by_name.get(src)
            or by_name.get(Path(src).name)
            or by_name.get(Path(src).stem)
        )
        if not f or root is None:
            # 已在 figures/ 目录里的也算
            if (mdir / "figures" / Path(src).name).is_file():
                staged.append(Path(src).name)
            elif root is not None and not Path(src).is_absolute() and ".." not in Path(src).parts and (root / norm_src).is_file():
                # File exists in the project worktree (e.g. experiments/diag.png)
                # but is outside indexed publication figures (#1476): report it
                # distinctly rather than misleadingly calling it missing.
                unstaged_external.append({
                    "path": norm_src,
                    "reason": "exists_outside_indexed_publication_figures",
                    "hint": "This file exists in the worktree (e.g., an experiment diagnostic plot) and was not auto-staged as a publication figure. Request a publication figure via request_figures or explicitly import/copy a vetted source figure.",
                })
            else:
                missing.append(src)
            continue
        s = root / f["path"]
        if str(s.resolve()) not in source_paths:
            source_paths.append(str(s.resolve()))
        if f["format"] == "svg":
            dst = mdir / "figures" / (Path(f["name"]).stem + ".pdf")
            if author_owns(s, dst, converted_svg=True):
                staged.append(dst.name)
                continue
            entry = cache.get(str(dst)) or {}
            if (not dst.is_file() or entry.get("source_sha256") != file_sha(s)
                    or entry.get("staged_sha256") != file_sha(dst)):
                conversion = await _convert_svg(state, s, dst)
                if conversion.get("status") in {"unknown", "cancelled", "pause"} or conversion.get("outcome") == "unknown":
                    return conversion
                if conversion.get("status") == "success":
                    converted.append(dst.name)
                else:
                    missing.append(f"{src}（svg 转 pdf 失败）")
                    continue
            cache[str(dst)] = {"source_sha256": file_sha(s), "staged_sha256": file_sha(dst)}
            staged.append(dst.name)
        else:
            dst = mdir / "figures" / f["name"]
            if author_owns(s, dst):
                staged.append(dst.name)
                continue
            if file_sha(s) != file_sha(dst):
                copy_file(state, s, dst)
            cache[str(dst)] = {"source_sha256": file_sha(s), "staged_sha256": file_sha(dst)}
            staged.append(dst.name)
    # SVG conversion has a concrete source. A same-stem PDF alone proves no
    # relationship to a PNG selected by the author; preserve that explicit choice.
    write_json(state, cache_path, cache)
    rewritten = []
    for p in (mdir / "sections").glob("*.tex"):
        t = p.read_text(encoding="utf-8")
        t2 = re.sub(r"(\\includegraphics(?:\[[^\]]*\])?\{[^}]*?)\.svg\}", r"\1.pdf}", t)
        # 高度兜底：没写 height 的加 height=0.8\textheight,keepaspectratio（iter6 实测：竖长条图把图题挤出页面）
        def _cap_height(m: "re.Match[str]") -> str:
            opts = m.group(1) or ""
            if "height" in opts:
                return m.group(0)
            extra = "height=0.8\\textheight,keepaspectratio"
            opts = f"{opts},{extra}" if opts else extra
            return f"\\includegraphics[{opts}]{{{m.group(2)}}}"
        if auto_layout:
            t2 = re.sub(r"\\includegraphics(?:\[([^\]]*)\])?\{([^}]*)\}", _cap_height, t2)
        if t2 != t:
            write_text(state, p, t2)
            rewritten.append(p.name)
    return {"staged": staged, "missing": missing, "converted": converted,
            "unstaged_external_figures": unstaged_external,
            "svg_rewritten_in": rewritten, "preserved_author_figures": preserved,
            "auto_layout": auto_layout}


_TABULAR_RE = re.compile(r"(\\begin\{tabular\}.*?\\end\{tabular\})", re.S)


def _fit_tables(state: Any, mdir: Path) -> int:
    """表格超出版心是排版问题，不是作者的问题：所有 tabular 机械包进 adjustbox 限宽（幂等）。"""
    n = 0
    for p in (mdir / "sections").glob("*.tex"):
        t = p.read_text(encoding="utf-8")
        if "\\begin{adjustbox}" in t:
            continue
        t2, k = _TABULAR_RE.subn(r"\\begin{adjustbox}{max width=\\linewidth}\1\\end{adjustbox}", t)
        if k:
            write_text(state, p, t2)
            n += k
    return n


def _assemble(state: Any, brief: dict, genre: dict, *, rebuild_main: bool = False,
              auto_layout: bool = False) -> Path:
    mdir = manuscript_dir(state)
    if auto_layout:
        _fit_tables(state, mdir)
    renderer = (genre["structure"].get("renderer") or "zh_article")
    variants = genre["structure"].get("variants") or {}
    parts = (variants.get(brief.get("structure_variant") or "", {}).get("parts")
             or genre["structure"].get("default_parts") or genre["structure"].get("required_parts") or [])
    planned = (load_outline(state) or {}).get("parts") or []
    if planned:
        parts = [str(p.get("id") or "") if isinstance(p, dict) else str(p) for p in planned]
    if len(parts) != len(set(parts)) or any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,79}", p) for p in parts):
        raise ValueError("outline.parts 包含重复或不安全的部件 id")
    includes = []
    for pid in parts:
        if pid in {"abstract", "appendix"}:
            continue
        if (mdir / "sections" / f"{pid}.tex").is_file():
            includes.append(rf"\input{{sections/{pid}}}")
    appendix = r"\appendix" + "\n" + r"\input{sections/appendix}" if (mdir / "sections" / "appendix.tex").is_file() else ""
    if not (mdir / "sections" / "abstract.tex").is_file():
        write_text(state, mdir / "sections" / "abstract.tex", "")
    if not (mdir / "refs.bib").is_file():
        write_text(state, mdir / "refs.bib", "")
    # A genre selects structure; the brief owns the manuscript language.
    # Keep one template instead of forking the complete article scaffold by locale.
    language = (brief.get("language") or {}).get("body") or (
        genre["structure"].get("language") or {}).get("body", "zh")
    tmpl = render_template(renderer, language)
    main = (tmpl.replace("<<TITLE>>", _tex_escape(brief.get("title") or ""))
            .replace("<<AUTHORS>>", _authors_block(brief))
            .replace("<<SECTIONS>>", "\n".join(includes))
            .replace("<<APPENDIX>>", appendix))
    path = mdir / "main.tex"
    previous = read_json(render_dir(state) / "render_report.json") or {}
    generated = (state.hook_state.get("writing_generated_main_sha256")
                 or previous.get("generated_main_sha256"))
    current = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    template_sha = hashlib.sha256(main.encode("utf-8")).hexdigest()
    if path.is_file() and not rebuild_main and current not in {generated, template_sha}:
        state.hook_state["writing_main_source_mode"] = "author"
        state.hook_state["writing_generated_main_sha256"] = generated
        return path
    write_text(state, path, main)
    state.hook_state["writing_main_source_mode"] = "generated"
    state.hook_state["writing_generated_main_sha256"] = template_sha
    return path


def pdf_page_boundary_text(pdf):
    """Locate printed text objects outside the PDF page box, independently of a vision opinion."""
    examined, findings = [], []
    remaining = 250000
    try:
        import pypdfium2 as pdfium
        with pdfium.PdfDocument(str(pdf)) as document:
            total = len(document)
            for number in range(1, min(total, 160) + 1):
                page = document[number - 1]
                textpage = None
                try:
                    left, bottom, right, top = page.get_bbox()
                    textpage = page.get_textpage()
                    count = textpage.count_chars()
                    if count > remaining:
                        break
                    remaining -= count
                    outside, sample = 0, []
                    for index in range(count):
                        x0, y0, x1, y1 = textpage.get_charbox(index)
                        if x0 <= right + 1 and x1 >= left - 1 and y0 <= top + 1 and y1 >= bottom - 1:
                            continue
                        char = textpage.get_text_range(index, 1)
                        if not char.strip():
                            continue
                        outside += 1
                        if len(sample) < 80:
                            sample.append(char)
                    examined.append(number)
                    if outside:
                        findings.append({"page": number, "outside_characters": outside,
                            "sample": "".join(sample), "page_box": [left, bottom, right, top]})
                finally:
                    if textpage is not None:
                        textpage.close()
                    page.close()
        return {"pages_examined": examined, "total_pages": total, "findings": findings,
                "note": "These text objects are wholly outside the page box. Compare their source with the actual image; intentionally cropped artwork may contain off-page labels. In-page clipping and image-only text are not measured."}
    except Exception as exc:
        return {"pages_examined": examined, "findings": findings, "error": f"{type(exc).__name__}: {exc}"}


def _printed_key(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def omitted_percentage_prose(sources, pages: list[str]) -> list[dict]:
    """Locate a printed prefix whose apparent percentage comments out the rest of its TeX line."""
    printed = [_printed_key(page) for page in pages]
    findings = []
    for name, text in sources:
        if "%" not in text:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            # Only the first TeX comment on a line affects the output. An
            # escaped percent and a double backslash before % differ in TeX.
            comment = re.search(r"(?<!\\)(?:\\\\)*%", line)
            if not comment:
                continue
            pos = comment.end() - 1
            if not pos or not line[pos - 1].isdigit():
                continue
            before = line[max(0, pos - 180):pos]
            after = re.match(r"\s*([^\W\d_][^\\{}%$]*)", line[pos + 1:pos + 181])
            if not after:
                continue
            # Arithmetic and TeX markup can precede the percent. Preserve
            # context across punctuation such as the '=' in a printed fraction.
            key = _printed_key(before)[-36:]
            suffix = _printed_key(after[1])[:24]
            if len(key) < 6 or len(suffix) < 8:
                continue
            for length in (36, 20, 12, 8, 6):
                prefix = key[-length:]
                matches = [idx for idx, page in enumerate(printed) if prefix in page]
                if matches:
                    break
            if len(matches) != 1:
                continue  # An ambiguous prefix cannot identify the printed location.
            idx = matches[0]
            continuation = printed[idx] + (printed[idx + 1][:80] if idx + 1 < len(printed) else "")
            if printed[idx].count(prefix) != 1 or prefix + suffix in continuation:
                continue
            # Only the first comment has a physical page location. Further
            # apparent numeric percentages on the swallowed line may become
            # the next cutoff when that first one is repaired.
            columns = [pos + 1] + [
                m.start() + 1 for m in re.finditer(r"(?<=\d)%", line)
                if m.start() > pos]
            findings.append({"path": name, "line": number, "column": pos + 1, "page": idx + 1,
                             "printed_prefix": before.strip()[-80:], "source_after_percent": after[1].strip()[:105],
                             "numeric_percent_columns_to_inspect": columns[:32],
                             "source_line_ending": line[pos + 1:].strip()[-120:],
                             "note": "The first indicated % begins a TeX comment and the following source prose is absent from the page. Inspect the entire source line for intended literal percentages and verify its closing words in the recompiled PDF."})
            if len(findings) >= 16:
                return findings
    return findings


def _compiled_contents(root: Path, manifest: dict, suffix: str):
    for entry in manifest.get("files", []):
        name = entry["path"]
        if not name.lower().endswith(suffix):
            continue
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            continue
        try:
            if suffix == ".pdf" and path.stat().st_size > 8_000_000:
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if "sha256:" + hashlib.sha256(raw).hexdigest() == entry.get("sha256"):
            yield name, raw


def _compiled_arithmetic_locations(root: Path, manifest: dict, tex: list, arithmetic: dict):
    """Locate literal printed expressions in the compiled TeX or embedded PDF artwork."""
    rows = (arithmetic["findings"] + arithmetic["denominator_questions"]
            + arithmetic.get("order_findings", []) + arithmetic.get("order_questions", []))
    if not rows:
        return
    def compact(value):
        return re.sub(r"\s+", "", value.translate(str.maketrans({"∶": ":", "：": ":"})))

    locations = {compact(row["expression"]): [] for row in rows}
    literals = "|".join(re.escape(key) for key in sorted(locations, key=len, reverse=True))
    pattern = re.compile(r"(?<![\d.])(?:" + literals + r")(?!\d|\.\d|%)")

    def locate(text, location):
        for match in pattern.finditer(compact(text)):
            hits = locations[match[0]]
            if location not in hits and len(hits) < 8:
                hits.append(location)

    for name, source in tex:
        for number, line in enumerate(source.splitlines(), 1):
            line = re.split(r"(?<!\\)(?:\\\\)*%", line, maxsplit=1)[0]
            if "=" in line:
                locate(line.replace(r"\%", "%").replace("$", "").replace("{:}", ":"),
                       {"path": name, "line": number})
    try:
        import pypdfium2 as pdfium
    except ImportError:
        pdfium = None
    if pdfium is not None:
        from itertools import islice
        for name, raw in islice(_compiled_contents(root, manifest, ".pdf"), 24):
            try:
                with pdfium.PdfDocument(raw) as doc:
                    for idx in range(min(len(doc), 4)):
                        page = doc[idx]
                        text_page = page.get_textpage()
                        locate(text_page.get_text_bounded(), {"path": name, "asset_page": idx + 1})
                        text_page.close()
                        page.close()
            except (OSError, ValueError, pdfium.PdfiumError):
                continue
    for row in rows:
        if hits := locations[compact(row["expression"])]:
            row["matching_compiled_locations"] = hits


def _pdf_pages(pdf: Path) -> list[str]:
    try:
        r = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, timeout=120)
        if r.returncode == 0 and r.stdout:
            pages = r.stdout.split("\f")
            if len(pages) > 1 and not pages[-1].strip():
                pages.pop()  # Poppler terminates the last physical page with a form feed.
            return pages
    except Exception:  # noqa: BLE001
        pass
    try:
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(pdf))
        return [doc[i].get_textpage().get_text_range() for i in range(len(doc))]
    except Exception:  # noqa: BLE001
        return []


def _log_text(state: Any, output_name: str) -> str:
    from core import paths
    try:
        scratch = paths.latex_scratch_dir(state, output_name=output_name)
        for cand in (scratch / "main.log", scratch / f"{output_name}.log"):
            if cand.is_file():
                return cand.read_text(encoding="utf-8", errors="replace")
        logs = sorted(scratch.rglob("*.log"), key=lambda p: p.stat().st_mtime)
        return logs[-1].read_text(encoding="utf-8", errors="replace") if logs else ""
    except Exception:  # noqa: BLE001
        return ""


def _printed_vector_labels(pdf):
    """Measure embedded PDF form text after all placement/rotation matrices, in page points."""
    if not pdf or not Path(pdf).is_file():
        return []
    import ctypes
    from math import hypot, isfinite
    try:
        import pypdfium2 as pdfium
        from pypdfium2 import raw

        def collect(obj, basis, sizes, budget, depth=0):
            budget[0] -= 1
            if budget[0] < 0 or depth > 16:
                raise ValueError("Complex embedded artwork: use visual inspection")
            matrix = raw.FS_MATRIX()
            if not raw.FPDFPageObj_GetMatrix(obj, ctypes.byref(matrix)):
                return
            a, b, c, d = basis
            v = (a*matrix.a + c*matrix.b, b*matrix.a + d*matrix.b,
                 a*matrix.c + c*matrix.d, b*matrix.c + d*matrix.d)
            kind = raw.FPDFPageObj_GetType(obj)
            if kind == raw.FPDF_PAGEOBJ_TEXT:
                size = ctypes.c_float()
                if raw.FPDFTextObj_GetFontSize(obj, ctypes.byref(size)):
                    pt = size.value * hypot(v[2], v[3])
                    if isfinite(pt) and pt > 0:
                        sizes.append(pt)
            elif kind == raw.FPDF_PAGEOBJ_FORM:
                for i in range(raw.FPDFFormObj_CountObjects(obj)):
                    collect(raw.FPDFFormObj_GetObject(obj, i), v, sizes, budget, depth+1)

        result = []
        with pdfium.PdfDocument(str(pdf)) as doc:
            for n in range(len(doc)):
                page = doc[n]
                try:
                    for form in page.get_objects(filter=[raw.FPDF_PAGEOBJ_FORM], max_depth=1):
                        sizes = []
                        collect(form, (1, 0, 0, 1), sizes, [20000])
                        if sizes:
                            sizes.sort()
                            median = sizes[len(sizes)//2]
                            result.append({"page": n+1, "bounds_pdf_pt": list(form.get_bounds()),
                                           "median_text_pt": round(median, 2),
                                           "p10_text_pt": round(sizes[len(sizes)//10], 2),
                                           "measured": True, "passed": median >= 7})
                finally:
                    page.close()
        return result
    except (ImportError, AttributeError, OSError, ValueError, RuntimeError):
        return []  # Neither missing PDF support nor text converted to paths is proof of legibility.


def hard_lines(state: Any, pages: list[str], log_text: str, main_pdf: Path | None = None) -> dict:
    brief = load_brief(state) or {}
    mdir = manuscript_dir(state)
    source_files = project_tex_sources(state)
    whole = "\n".join(pages)
    norm = re.sub(r"\s+", "", whole)
    out: dict[str, Any] = {}
    # H1 标题块
    first = pages[0] if pages else ""
    lines = [l.strip() for l in first.splitlines() if l.strip()]
    before_abs = []
    for l in lines:
        if re.match(r"^(摘\s*要|Abstract)\b", l):
            break
        before_abs.append(l)
    title_norm = re.sub(r"\s+", "", brief.get("title") or "")
    # Restrict this observation to a complete sample byline in the printed header.
    # An anonymous journal byline and discussion of authorship in the body are legitimate.
    sample_name = r"(?:author (?:one|two|three|name)|(?:first|second|third) author)"
    sample_list = rf"\[?{sample_name}(?:\]?\s*(?:,\s*(?:and\s+)?|and\s+|&\s*)\[?{sample_name})*\]?[.*†‡]?"
    placeholders = [line for line in before_abs[:20] if re.fullmatch(sample_list, line, re.I)]
    out["H1_title_block"] = {"passed": bool(before_abs) and not placeholders
                            and (not title_norm or title_norm[:12] in norm[:600]),
                            "first_lines": lines[:3]}
    if placeholders:
        out["H1_title_block"].update(sample_byline=placeholders, page=1,
            hint="Confirm the author identities from the supplied material. If unavailable, keep missing attribution in the delivery notes and use the target's appropriate review byline.")
    # H2 is semantic review of unfinished work, not a vocabulary verdict.
    # H3 空引用 + 编译警告
    empty = []
    for i, p in enumerate(pages, start=1):
        for pat, label in _EMPTY_REF_PATTERNS:
            for m in re.finditer(pat, p):
                empty.append({"page": i, "pattern": label, "context": p[max(0, m.start()-25): m.end()+25].replace("\n", " ")})
    undefined_refs = re.findall(r"LaTeX Warning: Reference `([^']+)' on page", log_text)
    undefined_cites = re.findall(r"LaTeX Warning: Citation `([^']+)' on page", log_text)
    # 手写的「第 N 节」指向不存在的章节（模型不知道渲染后的编号）
    # 一级标题行：短行、编号后跟非数字；表格里的「40   …」也会长这样，所以只取从 1 起连续的那一段
    top_nums = {int(n) for n, rest in re.findall(r"^\s*(\d{1,2})\s{2,}([^\d\s][^\n]{0,30})$", whole, re.M)}
    max_sec = 0
    while (max_sec + 1) in top_nums:
        max_sec += 1
    bad_literal = []
    for i, p in enumerate(pages, start=1):
        for m in re.finditer(r"第\s*(\d{1,2})(?:\.(\d{1,2}))?\s*节", p):
            n = int(m.group(1))
            if max_sec and n > max_sec:
                bad_literal.append({"page": i, "text": m.group(0), "max_section": max_sec})
    # 把位置送到写手手里：每个未定义的 label / key 在哪个部件里被引用（iter9 实测写手改错了两次部件）
    def _where(pattern: str) -> list[str]:
        hits = []
        for p_ in source_files:
            if re.search(pattern, p_.read_text(encoding="utf-8")):
                hits.append(p_.stem)
        return hits
    undefined_ref_where = {lab: _where(r"\\(?:ref|eqref|autoref|cref|Cref|pageref)\{" + re.escape(lab) + r"\}")
                           for lab in sorted(set(undefined_refs))[:20]}
    undefined_cite_where = {k: _where(r"\\(?:cite|citep|citet|supercite|parencite|textcite)\{[^}]*\b" + re.escape(k) + r"\b")
                            for k in sorted(set(undefined_cites))[:20]}
    out["H3_references_resolved"] = {"passed": not (empty or undefined_refs or undefined_cites or bad_literal),
                                     "empty_in_pdf": empty[:20], "undefined_refs": sorted(set(undefined_refs))[:20],
                                     "undefined_refs_in_parts": undefined_ref_where,
                                     "undefined_cites": sorted(set(undefined_cites))[:20],
                                     "undefined_cites_in_parts": undefined_cite_where,
                                     "literal_section_out_of_range": bad_literal[:10],
                                     "hint": "用 edit_file 修改 *_in_parts 指向的实际稿件；label 被拆/改名后同步修改所有引用位置。"}
    # H4 图表编号连续且被引用
    def _seq(label: str) -> dict:
        nums = sorted({int(n) for n in re.findall(rf"{label}\s*(\d{{1,2}})(?![\d.])", whole)})
        cap_nums = sorted({int(n) for n in re.findall(rf"^\s*{label}\s*(\d{{1,2}})(?:[:：]|\s+\S)", whole, re.M)})
        contiguous = nums == list(range(1, len(nums) + 1)) if nums else True
        mentions = {n: len(re.findall(rf"{label}\s*{n}(?![\d.])", whole)) for n in cap_nums}
        unreferenced = [n for n, c in mentions.items() if c < 2]
        # 正文提到了「图 N」却没有「图 N ……」的图题行：浮动体没排出来（超页）或图题被挤出页外
        no_caption = [n for n in nums if n not in cap_nums]
        return {"numbers": nums, "captions": cap_nums, "contiguous": contiguous, "unreferenced": unreferenced,
                "no_caption": no_caption}
    figs = _seq(r"(?:图|\b[Ff]igure|\b[Ff]ig\.)")
    tabs = _seq(r"(?:表|\b[Tt]able)")
    out["H4_figures_tables"] = {"passed": figs["contiguous"] and tabs["contiguous"] and not figs["unreferenced"]
                                          and not tabs["unreferenced"] and not figs["no_caption"] and not tabs["no_caption"],
                                "figures": figs, "tables": tabs}
    # H5 参考文献：每篇被引用、每个 cite 都在 bib 里、bad 为空
    bib = "\n".join(path.read_text(encoding="utf-8") for path in project_bibliography_sources(state))
    keys = set(bib_keys(bib))
    for source in project_source_paths(state, suffixes={".tex", ".bbl"}):
        keys.update(re.findall(r"\\bibitem(?:\[[^\]]*\])?\s*\{([^}]+)\}", source.read_text(encoding="utf-8")))
    from .w_bib import (bibliography_issues, cited_bibliography_keys, cited_duplicate_works,
                        current_bibliography_check)
    used = cited_bibliography_keys(source_files, keys)
    check = current_bibliography_check(state)
    bad_keys, unchecked_keys = bibliography_issues(check, keys)
    bad, unchecked = set(bad_keys), set(unchecked_keys)
    ref_policy = (load_genre(brief["genre"])["structure"].get("references") or {}) if brief.get("genre") else {}
    min_refs = max(0, int(ref_policy.get("min_count") or 0))
    out["H5_bibliography"] = {"passed": len(keys) >= min_refs and not (used - keys) and not (keys - used) and not (bad & used),
                              "cited_duplicate_works": cited_duplicate_works(check, used),
                              "minimum_entries": min_refs,
                              "n_entries": len(keys), "n_cited": len(used & keys), "unknown_cites": sorted(used - keys)[:20],
                              "uncited": sorted(keys - used)[:20], "unresolvable_cited": sorted(bad & used)[:20],
                              "unchecked_cited": sorted(unchecked & used)[:20]}
    # H6 简报硬性要求（机械项）。验收按交付的 PDF 算：forbid 在正文、图题、矢量图内文字里命中都是命中
    # （iter5 实测：用户原图 svg 带 case6 标签被原样搬进稿子，正文干净、成品违约）。detail 指出命中在哪，
    # 在图里就得带 rename 约束重派图表服务。
    body_tex = "\n".join(p.read_text(encoding="utf-8") for p in source_files)
    body_visible = re.sub(r"%[^\n]*", "", body_tex)
    body_visible = re.sub(r"\\(?:includegraphics|label|ref|cite|input)\{[^}]*\}", " ", body_visible)
    mh_results = []
    for m in brief.get("must_haves") or []:
        if str(m.get("check")) != "mechanical":
            continue
        rule = m.get("rule")
        clauses = mechanical_clauses(rule)
        if not clauses:
            mh_results.append({"id": m.get("id"), "rule": rule, "passed": None,
                               "detail": "No supported mechanical check was supplied for this requirement."})
            continue
        ok, details = True, []
        # 复合规则：用 ; 分隔多条；require= 里用 , 分隔多个都必须出现的片段
        for clause in clauses:
            if clause.startswith("refs>="):
                n = int(re.sub(r"\D", "", clause) or 0)
                c_ok = len(used & keys) >= n
                details.append(f"cited={len(used & keys)} need>={n}")
            elif clause.startswith("forbid="):
                pat = clause[len("forbid="):]
                try:
                    in_body = re.findall(pat, body_visible)
                    in_pdf = re.findall(pat, whole)
                except re.error:
                    in_body, in_pdf = [x for x in [pat] if pat in body_visible], [x for x in [pat] if pat in whole]
                c_ok = not in_body and not in_pdf
                where = ""
                if not in_body and in_pdf:
                    hit_pages = sorted({i for i, pg in enumerate(pages, start=1) if re.search(pat, pg)})
                    where = f"（正文干净；命中在图内文字里，页 {hit_pages[:8]}：带 rename 约束重派图表服务重画，不能用带旧名字的图）"
                details.append(f"forbid {pat}: in_body={len(in_body)} in_pdf_total={len(in_pdf)}{where}")
            elif clause.startswith("require="):
                pats = [x.strip() for x in clause[len("require="):].split(",") if x.strip()]
                missing = []
                for pat in pats:
                    try:
                        present = bool(re.search(pat, body_visible)) or bool(re.search(pat, whole))
                    except re.error:
                        present = pat in body_visible or pat in whole
                    if not present:
                        missing.append(pat)
                c_ok = not missing
                details.append("require: all present" if c_ok else f"require missing: {missing}")
            ok = ok and c_ok
        mh_results.append({"id": m.get("id"), "rule": rule, "passed": ok, "detail": "; ".join(details)})
    observations = [r["passed"] for r in mh_results]
    passed = False if False in observations else (None if None in observations else True)
    out["H6_must_haves"] = {"passed": passed, "results": mh_results}
    # H7 版面：超出版心的行（表格超宽是常见形态）不得超过 15pt
    overs = [float(x) for x in re.findall(r"Overfull \\hbox \((\d+(?:\.\d+)?)pt too wide", log_text)]
    bad_overs = [x for x in overs if x > 15.0]
    where = re.findall(r"Overfull \\hbox \((\d+(?:\.\d+)?)pt too wide\) (?:in (?:paragraph|alignment) at lines (\d+--\d+)|detected at line (\d+))", log_text)
    too_large = re.findall(r"Float too large for page by ([\d.]+)pt on input line (\d+)", log_text)
    out["H7_layout"] = {"passed": not bad_overs and not too_large, "overfull_gt15pt": len(bad_overs),
                        "worst_pt": max(overs) if overs else 0,
                        "locations": [f"{w[0]}pt @ lines {w[1] or w[2]}" for w in where if float(w[0]) > 15.0][:8],
                        "floats_too_large": [f"{a}pt @ line {b}" for a, b in too_large][:6],
                        "hint": "超宽多半是表格：减列、缩位数、长文字列用 p{}、整表 \\small，或拆表。"
                                "浮动体超页多半是竖长条的图（六面板竖着堆）：让图表服务按 3×2 横排重画，或拆成多张图。"}
    # H8 图内文字语言：简报说图内英文，就不许图里出现中日韩文字（从图 PDF 的矢量文字机械抽）
    lang_fig = str(((brief.get("language") or {}).get("figures")) or "").lower()
    fig_lang_hits: list[dict] = []
    if lang_fig == "en":
        root = worktree_root(state)
        # 只查稿子里实际 \includegraphics 的文件（暂存目录里会留下换掉的旧图，iter7 实测被旧图误判）
        used_stems = set()
        for p_ in source_files:
            for g in re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]*)\}", p_.read_text(encoding="utf-8")):
                used_stems.add(Path(g).stem)
        for f in sorted((mdir / "figures").glob("*")):
            if f.stem not in used_stems:
                continue
            cand = f if f.suffix.lower() == ".pdf" else None
            if cand is None and root is not None:
                alt = list((root / "figures").glob(f.stem + ".pdf"))
                cand = alt[0] if alt else None
            if cand is None or not cand.is_file():
                continue
            try:
                txt = subprocess.run(["pdftotext", str(cand), "-"], capture_output=True, text=True, timeout=60).stdout
            except Exception:  # noqa: BLE001
                continue
            cjk = re.findall(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", txt)
            if cjk:
                sample = re.findall(r"[\u4e00-\u9fff]{2,}", txt)[:6]
                fig_lang_hits.append({"file": f.name, "cjk_chars": len(cjk), "sample": sample})
    out["H8_figure_text_language"] = {"passed": not fig_lang_hits, "policy": lang_fig or "unspecified",
                                      "hits": fig_lang_hits[:10],
                                      "hint": "图内文字要英文：带着具体文件与中文片段重派图表服务。"}
    # A vector's native font and \linewidth do not tell us its size on a two-column page.
    referenced = {Path(name).name for source in source_files for name in re.findall(
        r"\\includegraphics(?:\[[^\]]*\])?\{([^}]*)\}", source.read_text(encoding="utf-8"))}
    fig_leg = _printed_vector_labels(main_pdf) if referenced else []
    raster_ok = {Path(str(f.get("file") or f.get("source") or "")).stem
                 for f in (load_outline(state) or {}).get("figures") or [] if f.get("raster_ok")}
    for name in sorted(referenced):
        if Path(name).suffix.lower() in {".png", ".jpg", ".jpeg"}:
            fig_leg.append({"file": name, "measured": False, "passed": Path(name).stem in raster_ok,
                            "note": "Raster artwork needs actual image inspection."})
    measured = [f for f in fig_leg if f.get("measured")]
    unknown = bool(referenced) and not measured and not all(
        Path(n).suffix.lower() in {".png", ".jpg", ".jpeg"} for n in referenced)
    out["H9_figure_legibility"] = {
        "passed": False if any(f.get("passed") is False for f in fig_leg) else None if unknown else True,
        "figures": fig_leg, "scope": "Printed vector text. The 7 pt median is advisory, not publisher compliance.",
        "hint": "Compare the printed sizes with the requested minimum. Place wide artwork across columns if allowed; "
                "if it must fit one column, request artwork designed for that width. Do not shrink labels to fit."}
    # H10 作者源码里没有字体渲染不了的字：Unicode 数学字母（𝑇、𝐴）、U+FFFD、私用区。
    # 不拿 pdftotext 的 U+FFFD 判（iter6 实测：规范的 $T_B$ 数学斜体也会被抽成 U+FFFD，假阳性）；
    # 日志里的 Missing character 才是字体真缺字。
    moji = []
    for p in source_files:
        t = p.read_text(encoding="utf-8")
        for m in re.finditer(r"[\U0001D400-\U0001D7FF\ufffd\ue000-\uf8ff]", t):
            moji.append({"part": p.stem, "char": m.group(0), "codepoint": f"U+{ord(m.group(0)):04X}",
                         "context": t[max(0, m.start() - 30): m.end() + 20].replace("\n", " ")})
            if len(moji) > 12:
                break
    missing_chars = re.findall(r"Missing character: There is no (\S+) in font", log_text)
    out["H10_no_mojibake"] = {"passed": not moji and not missing_chars, "hits": moji[:12],
                              "missing_in_font": sorted(set(missing_chars))[:12],
                              "pdf_replacement_chars": sum(p.count("\ufffd") for p in pages),
                              "hint": "数学变量写成 $T_A$ 这种 LaTeX 数学，不要贴 Unicode 数学字母；missing_in_font 列的字换成字体有的写法。"}
    # H11 图文件与提纲图键一致（审读官看不见图，靠这道对账挡住张冠李戴）
    outline = load_outline(state) or {}
    dossier = read_json(paper_dir(state) / "dossier.json") or {}
    id_to_name = {f["id"]: f["name"] for f in dossier.get("figures", [])}
    by_key: dict[str, str] = {}
    for f in outline.get("figures") or []:
        src = f.get("file") or f.get("source")
        if src and src != "planned":
            by_key[str(f.get("key"))] = Path(id_to_name.get(src, src)).stem
    fig_issues: list[dict] = []
    seen_files: dict[str, str] = {}
    for p in source_files:
        t = p.read_text(encoding="utf-8")
        for env in re.finditer(r"\\begin\{figure\*?\}(.*?)\\end\{figure\*?\}", t, re.S):
            body = env.group(1)
            files = [Path(x).stem for x in re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]*)\}", body)]
            labels = re.findall(r"\\label\{([^}]*)\}", body)
            if files and not labels:
                fig_issues.append({"part": p.stem, "files": files, "issue": "图环境没有 \\label"})
            for lab in labels:
                want = by_key.get(lab)
                if want and files and want not in files:
                    fig_issues.append({"part": p.stem, "label": lab, "outline_file": want, "included": files,
                                       "issue": "文件与提纲里该图键的 source 不一致"})
            first = labels[0] if labels else ""
            for f_ in files:
                if f_ in seen_files and seen_files[f_] != first:
                    fig_issues.append({"part": p.stem, "file": f_, "issue": f"同一文件被两个图环境使用（{seen_files[f_]} 与 {first}）"})
                seen_files.setdefault(f_, first)
    out["H11_figure_files_match_outline"] = {"passed": not fig_issues, "issues": fig_issues[:10],
                                             "hint": "每个图环境要有 \\label；\\includegraphics 的文件必须是提纲里该图键的 source；"
                                                     "图题说的必须是文件里画的东西。改片段，或先改提纲。"}
    # H12 成品文字在印刷尺寸下 ≥7pt（被 adjustbox 缩过头的表、矢量图里的小字都在这里现形）
    small_pages: list[dict] = []
    if main_pdf is not None and main_pdf.is_file():
        try:
            bbox = subprocess.run(["pdftotext", "-bbox", str(main_pdf), "-"], capture_output=True, text=True, timeout=120).stdout
            for i, pg in enumerate(re.split(r"<page\b", bbox)[1:], start=1):
                hs = [float(d) - float(b) for _a, b, _c, d in
                      re.findall(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)"', pg)]
                small = [h for h in hs if 0.5 < h < 7.0]
                if len(small) >= 8:
                    small_pages.append({"page": i, "words_below_7pt": len(small), "min_pt": round(min(small), 1)})
        except Exception:  # noqa: BLE001
            pass
    out["H12_print_size"] = {"passed": not small_pages, "pages": small_pages[:10],
                             "hint": "两种来源：超宽的表被整体缩小（减列、缩位数、长文字列用 p{}、拆表，表格字号不得低于 7pt）；"
                                     "或矢量图里的小字（看 H9 同页的图，拆面板/加大字号后重派）。"}
    # Structural facts and explicit user constraints can block ready. The other
    # checks are observations for the actual author/reviewer, not independent
    # scientific or visual verdicts. Preserve their measurements and locations.
    blocking = {
        "H3_references_resolved": bool(undefined_refs or undefined_cites),
        "H6_must_haves": out["H6_must_haves"]["passed"] is False,
        "H10_no_mojibake": bool(missing_chars),
    }
    for key, value in out.items():
        if not key.startswith("H"):
            continue
        value["blocking"] = blocking.get(key, False)
        value["enforcement"] = ("user_requirement" if key == "H6_must_haves" else
                                "structural" if key in blocking else "advisory")
        value["assessment"] = "pass" if value.get("passed") else "finding"
    # Extra unused bibliography entries and genre quotas are harmless to the
    # citation graph. Availability/identity observations remain visible.
    h5 = out["H5_bibliography"]
    h5["passed"] = not h5["unknown_cites"] and not h5["unresolvable_cited"]
    h5["assessment"] = "pass" if h5["passed"] else "finding"
    h5["note"] = "Extra uncited entries and a genre reference quota do not invalidate a manuscript; actual citation support requires source review."
    out["H8_figure_text_language"]["hint"] = "Extracted CJK is a language observation. Check whether it is a required source label or an actual violation; do not redraw automatically."
    if out["H9_figure_legibility"]["passed"] is None:
        out["H9_figure_legibility"]["assessment"] = "unverified"
    out["H11_figure_files_match_outline"]["hint"] = "Check actual caption/content correspondence; reuse for a crop, inset or comparison can be valid. Outline mismatch is not itself proof of a wrong figure."
    out["H12_print_size"]["hint"] = "PDF word-box height is not the printed font size; examine actual page images before changing mathematics or layout."
    out["blocking_failures"] = [key for key, value in out.items()
                                if key.startswith("H") and value.get("blocking")]
    out["advisory_findings"] = [key for key, value in out.items()
                               if key.startswith("H") and not value.get("blocking") and not value.get("passed")]
    out["passed"] = not out["blocking_failures"]
    return out


def printed_workflow_observations(pages):
    """Locate visible implementation bookkeeping for the author's editorial judgment."""
    private_path = re.compile(r"(?i)(?:/(?:Users|home)/[^\s/]+/|\.research/(?:ledger|runtime)/|"
                              r"\.harness-framework/project-worktrees/|[a-z]:\\Users\\[^\s\\]+\\)")
    record_file = re.compile(r"(?i)\b[\w.-]*(?:audit|ledger|checkpoint|dispatch)[\w.-]*\.(?:jsonl?|ya?ml|log)\b")
    # TeX often prints the underscores in machine identifiers as spaces or line breaks.
    # Require a bookkeeping keyword and a file extension within a short identifier.
    spaced_record = re.compile(r"\b(?:ledger|audit|checkpoint|dispatch)(?:[ _-]+[\w-]+){1,4}\.(?:jsonl?|ya?ml|log)\b", re.I)
    status_counts = re.compile(r"\b\d+\s+(?:VERIFIABLE|PARTIAL|EVIDENCE[ _-]ABSENT)\s*[,;/]\s*"
                               r"(?:and\s+)?\d+\s+(?:VERIFIABLE|PARTIAL|EVIDENCE[ _-]ABSENT)\b")
    internals = re.compile(r"(?i)\b(?:worktrees?|run[_ -]ids?|runtime metadata|dispatch records?)\b")
    accounting = re.compile(r"(?i)\b(?:ledger|framework|self-check|checkpoint)\b")
    findings = []
    for number, text in enumerate(pages, 1):
        for paragraph in re.split(r"\n\s*\n", text):
            words = " ".join(paragraph.split())
            match = (private_path.search(words) or record_file.search(words) or spaced_record.search(words)
                     or status_counts.search(words))
            if not match and accounting.search(words):
                match = internals.search(words)
            if match:
                findings.append({"page": number, "passage": words[max(0, match.start()-65):match.end()+85]})
                break
    return findings


def printed_editorial_placeholders(pages):
    """Locate explicit author instructions visible in the manuscript itself."""
    pattern = re.compile(r"\[(?:[^\[\]]{0,110}?\bplaceholder\s*:|"
                         r"(?:insert|supply|enter)\s+(?:author|affiliation|funding|grant|repository|licen[cs]e)\b)"
                         r"[^\[\]]{0,260}\]", re.I)
    return [{"page": page, "text": match.group()} for page, text in enumerate(pages, 1)
            for match in pattern.finditer(" ".join(text.split()))]


async def recover_author_render(state):
    """Resume between a verified same-run compile and its manuscript registration."""
    from .w_deliver import manuscript_revision, read_report_observation, render_freshness

    render = read_report_observation(render_dir(state) / "render_report.json")
    if (render.get("render_run_id") != state.run_id or render.get("status") != "success"
            or not state.transcript_path.is_file()):
        return
    try:
        pdf = Path(render.get("pdf_path") or "").resolve()
        if (not pdf.is_relative_to(paper_dir(state).resolve()) or render_freshness(state, render)
                or render.get("source_manifest") != manuscript_revision(state)):
            return
    except (OSError, ValueError, KeyError, TypeError) as exc:
        state.append_transcript("writing_delivery_recovery_unavailable", error=str(exc))
        return
    latest = {}
    with state.transcript_path.open(encoding="utf-8") as stream:
        for line in stream:
            if '"writing_render"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("event") == "writing_render":
                latest = event
    if (latest.get("ok") and latest.get("render_run_id") == state.run_id
            and all(latest.get(key) == render.get(key) for key in ("source_revision", "pdf_sha256"))):
        await _checkpoint_author_render(state, render, recovering=True)
        delivery = render.get("compiled_preview")
        if delivery and delivery.get("status") != "success":
            state.append_transcript("writing_delivery_recovery_unavailable", delivery=delivery)


def _timed_review_handoff(state, subject, critique, preview, current):
    """Use this project's observed review time to schedule a fresh, changed reader copy."""
    from core.research_deadline import remaining

    left = remaining(state)
    if left is None or left <= 0 or preview.get("status") != "success":
        return None
    prior = subject["metadata"]
    if (not prior.get("pdf_sha256") or preview.get("pdf_sha256") == prior["pdf_sha256"]
            or not prior.get("source_revision") or preview.get("source_revision") == prior["source_revision"]):
        return None
    try:
        duration = (datetime.fromisoformat(critique["created_at"])
                    - datetime.fromisoformat(subject["created_at"])).total_seconds()
    except (KeyError, ValueError, TypeError):
        return None
    if duration < left:
        return None

    def passages(rows):
        return {row["sha256"] for row in rows if row.get("sha256") and
                (row.get("location") or {}).get("kind") in
                {"abstract", "conclusion", "formal_statement", "result_or_interpretation", "caption", "table"}}

    previous_passages = passages(prior.get("final_claim_targets") or [])
    current_passages = passages(current)
    if not previous_passages or not current_passages or current_passages == previous_passages:
        return None
    return {"prior_subject": subject.get("id"), "prior_critique": critique.get("id"),
            "observed_review_seconds": round(duration, 1), "remaining_work_seconds": round(left, 1),
            "new_passage_digests": len(current_passages - previous_passages),
            "removed_passage_digests": len(previous_passages - current_passages), "candidate_pdf": preview["pdf_sha256"]}


async def _checkpoint_author_render(state, report, *, recovering=False, prior_render=None):
    segment = state.hook_state.get("_node_work_segment") or {}
    stage = str(segment.get("stage", "")).partition(":")[0]
    author_stage = stage in {"author_draft", "author_revision", "layout_revision", "author_followup", "final_repair"}
    requested_pdf = (state.hook_state.get("_node_work_owner") or {}).get("requested_pdf")
    if report.get("status") != "success":
        return
    from nodes.writing.work_owner import delivery_plan, effective_scope, load_owner
    owner = load_owner(state)
    if owner:
        plan = delivery_plan(state, owner)
        outputs = plan.get("requested_outputs")
        if effective_scope(state, owner) != "complete_manuscript" or (outputs and "pdf" not in outputs):
            return
        # Pre-segment continuations can enter the ordinary render tool with
        # just their frozen owner. Respect an explicit current capability limit.
        if requested_pdf is None:
            requested_pdf = isinstance(outputs, list) and "pdf" in outputs
    if not (author_stage or requested_pdf):
        return
    from core.conversation_store import write_snapshot
    from .w_deliver import _source_bundle, file_sha, read_report_observation, read_native_critique
    from .w_delivery_snapshot import preserve_delivery
    from .w_project import manuscript_main

    # The compiler owns recoverable bytes. Only the author/export boundary
    # submits a manuscript and only a bound reviewer supplies an opinion.
    import zipfile
    try:
        bundle = _source_bundle(state, report["source_manifest"])
        snapshot, _ = preserve_delivery(state, {
            "source_manifest": report["source_manifest"], "source_revision": report["source_revision"],
            "source_path": str(manuscript_main(state)), "pdf_path": report["pdf_path"],
            "pdf_sha256": report["pdf_sha256"], "source_bundle_path": str(bundle),
            "source_bundle_sha256": file_sha(bundle)})
        root = worktree_root(state) or paper_dir(state).parent
        preview = {"kind": "compiled_preview", "status": "success", "run_id": state.run_id,
                   **{k: snapshot[k] for k in ("source_revision", "pdf_sha256", "source_bundle_sha256")},
                   **{k: str(root / snapshot[k]) for k in ("pdf_path", "source_path", "source_bundle_path")}}
        previous = read_report_observation(state.root / "writing_compiled_preview.json")
        if (previous.get("source_revision"), previous.get("pdf_sha256")) != (preview["source_revision"], preview["pdf_sha256"]):
            changes = {}
            if (previous and prior_render and prior_render.get("source_revision") == previous.get("source_revision")
                    and all(r.get("source_manifest", {}).get("dependency_mode") == "tex_recorder"
                            for r in (prior_render, report))):
                def figures(render):
                    return {row["path"]: row["sha256"] for row in (render.get("source_manifest") or {}).get("files", [])
                            if row.get("sha256") and Path(row["path"]).suffix.lower() in
                            {".pdf", ".png", ".svg", ".eps", ".jpg", ".jpeg"}}
                before, after = figures(prior_render), figures(report)
                changes = {"previous_revision": previous["source_revision"],
                           "changed_figure_files": sorted(path for path in before.keys() | after.keys()
                                                          if before.get(path) != after.get(path))}
            preview.update(changes)
            state.append_transcript("writing_preview_preserved", source_revision=preview["source_revision"],
                pdf_sha256=preview["pdf_sha256"], path=Path(preview["pdf_path"]).relative_to(root).as_posix(), **changes)
        else:
            preview.update({key: previous[key] for key in ("previous_revision", "changed_figure_files") if key in previous})
        write_snapshot(state.root / "writing_compiled_preview.json", preview)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, zipfile.BadZipFile) as exc:
        preview = {"kind": "compiled_preview", "status": "unavailable", "error": str(exc)}
    report["compiled_preview"] = preview
    if stage == "author_draft" or recovering:
        return

    review = read_report_observation(paper_dir(state) / "referee_report.json")
    critique_id, subject_id = review.get("critique_artifact_id"), review.get("subject_artifact_id")
    if not (critique_id and subject_id and review.get("reviewer_run_id")):
        return
    subject_record = state.read_artifact(subject_id) or {}
    subject = subject_record.get("metadata") or {}
    if subject.get("snapshot_for_run_id") != state.run_id:
        return
    actual = await read_native_critique(state, review["reviewer_run_id"], critique_id, subject_id)
    if actual.get("status") == "success":
        from .w_claims import build_final_claim_targets, repeated_revision_wording, revision_claim_readback
        current = build_final_claim_targets(state, render=report)
        previous = subject.get("final_claim_targets") or []
        report["revision_claim_readback"] = revision_claim_readback(
            current, previous,
            actual["native"].get("final_claim_checks") or [])
        report["revision_claim_readback"]["prior_critique_id"] = critique_id
        if stage == "author_revision" and requested_pdf:
            handoff = _timed_review_handoff(state, subject_record, actual["artifact"], preview, current)
            if handoff:
                report["timed_review_handoff"] = True
                report["review_schedule"] = handoff
                state.append_transcript("writing_timed_review_handoff", **handoff)
        if matches := repeated_revision_wording(current, previous):
            report["cross_section_revision"] = {"passages": matches, "meaning":
                "These passages retain wording or nearby numbers that changed elsewhere in the reviewed draft. "
                "Read each in context to decide whether it still makes the old inference. A text match is not a scientific finding."}



async def _render_manuscript(state: Any, rebuild_main: bool = False, auto_layout: bool = False,
                             refresh_figures: bool = False, **_: Any) -> dict:
    return await render_current(state, rebuild_main, auto_layout, refresh_figures)


async def render_current(state: Any, rebuild_main=False, auto_layout=False, refresh_figures=False,
                         *, checkpoint=True) -> dict:
    brief = load_brief(state) or {}
    genre = load_genre(brief["genre"]) if brief.get("genre") else {}
    outline = load_outline(state)
    mdir = manuscript_dir(state)
    project = project_spec(state)
    native = project["mode"] == "native"
    if native and (rebuild_main or auto_layout or refresh_figures):
        return {"status": "error", "error": "Scaffold rewrite options do not apply to a selected native project. Edit its actual source/assets, then render without these flags."}
    if native and not (mdir / project["main_tex"]).is_file():
        return {"status": "error", "error": "The selected manuscript main_tex no longer exists", "manuscript_project": project}
    existing_entry = (mdir / project["main_tex"]).is_file()
    if not native and not existing_entry and not brief:
        return {"status": "error", "error": "No actual main_tex to compile. Select an existing project entry or continue editing/exporting the source draft."}
    if not native and not existing_entry and not list((mdir / "sections").glob("*.tex")):
        return {"status": "error", "error": "No actual manuscript source to compile"}
    preserve_entry = native or (existing_entry and not brief)
    fig = ({"mode": project["mode"], "assets_preserved": True, "staged": [], "missing": []} if preserve_entry else
           await _stage_figures(state, outline, refresh_figures=refresh_figures, auto_layout=auto_layout))
    if fig.get("status") in {"unknown", "cancelled", "pause"} or fig.get("outcome") == "unknown":
        return fig
    try:
        if not preserve_entry:
            _assemble(state, brief, genre, rebuild_main=rebuild_main, auto_layout=auto_layout)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}
    from .w_deliver import capture_render_binding
    before_snapshot = compile_source_snapshot(state)
    from shared.tools.library.latex import _compile_latex, tex_errors
    output_name = "manuscript"
    res = await _compile_latex(state, source_dir=str(mdir), main_tex=project["main_tex"],
                               output_name=output_name, engine=project["engine"], timeout=420,
                               project_cwd=project["project_cwd"], record_dependencies=True)
    if (res.get("status") in {"unknown", "cancelled", "pause"}
            or res.get("outcome") == "unknown" or res.get("do_not_resubmit")):
        return res
    returned_log = Path(res["log_path"]) if res.get("log_path") else None
    log_text = (returned_log.read_text(encoding="utf-8", errors="replace")
                if returned_log and returned_log.is_file() else _log_text(state, output_name))
    report: dict[str, Any] = {"figures": fig, "compile_status": res.get("status"),
        "main_source_mode": "native" if native else state.hook_state.get("writing_main_source_mode"),
        "manuscript_project": project,
        "generated_main_sha256": state.hook_state.get("writing_generated_main_sha256")}
    if res.get("status") != "success":
        from shared.lib.pdf_toolchain import failure_observation

        report.update(render_run_id=state.run_id, render_failure=failure_observation(res))
        # 是稿子的错还是这台机器的事，由编译那一层定（_compile_latex 的失败归属：没有 TeX
        # 报错时它会拿已知能编过的样本在同一条路上重编）。这里只转述，不另下判断 ——
        # 曾经这里写死「改那一节再 render_manuscript」，干净 Windows 上 tectonic 根本起不来
        # 时 writing 照样去改了一份没毛病的稿子。
        errs = res.get("latex_errors") or tex_errors(log_text or "")
        report.update({"status": "error", "error": res.get("error") or "编译失败",
                       "latex_errors": errs, "log_tail": clip(str(log_text[-3000:]), 3000),
                       "hint": res.get("recovery") or (
                           "编译超时：稿件太大，或第一次编译取宏包太慢；稍后再 render_manuscript。"
                           if res.get("status") == "timeout" else "看 log_tail 找原因。")})
        for key in (
            "error_code",
            "toolchain",
            "failure_kind",
            "missing_dependencies",
            "stderr_tail",
            "log_path",
            "execution_target",
            "recovery",
            "blocker_owner",
        ):
            if res.get(key):
                report[key] = res[key]
        write_json(state, render_dir(state) / "render_report.json", report)
        state.append_transcript("writing_render", ok=False, errors=errs[:4])
        return report
    pdf = Path(res.get("pdf_path") or "")
    if not pdf.is_file():
        report.update(status="error", error="编译器没有返回实际 PDF 文件")
        write_json(state, render_dir(state) / "render_report.json", report)
        return report
    compilation = capture_compilation_inputs(state, res, before_snapshot)
    pages = _pdf_pages(pdf) if pdf.is_file() else []
    write_text(state, render_dir(state) / "pages.txt", "\f".join(pages))
    try:
        hl = hard_lines(state, pages, log_text, pdf if pdf.is_file() else None)
    except Exception as exc:
        hl = {"passed": None, "assessment": "unavailable", "blocking_failures": [],
              "observation_error": f"{type(exc).__name__}: {exc}"}
    # 交付物副本：paper/manuscript.pdf
    final_pdf = pdf
    if render_dir(state) == paper_dir(state):
        try:
            final_pdf = copy_file(state, pdf, paper_dir(state) / "manuscript.pdf")
        except Exception:  # noqa: BLE001
            pass  # The compiled PDF is already preserved.
    overfull = len(re.findall(r"Overfull \\hbox", log_text))
    from .w_arithmetic import printed_arithmetic_observations, printed_outcome_count_questions
    from .w_study_claims import study_passages
    arithmetic = printed_arithmetic_observations(pages)
    report.update({
        "status": "success", "pdf_path": str(final_pdf), "pages": len(pages), "overfull_hboxes": overfull,
        "render_run_id": state.run_id,
        "source_path": str((mdir / project["main_tex"]).resolve()),
        "source_sha256": "sha256:" + hashlib.sha256((mdir / project["main_tex"]).read_bytes()).hexdigest(),
        "hard_lines": hl,
        "structural_checks": {"passed": bool(hl.get("passed")),
                              "blocking_failures": hl.get("blocking_failures") or [],
                              "scope": "Compiler/reference/font facts and explicit mechanical user constraints; not a scientific or visual verdict"},
        "diagnostics": [{"check": key, **value} for key, value in hl.items()
                        if key.startswith("H") and isinstance(value, dict) and not value.get("blocking")
                        and not value.get("passed")],
        "page_1": clip(pages[0] if pages else "", 3500),
        "page_2": clip(pages[1] if len(pages) > 1 else "", 1500),
        "layout_audit": (res.get("layout_audit") or {}),
        "printed_arithmetic": arithmetic,
        "printed_outcome_count_questions": printed_outcome_count_questions(pages),
        "study_passages": study_passages(pages),
        "page_boundary_text": pdf_page_boundary_text(final_pdf),
        "printed_workflow_passages": printed_workflow_observations(pages),
        "printed_editorial_placeholders": printed_editorial_placeholders(pages),
        "next": "当前 PDF 已生成。依据真实科学与版面问题继续修订、核查或导出；检查缺口如实保留，不需为拿文件补表、评分或作者备注。",
    })
    if arithmetic["findings"]:
        report["diagnostics"].append({"check": "literal_numerical_equalities", "blocking": False,
                                      "findings": arithmetic["findings"], "scope": arithmetic["scope"]})
    # Stage and assembly normalize author inputs. Fingerprint those final bytes,
    # and reject edits that raced the asynchronous compiler rather than bless a
    # PDF compiled from an unknown earlier revision.
    report.update(capture_render_binding(state, final_pdf))
    format_observation = report.get("format_resource_comparison") or {}
    changed_assets = [asset["path"] for asset in format_observation.get("observed_local_assets", [])
                      if asset["status"] == "differs_from_release"]
    if changed_assets:
        report.setdefault("diagnostics", []).append({
            "check": "format_resource_bytes", "blocking": False, "paths": changed_assets,
            "reference": format_observation["release_source"],
            "observation": "These local files differ from the selected bundled version. If the target requires an unmodified publisher file, compare the exact upstream bytes. Preserve an intentionally supplied custom template."})
    report["compilation_input_errors"] = compilation["compilation_input_errors"]
    if compilation["compilation_input_errors"] or report["source_revision"] != compilation["source_revision"]:
        report.update(status="error", error="Actual compilation inputs changed while compiling; render the current project again.")
    elif pages:
        root = (worktree_root(state) or paper_dir(state).parent).resolve()
        manifest = report["source_manifest"]
        tex = [(name, raw.decode("utf-8", errors="replace"))
               for name, raw in _compiled_contents(root, manifest, ".tex")]
        _compiled_arithmetic_locations(root, manifest, tex, arithmetic)
        from .w_result_tables import range_count_questions, result_table_observations
        report["table_threshold_questions"] = range_count_questions(tex)
        table_differences = result_table_observations(state, tex)
        if table_differences:
            report["result_table_observations"] = table_differences
            report["diagnostics"].append({"check": "manuscript_table_against_results", "blocking": False,
                "scope": "Compiled TeX rows compared at printed precision with candidate project results. Verify the dataset, conditions and estimand before revising the manuscript.",
                "tables": len(table_differences)})
        omissions = omitted_percentage_prose(tex, pages)
        if omissions:
            report["source_prose_omissions"] = omissions
            report["diagnostics"].append({"check": "source_prose_omissions", "blocking": False, "findings": omissions})
        from .w_question_crosswalk import audit_question_crosswalk
        crosswalk_audit = audit_question_crosswalk(state, brief=brief, outline=outline, tex_sources=tex)
        report["question_crosswalk_audit"] = crosswalk_audit
        if crosswalk_audit.get("findings"):
            report["diagnostics"].append({
                "check": "question_crosswalk_consistency",
                "blocking": False,
                "findings": crosswalk_audit["findings"],
                "scope": crosswalk_audit["scope"],
            })
    from .w_deliver import read_report_observation
    prior_render = read_report_observation(render_dir(state) / "render_report.json") if checkpoint else None
    try:
        write_json(state, render_dir(state) / "render_report.json", report)
    except Exception as exc:
        report.setdefault("recording_observations", []).append(f"{type(exc).__name__}: {exc}")
    try:
        state.append_transcript("writing_render", ok=report["status"] == "success", render_run_id=state.run_id,
                                pdf_path=report["pdf_path"], pdf_sha256=report["pdf_sha256"],
                                source_path=report["source_path"], source_sha256=report["source_sha256"],
                                source_revision=report["source_revision"],
                                pages=len(pages), hard_lines_passed=hl.get("passed"),
                                failed=[k for k, v in hl.items() if k.startswith("H") and not v.get("passed")])
    except Exception as exc:
        report.setdefault("recording_observations", []).append(f"{type(exc).__name__}: {exc}")
    try:
        if checkpoint:
            await _checkpoint_author_render(state, report, prior_render=prior_render)
    except Exception as exc:
        # Return the real files even when an optional report/observation cannot
        # be persisted. Core's actual tool result remains the execution owner.
        report.setdefault("recording_observations", []).append(f"{type(exc).__name__}: {exc}")
    return report


def _find_printed_passages(page_text, numbers, phrases):
    """Locate literal phrases across typeset line breaks, retaining the printed page numbers."""
    if not isinstance(phrases, list) or not 1 <= len(phrases) <= 8 or any(
            not isinstance(phrase, str) or not phrase.strip() or len(phrase) > 160 for phrase in phrases):
        raise ValueError("Choose one to eight nonempty phrases of up to 160 characters each.")
    normalized_pages = [(n, " ".join(page_text[n-1].split())) for n in dict.fromkeys(numbers)
                        if 1 <= n <= len(page_text)]
    results = []
    for phrase in dict.fromkeys(phrases):
        pattern = re.compile(re.escape(" ".join(phrase.split())), re.I)
        page_counts = []
        excerpts = []
        for number, text in normalized_pages:
            matches = list(pattern.finditer(text))
            if not matches:
                continue
            page_counts.append({"page": number, "count": len(matches)})
            if len(excerpts) < 6:
                hit = matches[0]
                excerpts.append({"page": number, "text": text[max(0, hit.start()-90):hit.end()+110]})
        results.append({"phrase": phrase, "pages": page_counts, "sample_passages": excerpts})
    return results


async def _read_pages(state: Any, pages: list[int] | None = None, max_chars: int = 20000,
                      offset: int = 0, phrases: list[str] | None = None, **_: Any) -> dict:
    p = render_dir(state) / "pages.txt"
    if not p.is_file():
        return {"status": "error", "error": "还没渲染，先 render_manuscript"}
    from .w_deliver import render_freshness
    render = read_json(render_dir(state) / "render_report.json") or {}
    stale = render_freshness(state, render)
    if stale:
        return {"status": "error", "error": "不能把旧稿当作当前稿：" + "；".join(stale)}
    all_pages = p.read_text(encoding="utf-8").split("\f")
    want = pages or list(range(1, len(all_pages) + 1))
    if any(type(n) is not int or not 1 <= n <= len(all_pages) for n in want):
        return {"status": "error", "error": f"页码超出本稿范围（1–{len(all_pages)}）。"}
    want = list(dict.fromkeys(want))
    identity = {"status": "success", "n_pages": len(all_pages), "source_revision": render["source_revision"],
                "pdf_sha256": render["pdf_sha256"], "visual_review": "unverified"}
    if phrases is not None:
        try:
            matches = _find_printed_passages(all_pages, want, phrases)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        return {**identity, "matches": matches}
    text = "\n".join(f"===== 第 {n} 页 =====\n{all_pages[n-1]}" for n in want)
    if not 0 <= offset <= len(text):
        return {"status": "error", "error": f"offset 应在 0–{len(text)} 之间。"}
    end = min(len(text), offset + max(2000, min(int(max_chars), 60000)))
    more = end < len(text)
    return {"status": "success", "pages": want, "n_pages": len(all_pages),
            "source_revision": render["source_revision"], "pdf_sha256": render["pdf_sha256"],
            "visual_review": "unverified", "truncated": more, "next_offset": end if more else None,
            "reading_note": ("文字未完；保持相同页码，用 next_offset 续读。" if more else
                             "所选页文字已读完；原参数再读不会增加证据。")
                            + " 若要判断越栏或遮挡，有视觉服务时用 inspect_manuscript 看对应页；否则注明未看。",
            "text": text[offset:end]}


register_tool(
    ToolDefinition(
        name="render_manuscript",
        description=(
            "编译当前稿件。首次生成 main.tex；保持作者已改的主文件，rebuild_main=true才显式重建模板。"
            "已configure_manuscript_project时直接编译所选工程根和真实主文件，不装配sections、不改作者图。"
            "把提纲与正文引用的图放进 figures/，用 xelatex+biber 编译，抽出每页文字，"
            "保留作者所选PNG及本地改图；refresh_figures=true才覆盖本地改图，auto_layout=true才自动改写表格/图高度。"
            "检查标题、引用闭合、图表编号、书目、简报要求、布局与图文件等机械项；"
            "绑定实际编译输入与PDF，笔记/无关分析不自动使PDF过期；编译实际失败或字节错版如实返回。"
            "质量、格式与用户要求的检查供判断和修订，不作为拿到已有文件的许可。文字抽取不代表视觉审读。"
        ),
        parameters_schema={"type": "object", "properties": {
            "rebuild_main": {"type": "boolean"}, "auto_layout": {"type": "boolean"},
            "refresh_figures": {"type": "boolean"}}},
        allowed_node_types=["writing"],
    ),
    _render_manuscript,
)

register_tool(
    ToolDefinition(
        name="read_pages",
        description="读当前 PDF 逐页文字，用 next_offset 续读。也可用 phrases 一次定位多个数值或原话；文字不证明版面。",
        parameters_schema={
            "type": "object",
            "properties": {"pages": {"type": "array", "items": {"type": "integer", "minimum": 1}},
                           "max_chars": {"type": "integer"}, "offset": {"type": "integer", "minimum": 0},
                           "phrases": {"type": "array", "minItems": 1, "maxItems": 8,
                                       "items": {"type": "string", "minLength": 1, "maxLength": 160}}},
        },
        allowed_node_types=["writing", "_reviewer"],
        replayable_read=True,
    ),
    _read_pages,
)
