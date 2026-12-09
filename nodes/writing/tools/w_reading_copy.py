"""Compile a waiting copy and verify the actual final archive without editing the paper."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from core.project_workspace import manuscript_publication_paths
from core.tool_registry import ToolDefinition, register_tool
from shared.tools.library.latex import _compile_latex

from .w_common import ensure_directory, paper_dir, worktree_root
from .w_delivery_snapshot import _preserve
from .w_project import _archive_entries, compile_source_snapshot, project_spec


async def _build(state, spec, directory, name):
    return await _compile_latex(
        state,
        source_dir=str(directory),
        main_tex=spec["main_tex"],
        engine=spec["engine"],
        project_cwd=spec["project_cwd"],
        output_name=name,
        timeout=420,
    )


def _template_without_draft(spec):
    if spec.get("source_role") != "template":
        return None
    from .w_structure import reading_body_digest
    original = spec.get("template_body_digest")
    current = reading_body_digest(spec["root"], spec["main_tex"]) if original is not None else None
    if not current or current == original:
        return {"status": "needs_draft", "reason": "template_without_authored_body",
                "next": "先在所选模板／已引用章节里写研究正文，再请求绘图和阅读版。模板示例不是研究稿。"}
    return None


async def _publish_reading_preview(state, language="en", **_):
    """Only the temporary copy knows how to print a pending figure."""
    spec = project_spec(state)
    if pending := _template_without_draft(spec):
        return pending
    root = Path(spec["root"]).resolve()
    main = spec["main_tex"]
    before = compile_source_snapshot(state)
    if main not in before or not before[main]:
        return {"status": "error", "error": "先把正文写入目标模板，再出阅读版。"}
    if language not in {"en", "zh"}:
        return {"status": "error", "error": "阅读版标记的语言选 en 或 zh。"}
    archive, _ = manuscript_publication_paths(state)
    boundary = worktree_root(state) or paper_dir(state).parent
    identity = hashlib.sha256(
        json.dumps([1, before, spec, language], sort_keys=True).encode()
    ).hexdigest()
    previous = state.hook_state.get("writing_reading_preview") or {}
    if previous.get("input_digest") == identity:
        head = state.artifact_head(previous["artifact_id"])
        sha = previous["pdf_sha256"].removeprefix("sha256:")
        saved = archive / sha / "reading-preview.pdf"
        legacy = archive / "reading-previews" / f"{sha}.pdf"
        if previous.get("pdf_path") == legacy.relative_to(boundary).as_posix():
            saved = legacy
        if (
            head
            and not head.retired
            and head.artifact_type == "paper_draft"
            and head.produced_by_node_type == "writing"
            and head.metadata.get("input_digest") == identity
            and head.metadata.get("pdf_path") == previous["pdf_path"]
            and head.metadata.get("pdf_sha256") == previous["pdf_sha256"]
            and saved.relative_to(boundary).as_posix() == previous["pdf_path"]
            and saved.resolve() == saved
            and saved.is_file()
            and hashlib.sha256(saved.read_bytes()).hexdigest() == sha
        ):
            return {**previous, "reused": True}
    marker = "Figure omitted in reading preview" if language == "en" else "阅读版暂略此图"
    prefix = (
        r"\AtBeginDocument{\providecommand{\WritingFigurePending}[1]{\textnormal{"
        + marker
        + r"}}\ifdefined\includegraphics\RenewDocumentCommand\includegraphics{s o o m}"
        r"{\textnormal{" + marker + r"}}\fi}" + "\n"
    ).encode()
    base = ensure_directory(state, paper_dir(state))
    with tempfile.TemporaryDirectory(dir=base, prefix=".reading-") as temp:
        directory = Path(temp)
        for name, expected in before.items():
            source = root / name
            if source.resolve() != source or not source.is_file():
                return {"status": "error", "error": "源文件已改变；不发布过期阅读版。"}
            raw = source.read_bytes()
            if expected != "sha256:" + hashlib.sha256(raw).hexdigest():
                return {"status": "error", "error": "源文件已改变；不发布过期阅读版。"}
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(prefix + raw.removeprefix(b"\xef\xbb\xbf") if name == main else raw)
        result = await _build(state, spec, directory, "writing-reading-preview")
        if result.get("status") != "success":
            return result
        raw = Path(result["pdf_path"]).read_bytes()
    if compile_source_snapshot(state) != before or project_spec(state) != spec:
        return {"status": "error", "error": "编译期间原稿已改变；不发布过期阅读版。"}
    sha = hashlib.sha256(raw).hexdigest()
    path = _preserve(state, archive / sha / "reading-preview.pdf", raw)
    relative = path.relative_to(boundary).as_posix()
    metadata = {
        "pdf_path": relative,
        "pdf_sha256": "sha256:" + sha,
        "preview_only": True,
        "input_digest": identity,
    }
    # TeX already did this work. Repeated log contexts are examples, not a
    # unique source map. Keep the largest in each, bound to this preview.
    findings = (result.get("layout_audit") or {}).get("hard_failures") or []
    if findings:
        examples = {}
        for item in sorted(findings, key=lambda f: f.get("overflow_pt", 0), reverse=True):
            where = item.get("context", "")[:180]
            examples.setdefault((item["category"], where), {
                "category": item["category"], "context": where,
                **({"overflow_pt": item["overflow_pt"]} if "overflow_pt" in item else {}),
            })
        metadata["preview_layout"] = {
            "reported": len(findings), "examples": list(examples.values())[:6],
            "scope": "Reading-copy TeX log, not final-page inspection. Only the entry file has an extra header line.",
        }
    record = state.save_artifact(
        "paper_draft",
        ("待图阅读版" if language == "zh" else "Reading preview (figures pending)") + " - " + sha[:16],
        "Reading preview; not the final manuscript.",
        metadata=metadata,
    )
    receipt = {"status": "success", "artifact_id": record["id"], **metadata}
    state.hook_state["writing_reading_preview"] = receipt
    return receipt


async def preview_before_figure_wait(state, language=None, *, require_figure_marker=False):
    """A real figure request establishes the wait, even before TeX refers to a figure."""
    import re
    from .w_brief import load_brief
    from .w_claims import _mask_comments
    from .w_project import configured_project, project_tex_sources

    spec = configured_project(state)
    if language == "none" or not spec:
        return None
    language = (language or ((load_brief(state) or {}).get("language") or {}).get("body")
                or (state.hook_state.get("node_inputs") or {}).get("language_body") or "en")
    if not require_figure_marker:
        return await _publish_reading_preview(state, language)
    marker = re.compile(r"\\(?:WritingFigurePending|includegraphics)\b")
    for path in project_tex_sources(state):
        with path.open(encoding="utf-8", errors="replace") as stream:
            if any(marker.search(_mask_comments(line)) for line in stream):
                # A missing compiler is a preview failure, not a ban on getting figures.
                return await _publish_reading_preview(state, language)
    return _template_without_draft(spec)


def _pages(pdf):
    """Compare the actual printed pages, not PDF metadata/timestamps."""
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise ValueError("Verifying reproduced pages requires the PDF renderer (pypdfium2).") from exc

    result = []
    try:
        with pdfium.PdfDocument(str(pdf)) as doc:
            for i in range(len(doc)):
                page = doc[i]
                try:
                    size = page.get_size()
                    bitmap = page.render(scale=min(1.0, 1500 / max(*size, 1.0)))
                    try:
                        result.append((size, hashlib.sha256(bytes(bitmap.buffer)).digest()))
                    finally:
                        bitmap.close()
                finally:
                    page.close()
    except pdfium.PdfiumError as exc:
        raise ValueError(f"Could not render pages for source-bundle verification: {exc}") from exc
    return result


def verification_inputs(spec, bundle_sha, pdf_sha):
    return [bundle_sha, pdf_sha, spec["main_tex"], spec["engine"], spec["project_cwd"]]


async def verify_source_bundle(state, bundle, render):
    from .w_deliver import file_sha

    spec = project_spec(state)
    sha = file_sha(bundle)
    key = verification_inputs(spec, sha, render["pdf_sha256"])
    previous = state.hook_state.get("writing_zip_verification") or {}
    if previous.get("inputs") == key:
        return {"status": "success", "inputs": key, "reused": True}
    with tempfile.TemporaryDirectory(
        dir=ensure_directory(state, paper_dir(state)), prefix=".independent-"
    ) as temp:
        archive, entries = _archive_entries(bundle)
        with archive:
            archive.extractall(temp, members=entries)
        result = await _build(state, spec, temp, "writing-independent-rebuild")
        if result.get("status") != "success":
            return result
        primary = _pages(render["pdf_path"])
        if not primary or primary != _pages(result["pdf_path"]):
            return {"status": "error", "error": "独立重编的页面与交付 PDF 不一致。"}
    if file_sha(bundle) != sha or file_sha(render["pdf_path"]) != key[1]:
        return {"status": "error", "error": "重编期间源码包或 PDF 已改变。"}
    state.hook_state["writing_zip_verification"] = {"inputs": key}
    return {"status": "success", "inputs": key, "reused": False}


register_tool(
    ToolDefinition(
        name="publish_reading_preview",
        allowed_node_types=["writing"],
        description="等图前发布阅读 PDF：保留图题、表和正文，略去标准插图。不替代正式稿。",
        parameters_schema={
            "type": "object",
            "properties": {"language": {"type": "string", "enum": ["en", "zh"]}},
        },
    ),
    _publish_reading_preview,
)
