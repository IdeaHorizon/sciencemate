"""Optional author working memory and editable argument/section order."""
from __future__ import annotations

import re
from typing import Any

from core.tool_registry import ToolDefinition, register_tool

from .w_argument import argument_guidance, focus_problems
from .w_common import (
    figure_text_sample,
    genre_brief_summary,
    list_genres,
    load_genre,
    manuscript_dir,
    paper_dir,
    read_yaml,
    worktree_root,
    write_yaml,
)
from .w_dossier import build_dossier

def mechanical_clauses(rule: Any) -> list[str]:
    """Only complete supported conditions can produce a mechanical result."""
    if not isinstance(rule, str):
        return []
    clauses = [part.strip() for part in rule.split(";") if part.strip()]
    for clause in clauses:
        if re.fullmatch(r"refs>=\d+", clause):
            continue
        if clause.startswith("forbid=") and clause[len("forbid="):].strip():
            try:
                re.compile(clause[len("forbid="):])
            except re.error:
                return []
            continue
        if clause.startswith("require=") and any(v.strip() for v in clause[len("require="):].split(",")):
            continue
        return []
    return clauses


def _lang_code(value: str | None, default: str) -> str:
    v = (value or "").strip().lower()
    if not v:
        return default
    if v in ("en", "english") or "英文" in v or "english" in v:
        return "en"
    if v in ("zh", "cn", "chinese") or "中文" in v or "chinese" in v:
        return "zh"
    return v[:8]


def load_brief(state: Any) -> dict | None:
    return read_yaml(paper_dir(state) / "brief.yaml")


def load_outline(state: Any) -> dict | None:
    return read_yaml(paper_dir(state) / "outline.yaml")


async def _write_brief(state: Any, title: str, genre: str = "", must_haves: list | None = None,
                       language_body: str | None = None, language_figures: str | None = None,
                       authors: list | None = None, venue: str | None = None,
                       structure_variant: str | None = None, keywords: list | None = None,
                       notes: str | None = None, required_questions: list | None = None, **_: Any) -> dict:
    inputs = (getattr(state, "hook_state", {}) or {}).get("node_inputs") or {}
    task = str(inputs.get("research_question") or inputs.get("task") or "")
    # The same author may revise only the layout or an individual requirement.
    # Keep omitted fields within the original assignment, never across requests.
    previous = load_brief(state) if task.strip() else {}
    if not isinstance(previous, dict) or previous.get("source_request") != task:
        previous = {}
    if required_questions is None:
        required_questions = previous.get("required_questions", inputs.get("required_questions"))
    if must_haves is None:
        must_haves = previous.get("must_haves", inputs.get("must_haves"))
    language = previous.get("language") or {}
    language_body = language_body or language.get("body") or inputs.get("language_body")
    language_figures = language_figures or language.get("figures")
    genre = genre or previous.get("genre") or inputs.get("genre") or (
        "sci_article_zh" if _lang_code(language_body, "en") == "zh" else "sci_article_en")
    if structure_variant is None and genre == previous.get("genre"):
        structure_variant = previous.get("structure_variant")
    if authors is None:
        authors = previous.get("authors")
    if keywords is None:
        keywords = previous.get("keywords")
    if notes is None:
        notes = previous.get("notes")
    if venue is None:
        venue = previous.get("venue", inputs.get("target_venue"))
    try:
        g = load_genre(genre)
    except ValueError as exc:
        return {"status": "error", "error": str(exc), "genres": list_genres()}
    variants = g["structure"].get("variants") or {}
    if structure_variant and structure_variant not in variants:
        return {"status": "error", "error": f"骨架变体 {structure_variant!r} 不在体裁里；可选：{list(variants)}",
                "genre": genre, "available_structure_variants": list(variants),
                "hint": "genre 与 structure_variant 是不同字段；可省略 structure_variant，按实际论证确定结构。原工程保留自己的结构，不因此重新生成。"}
    # An absent structure is undecided, not the first item in a YAML file.
    # The argument and an explicit outline determine chapter order.
    if not (title or "").strip():
        return {"status": "error", "error": "title 不能为空：简报阶段就要有一个具体的工作标题"}
    mh: list[dict] = []
    invalid_requirements: list[dict] = []
    if must_haves is not None and not isinstance(must_haves, list):
        return {"status": "error", "error": "must_haves 必须是原要求字符串或含 text 对象的列表；未写入简报。",
                "submitted_requirements": must_haves}
    for i, item in enumerate(must_haves or [], start=1):
        if isinstance(item, str) and item.strip():
            mh.append({"id": f"R{i}", "text": item, "check": "referee"})
        elif isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            requirement = {"id": str(item.get("id") or f"R{i}"), "text": item["text"],
                           "check": item.get("check") or "referee"}
            if "rule" in item:
                requirement["rule"] = item["rule"]
            mh.append(requirement)
        else:
            invalid_requirements.append({"index": i, "item": item,
                                         "error": "每条要求须为非空原文字符串或含非空字符串 text 的对象"})
    if invalid_requirements:
        return {"status": "error", "error": "部分要求缺少原文，保留已有简报。",
                "invalid_requirements": invalid_requirements, "submitted_requirements": must_haves}
    # Keep the original request authoritative. Numbering is not evidence that a
    # sentence is a mechanically testable requirement or needs a made-up regex.
    numbered = [l.strip() for l in task.splitlines() if re.match(r"^\s*\d{1,2}[\.、．)]\s*\S", l)]
    genre_language = g["structure"].get("language") or {}
    language_body = _lang_code(language_body, genre_language.get("body", "en"))
    language_figures = _lang_code(language_figures, genre_language.get("figures", "en"))
    questions = []
    if required_questions is not None and not isinstance(required_questions, list):
        return {"status": "error", "error": "required_questions 必须是问题列表，保留已有简报。"}
    for index, question in enumerate(required_questions or [], 1):
        item = {"id": f"Q{index}", "text": question} if isinstance(question, str) else question
        if (not isinstance(item, dict) or not str(item.get("id") or "").strip()
                or not str(item.get("text") or "").strip()):
            return {"status": "error", "error": (
                "required_questions 每项保留用户原问题的 id/text，不从已有成果自动立题")}
        questions.append({"id": str(item["id"]), "text": str(item["text"])})
    if len({question["id"] for question in questions}) != len(questions):
        return {"status": "error", "error": "required_questions 的 id 不能重复"}
    document_kind = str(g["structure"].get("document_kind") or "research_article")
    brief = {
        "genre": genre, "structure_variant": structure_variant, "title": title.strip(),
        "language": {"body": language_body, "figures": language_figures},
        "authors": [a for a in (authors or []) if a] or None,
        "venue": venue or None, "keywords": [k for k in (keywords or []) if k] or None,
        "must_haves": mh, "notes": notes or "",
        "source_request": task, "requested_revisions": inputs.get("rewrite_spec") or "",
        "required_questions": questions, "document_kind": document_kind,
    }
    write_yaml(state, paper_dir(state) / "brief.yaml", brief)
    state.append_transcript("writing_brief_written", genre=genre, variant=structure_variant,
                            must_haves=len(mh), authors=bool(brief["authors"]))
    dossier = build_dossier(state)
    # Saving author working memory does not execute a compiler, acquire packages
    # or diagnose the entire PDF environment. Render the actual project when a
    # PDF is useful; the original runtime owns that operation and its outcome.
    from .w_project import project_spec

    project = project_spec(state)
    entry_path = str(project["working_root"]).rstrip("/") + "/" + project["main_tex"]
    if project["mode"] == "native":
        next_step = (f"检查原始项目材料，在已选工程 {project['working_root']} 中直接修改，实际入口为 {entry_path}。"
                     "保留原工程目录、宏、图与书目；体裁与骨架变体用于论证/审读指导，不迁移到新脚手架或重新生成入口。"
                     "render_manuscript 将编译该实际入口。保留明确问题的覆盖，尽早完成全稿修订。")
    else:
        next_step = ("检查原始项目材料；read_dossier 只是导航。新稿可用 prepare_manuscript_format 选择真实格式与入口，然后编辑它返回的实际路径。"
                     f"若有意保留旧通用脚手架，可编辑 {project['working_root']}/sections/<part>.tex；"
                     "保留明确问题的 question_coverage，尽早形成完整初稿再做全稿修订。"
                     "如输入包含现有 TeX 工程或源 ZIP，先 configure_manuscript_project，再编辑其返回的实际路径。")
    result = {
        "status": "success",
        "brief": brief,
        "genre_summary": genre_brief_summary(g, structure_variant),
        "available_structure_variants": list(variants),
        "manuscript_project": project,
        "entry_path": entry_path,
        "reader": g["reader"],
        "editorial_guidance": argument_guidance(document_kind),
        "dossier_docs": [d for d in dossier.get("docs", []) if d.get("doc_id")],
        "requirement_candidates": numbered[:12],
        "requirement_note": "原始请求始终有效；编号项须理解后核查，不以是否填写机械规则推断已满足。",
        "pdf_toolchain": "Not checked by write_brief. Render the actual selected manuscript when a PDF is useful; writing and source delivery remain available.",
        "next": next_step,
    }
    return result


register_tool(
    ToolDefinition(
        name="write_brief",
        description=(
            "可选写作工作记忆，不是开工、导出或结束许可：体裁、工作标题、语言政策、用户实际明确的要求"
            "（must_haves，优先按原文字符串保存；也可用{id,text,check:'mechanical'|'referee',rule}。"
            "原要求原文即可保存。可选的机械条件支持 refs>=N、forbid=<正则> 和 require=<片段>；其余要求保留原文供审读）、"
            "作者（没有就不填，不写占位）、语言用代码：zh / en、"
            "刊物、骨架变体。required_questions 只逐条保留用户明确要求的多问（id/text），"
            "不由模板生成问题。同一请求下修订简报时省略的字段沿用已有内容，列表传 [] 可清空。"
            "仅在用户明确调整范围时修改其要求和问题。"
            "研究论文可单主问或必要相依多问；项目逐项回顾用 project_summary。返回体裁摘要与读者画像。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "genre": {"type": "string", "enum": list_genres(),
                          "description": "体裁包 id；与 structure_variant 不同。原工程不因选择体裁而重新生成。"},
                "title": {"type": "string"},
                "must_haves": {"type": "array", "items": {"type": ["object", "string"]},
                               "description": "保留用户明确原要求，原文字符串默认交独立审读。对象须有非空text；不适合机械DSL的要求用check=referee，不删除或虚构。"},
                "language_body": {"type": "string"},
                "language_figures": {"type": "string"},
                "authors": {"type": "array", "items": {"type": "string"}},
                "venue": {"type": "string"},
                "structure_variant": {"type": "string", "description": (
                    "可省略，随后按实际论证确定结构；不要填写genre id。按genre的可选值："
                    + "; ".join(f"{name}: {', '.join((load_genre(name)['structure'].get('variants') or {}).keys())}"
                                for name in list_genres()))},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "required_questions": {
                    "type": "array", "items": {"type": ["object", "string"]},
                    "description": "仅用户明确要求逐项回答的问题；对象含id/text，保留原要求，不重规划研究",
                },
            },
            "required": ["title"],
        },
        allowed_node_types=["writing"],
    ),
    _write_brief,
)


# ── 提纲 ────────────────────────────────────────────────────────────────────

def _project_evidence_refs(state: Any, value: Any) -> set[str]:
    """Recognize existing project locations, without treating existence as proof."""
    root = worktree_root(state)
    if not root:
        return set()
    root = root.resolve()
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "evidence" and isinstance(item, list):
                for ref in item:
                    if not isinstance(ref, str):
                        continue
                    raw = ref.split("#", 1)[0]
                    path = (root / raw).resolve()
                    if path.is_relative_to(root) and path.is_file():
                        from core.secrets import is_sensitive_path
                        if not is_sensitive_path(path):
                            found.add(ref)
            else:
                found.update(_project_evidence_refs(state, item))
    elif isinstance(value, list):
        for item in value:
            found.update(_project_evidence_refs(state, item))
    return found

async def _write_outline(state: Any, outline: dict, **_: Any) -> dict:
    # The author's plan is useful without a separate briefing artifact. Apply
    # genre/request guidance only when actually supplied; do not invent a brief
    # or a default genre merely to authorize saving the outline.
    brief = load_brief(state) or {}
    dossier = build_dossier(state)
    known_ids = set(dossier.get("entries", {}).keys())
    known_figs = ({f["id"] for f in dossier.get("figures", [])} | {f["name"] for f in dossier.get("figures", [])}
                  | {f["name"].rsplit(".", 1)[0] for f in dossier.get("figures", [])}
                  | {f["path"] for f in dossier.get("figures", [])})   # 卷宗列的就是 path，写 path 也合法
    issues: list[str] = []
    if not isinstance(outline, dict):
        return {"status": "error", "error": "outline 必须是对象"}
    if not isinstance(outline.get("parts"), list) or not outline["parts"] or any(
        not isinstance(part, dict) for part in outline["parts"]
    ):
        return {"status": "error", "error": "outline.parts 必须是非空对象列表"}
    known_ids |= _project_evidence_refs(state, outline)
    issues.extend(focus_problems(brief, outline, known_ids))
    parts = outline.get("parts")
    if not isinstance(parts, list) or not parts:
        return {"status": "error", "error": "outline.parts 必须是非空列表"}
    seen = []
    n_claims = 0
    for p in parts:
        if not isinstance(p, dict):
            issues.append("outline.parts 每项必须是对象")
            continue
        pid = str(p.get("id") or "")
        seen.append(pid)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", pid):
            issues.append(f"部件 {pid!r} 必须是安全的小写文件名标识")
        # Safe custom parts are legitimate for any research type/language.
        for sub in p.get("subsections") or [p]:
            for c in sub.get("claims") or []:
                n_claims += 1
                ev = c.get("evidence") or []
                if not ev and pid not in ("abstract", "introduction", "conclusion"):
                    issues.append(f"{pid}: 主张「{str(c.get('text'))[:40]}」没有 evidence")
                for e in ev:
                    if e not in known_ids and e != "user_prompt":
                        issues.append(f"{pid}: evidence {e!r} 既不是卷宗 id，也不是现存项目路径#定位")
    if len(seen) != len(set(seen)):
        issues.append("outline.parts 的 id 不能重复")
    # Assess whether the paper explains its question, basis and reasoning;
    # exact Methods/Results headings are not universal completeness tests.
    id_to_name = {f["id"]: f["name"] for f in dossier.get("figures", [])}
    stem_to_name = {f["name"].rsplit(".", 1)[0]: f["name"] for f in dossier.get("figures", [])}
    path_to_name = {f["path"]: f["name"] for f in dossier.get("figures", [])}
    forbid_pats: list[str] = []
    for m in brief.get("must_haves") or []:
        if str(m.get("check")) == "mechanical":
            for clause in mechanical_clauses(m.get("rule")):
                if clause.startswith("forbid="):
                    forbid_pats.append(clause[len("forbid="):])
    for f in outline.get("figures") or []:
        src = f.get("source") or f.get("file")
        if src and src not in known_figs and src != "planned":
            issues.append(f"图 {f.get('key')}: source {src!r} 不在图文件清单里（用 read_dossier(part='figures')），或写 'planned'")
        elif src and src != "planned":
            # 把 IMG 编号解析成文件名一并存下：后面起草、对账都按文件名走，不再依赖编号
            f["file"] = id_to_name.get(src) or path_to_name.get(src) or stem_to_name.get(src) or src
        if not f.get("message"):
            issues.append(f"图 {f.get('key')}: 缺 message（这张图要让读者看出什么）")
        # 图内文字提前过一遍 forbid：用户原图常带旧名字（case6），进了稿子就是违约，起草前就报
        if f.get("file") and forbid_pats:
            import re as _re
            from pathlib import Path as _P
            root = worktree_root(state)
            sample = figure_text_sample(_P(f["file"]).stem,
                                        [manuscript_dir(state) / "figures", (root / "figures") if root else None], 600)
            for pat in forbid_pats:
                try:
                    hit = _re.search(pat, sample)
                except _re.error:
                    hit = pat in sample
                if hit:
                    issues.append(f"图 {f.get('key')}（{f['file']}）图内文字命中简报禁用项 {pat!r}：这张图不能用，"
                                  "带 rename 约束让图表服务重画（示意图给 spec，别让它复制用户原图）")
    write_yaml(state, paper_dir(state) / "outline.yaml", outline)
    state.append_transcript("writing_outline_written", parts=seen, claims=n_claims, issues=len(issues))
    from core.project_workspace import tool_relpath
    from .w_project import project_spec, _project_files
    project = project_spec(state)
    native = project["mode"] == "native"
    section_paths = {} if native else {
        pid: tool_relpath(state, manuscript_dir(state) / "sections" / f"{pid}.tex")
        for pid in seen if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", pid)}
    if native:
        for part in parts:
            actual = part.get("path")
            if not actual:
                continue
            candidate = (manuscript_dir(state) / str(actual)).resolve()
            if candidate.is_relative_to(manuscript_dir(state)) and candidate.is_file() and candidate.suffix == ".tex":
                section_paths[part["id"]] = tool_relpath(state, candidate)
            else:
                issues.append(f"{part['id']}: path is not an existing TeX file in the selected project: {actual}")
    return {"status": "success" if not issues else "success_with_issues", "parts": seen,
            "claims": n_claims, "figures": len(outline.get("figures") or []), "issues": issues,
            "editorial_focus": outline.get("editorial_focus"),
            "section_paths": section_paths,
            "manuscript_project": project,
            "source_files": ([tool_relpath(state, path) for path in _project_files(state) if path.suffix == ".tex"] if native else []),
            "next": ("Edit the selected native entry and its actual included files. section_paths contains only explicitly supplied existing paths; an outline never creates or includes native chapters. Update the real entry when reorganizing. render_manuscript compiles that entry without assembly."
                     if native else "用通用文件工具直接编辑 section_paths，尽早形成完整初稿。首次渲染装配 main.tex，之后保留作者修改；新增部件须更新实际 input，或显式 rebuild_main。")}


register_tool(
    ToolDefinition(
        name="write_outline",
        description=(
            "写可修改的全稿论证提纲：evidence 是导航位置，可用卷宗 id 或真实项目路径#定位；存在不等于支持。"
            "不要求先写brief；已有brief时使用其中的体裁和请求指导，缺少时直接保存实际提纲。"
            "英文体裁支持自定义部件和顺序，id须安全小写slug；图需要message。"
            "结构：{title, parts:[{id, subsections:[{title, "
            "claims:[{text, evidence:[dossier ids]}], "
            "figures:[fig keys], tables:[tab keys]}]}], figures:[{key:'fig:xxx', source:'IMG3'|'planned', "
            "message, claim, comparison, reader_takeaway, evidence:[dossier ids], caption}], "
            "tables:[{key:'tab:xxx', source:'D1.T2', caption}], must_haves_map:{R1:'怎么兑现'}}。"
            "可补editorial_focus:{main_question,main_finding,dependent_questions,"
            "evidence_selection:[{evidence:[ids],placement:'body|appendix|project_only|future',reason}]}；"
            "这里只选择现有成果的稿件去向，不删原材料、不替Analysis立题。"
            "brief有required_questions时用question_coverage:"
            "{Q1:{placement:'body|appendix',part:'results|appendix',reason}}逐项指向真实部件；"
            "拆分/合并/重编上游问题编号时可用可选question_crosswalk:"
            "[{paper_id:'Q1',source_ids:['Q1'],mapping:'identity|renumber|split|merge|dropped',part:'results',counting_basis:'...'}]声明来源与计数口径；"
            "不按题数配章节或图。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {"outline": {"type": "object"}},
            "required": ["outline"],
        },
        allowed_node_types=["writing"],
    ),
    _write_outline,
)
