"""Read actual document structure and mechanical defects without grading prose.

This is literal TeX navigation, not macro expansion, proof checking, source
support verification or a prerequisite to obtaining draft files.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from core.tool_registry import ToolDefinition, register_tool
from .w_common import bib_keys, cite_keys, read_json, render_dir
from .w_claims import _mask_comments, _brace_end
from .w_project import project_spec, project_bibliography_sources


def _front_matter(text, relative):
    """Surface literal author metadata for comparison with the original instructions."""
    result = []
    for match in re.finditer(r"\\(author|affiliation|affil|institute)\s*(?:\[[^\]]*\]\s*)?\{", text):
        opening = match.end() - 1
        end = _brace_end(text, opening)
        if end is None:
            continue
        value = text[opening + 1:end - 1].strip()
        normal = " ".join(value.replace("~", " ").casefold().split())
        sample = bool(re.fullmatch(r"(?:[a-z]\.\s*author|author\s+(?:one|two|[0-9]+)|your (?:name|institution)(?: here)?)", normal)
                      or re.fullmatch(r"(?:author )?(?:affiliation|institution) (?:not supplied|not provided|here)", normal))
        result.append({"command": match[1], "source": relative, "line": 1 + text.count("\n", 0, opening),
                       "text": value[:320], "possible_sample": sample})
    return result


def _literal_document(spec, *, preview=False, tex_only=False):
    root = Path(spec["root"])
    entry = root / spec["main_tex"]
    files, missing, dynamic, cycles = {}, [], [], []
    front = []
    remaining = 8 * 1024 * 1024

    def read(path, chain=()):
        nonlocal remaining
        path = path.resolve()
        if not path.is_relative_to(root.resolve()):
            dynamic.append({"path": str(path), "reason": "include is outside selected project"})
            return ""
        if tex_only and path.suffix.casefold() != ".tex":
            dynamic.append({"reason": "non-TeX attachment omitted from excerpts"})
            return ""
        if path in chain:
            cycles.append(str(path.relative_to(root)))
            return ""
        if not path.is_file():
            missing.append(str(path.relative_to(root)))
            return ""
        if preview:
            from core.secrets import is_sensitive_path
            if path.relative_to(root).as_posix() in files or is_sensitive_path(path):
                return ""
            remaining -= path.stat().st_size
            if remaining < 0 or len(chain) > 64:
                raise ValueError("Manuscript text exceeds the bounded reading-copy comparison")
        raw = path.read_bytes()
        text = _mask_comments(raw.decode("utf-8-sig", errors="replace" if preview else "strict"))
        relative = path.relative_to(root).as_posix()
        if relative not in files:
            front.extend(_front_matter(text, relative))
        files[relative] = {"sha256": hashlib.sha256(raw).hexdigest(), "characters": len(text)}

        def include(match):
            arg = (match.group(1) or match.group(2)).strip()
            if any(c in arg for c in ("\\", "#", "{")):
                dynamic.append({"path": str(path.relative_to(root)), "include": arg, "reason": "macro-dependent include; inspect actual build"})
                return match.group(0)
            name = arg if Path(arg).suffix else arg + ".tex"
            candidates = [root / name, path.parent / name]
            selected = next((p for p in candidates if p.is_file()), candidates[0])
            return "\n" + read(selected, chain + (path,)) + "\n"

        return re.sub(r"\\(?:input|include|subfile)(?![A-Za-z@])\s*(?:\{([^{}]+)\}|([^\s%{}]+))", include, text)

    if not entry.is_file() and spec["mode"] == "scaffold":
        # Source-only drafts legitimately precede the legacy first assembly.
        fragments = []
        for path in sorted((root / "sections").glob("*.tex")):
            fragment = read(path)
            fragments.append(r"\begin{abstract}" + fragment + r"\end{abstract}" if path.stem == "abstract" else fragment)
        text = "\n".join(fragments)
    else:
        text = read(entry)
    return text, files, missing, dynamic, cycles, front


def _body(text):
    body = text.split(r"\begin{document}", 1)[-1].split(r"\end{document}", 1)[0]
    abstract_only = re.findall(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", body, re.S)
    body = re.sub(r"\\begin\{(?:abstract|thebibliography)\}.*?\\end\{(?:abstract|thebibliography)\}", "", body, flags=re.S)
    for command in ("title", "author", "date", "section", "subsection", "subsubsection", "label", "bibliography", "bibliographystyle", "addbibresource", "input", "include", "begin", "end"):
        body = re.sub(r"\\" + command + r"\*?(?:\[[^\]]*\])?\s*\{[^{}]*\}", "", body)
    body = re.sub(r"\\[A-Za-z@]+\*?(?:\[[^\]]*\])?", "", body)
    body = re.sub(r"[{}\s]", "", body)
    return body, abstract_only


def reading_body_digest(root, main):
    """Compare the selected paper's body with its template, never grade the prose."""
    text, *_ = _literal_document({"root": str(root), "main_tex": main, "mode": "native"}, preview=True)
    text = re.sub(r"\\begin\{(frontmatter|figure\*?|table\*?|graphicalabstract|highlights|keywords?)\}"
                  r".*?\\end\{\1\}", "", text, flags=re.S)
    body, _ = _body(text)
    return hashlib.sha256(body.encode()).hexdigest() if body else ""


def structure_observation(state):
    spec = project_spec(state)
    text, files, missing, dynamic, cycles, front = _literal_document(spec)
    headings = [{"level": 1 + m.group(1).count("sub"), "heading": m.group(2)}
                for m in re.finditer(r"\\((?:sub)*section)\*?(?:\[[^\]]*\])?\s*\{([^{}]*)\}", text)]
    body, abstract_only = _body(text)
    labels = re.findall(r"\\label\s*\{([^{}]+)\}", text)
    references = re.findall(r"\\(?:ref|eqref|autoref|pageref|cref|Cref)\*?\s*\{([^{}]+)\}", text)
    manual_bib = set(re.findall(r"\\bibitem(?:\[[^\]]*\])?\s*\{([^{}]+)\}", text))
    bib = "\n".join(p.read_text(encoding="utf-8-sig") for p in project_bibliography_sources(state))
    citations = set(cite_keys(text))
    known = set(bib_keys(bib)) | manual_bib
    placeholders = sorted(set(re.findall(r"(?i)\b(?:lorem ipsum|your title here|insert (?:text|results|figure) here|TODO|FIXME)\b", text)))
    findings = [{"kind": "possible_front_matter_placeholder", **row} for row in front if row["possible_sample"]]
    for path in sorted(set(missing)):
        findings.append({"kind": "missing_source", "path": path})
    for key in sorted(set(labels)):
        if labels.count(key) > 1:
            findings.append({"kind": "duplicate_label", "label": key})
    for key in sorted(set(k.strip() for group in references for k in group.split(",")) - set(labels)):
        if key in {"LastPage", "VeryLastPage"} and re.search(r"\\usepackage(?:\[[^\]]*\])?\{[^}]*\b(?:lastpage|zref-lastpage)\b", text):
            continue  # package-generated page target, not a missing author label
        findings.append({"kind": "unresolved_literal_reference", "label": key})
    for key in sorted(citations - known):
        findings.append({"kind": "citation_key_not_in_project_bibliography", "key": key})
    for value in placeholders:
        findings.append({"kind": "possible_template_residue", "text": value})
    if not body:
        findings.append({"kind": "empty_manuscript_body"})
    render = read_json(render_dir(state) / "render_report.json") or {}
    return {"status": "success", "manuscript_project": spec, "sources": files,
            "literal_author_metadata": front, "headings_in_literal_order": headings, "body_characters_approx": len(body),
            "abstract_characters_approx": sum(len(s) for s in abstract_only),
            "missing_sources": sorted(set(missing)), "dynamic_includes": dynamic, "include_cycles": cycles,
            "citation_keys": sorted(citations), "bibliography_keys": sorted(known), "findings": findings,
            "last_compile_status": render.get("compile_status"),
            "manual_reading": ["What question is answered and for which readers?", "Are definitions, assumptions and methods explained before they are needed?", "Does each substantive section advance the argument with adequate evidence or derivation?", "Are results interpreted, connected to relevant literature and bounded appropriately?", "Are symbols, equation dependencies, citations, captions and appendix references consistent?", "Do title, abstract and ending describe the same actual study?"],
            "note": "Literal navigation and mechanical observations only. Macro-generated labels/bibliography/includes need actual build/source inspection. No fixed IMRAD headings, word/reference quotas, scientific pass or export gate."}


async def _inspect_manuscript_structure(state, **_):
    try:
        result = structure_observation(state)
        state.append_transcript("writing_structure_observed", findings=result["findings"], sources=list(result["sources"]))
        return result
    except (OSError, ValueError, TypeError, KeyError, UnicodeError) as exc:
        return {"status": "error", "error": str(exc), "note": "Actual source reading is unavailable; no structure approval was inferred."}


register_tool(ToolDefinition(name="inspect_manuscript_structure", replayable_read=True,
    description="Read the selected real TeX entry/includes, chapter order, missing files, literal labels/citation keys and possible template residue. Use alongside full manuscript reading; no fixed chapter names, word quota, scientific score or export gate. It does not establish citation support, formula validity or prose completeness.",
    parameters_schema={"type": "object", "properties": {}}, allowed_node_types=["writing"], risk_level="low"), _inspect_manuscript_structure)
