"""Shared author files, selected TeX project, genre guidance and legacy helpers.

The normal author edits the complete real manuscript. Legacy bounded chapter
helpers remain for old callers, outside the production author tool surface.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import yaml

from core.paths import node_output_dir
from core.project_workspace import working_directory

NODE_DIR = Path(__file__).resolve().parents[1]
GENRES_DIR = NODE_DIR / "genres"
CRAFT_DIR = NODE_DIR / "craft"
RENDERERS_DIR = NODE_DIR / "renderers"

# ── 目录 ────────────────────────────────────────────────────────────────────

def paper_dir(state: Any) -> Path:
    """Locate the author's manuscript when a project analyst reads it from plan/."""
    if getattr(state, "node_type", None) == "analysis" and worktree_root(state) is not None:
        paper = node_output_dir(state, "writing").absolute()
        if paper.resolve() != paper:
            raise ValueError("The project manuscript workspace was redirected")
        return paper
    return working_directory(state, create=False)


def manuscript_dir(state: Any) -> Path:
    from .w_project import configured_project
    project = configured_project(state)
    if project:
        # Reading or rendering a native project must not create scaffold dirs.
        return Path(project["root"])
    return (paper_dir(state) / "manuscript").resolve()


def worktree_root(state: Any) -> Path | None:
    root = getattr(state, "project_worktree", None)
    return Path(root) if root else None


# ── 小文件 ──────────────────────────────────────────────────────────────────

def read_yaml(path: Path) -> Any:
    if not path.is_file():
        return None
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def checked_write_path(state: Any, path: Path | str, *, publish_manuscript: bool = False) -> Path:
    """Resolve host-tool output through the same positive Core model boundary."""
    from core.project_workspace import resolve_tool_path
    from nodes.experiment.tools.path_roles import matching_path_roles, IMMUTABLE_ROLES

    target = resolve_tool_path(state, str(path), write=True, publish_manuscript=publish_manuscript)
    if any(not role.writable or role.container_only or role.role in IMMUTABLE_ROLES
           for role in matching_path_roles(target, state)):
        raise PermissionError("Writing output is inside an explicitly protected path role")
    return target


def ensure_directory(state: Any, path: Path | str, *, publish_manuscript: bool = False) -> Path:
    target = checked_write_path(state, path, publish_manuscript=publish_manuscript)
    target.mkdir(parents=True, exist_ok=True)
    return target


def write_text(state: Any, path: Path | str, text: str, *, encoding: str = "utf-8") -> Path:
    target = checked_write_path(state, path)
    # Validate the complete resolved destination before creating any parent.
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding=encoding)
    return target


def write_bytes(state: Any, path: Path | str, data: bytes) -> Path:
    target = checked_write_path(state, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def copy_file(state: Any, source: Path | str, destination: Path | str) -> Path:
    import shutil
    target = checked_write_path(state, destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return target


def write_yaml(state: Any, path: Path, data: Any) -> None:
    write_text(state, path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(state: Any, path: Path, data: Any) -> None:
    write_text(state, path, json.dumps(data, ensure_ascii=False, indent=2))


def clip(text: str, n: int, marker: str = "\n…[截断]") -> str:
    text = text or ""
    return text if len(text) <= n else text[:n] + marker


# ── 体裁包与技艺 ────────────────────────────────────────────────────────────

def list_genres() -> list[str]:
    return sorted(p.name for p in GENRES_DIR.iterdir() if (p / "structure.yaml").is_file())


def load_genre(genre_id: str) -> dict[str, Any]:
    d = GENRES_DIR / genre_id
    if not (d / "structure.yaml").is_file():
        raise ValueError(f"未知体裁 {genre_id!r}；可用：{', '.join(list_genres())}")
    structure = read_yaml(d / "structure.yaml") or {}
    return {
        "id": genre_id,
        "structure": structure,
        "reader": (d / "reader.md").read_text(encoding="utf-8") if (d / "reader.md").is_file() else "",
        "style": (d / "style.md").read_text(encoding="utf-8") if (d / "style.md").is_file() else "",
        "rubric": (d / "rubric.md").read_text(encoding="utf-8") if (d / "rubric.md").is_file() else "",
    }


def craft(name: str) -> str:
    p = CRAFT_DIR / f"{name}.md"
    return p.read_text(encoding="utf-8") if p.is_file() else ""


PART_CRAFT = {
    "abstract": "abstract_title",
    "introduction": "introduction",
    "background": "introduction",
    "methods": "methods",
    "results": "results",
    "discussion": "discussion_conclusion",
    "conclusion": "discussion_conclusion",
    "appendix": "appendix",
}


def genre_brief_summary(genre: dict[str, Any], variant: str | None = None) -> str:
    """给主循环看的体裁摘要：部件、动作、预算。不给全文，全文在起草调用里用。"""
    s = genre["structure"]
    variants = s.get("variants") or {}
    v = variant if variant in variants else None
    parts = variants.get(v, {}).get("parts") if v else []
    lines = [f"写作指导 {genre['id']}；结构选择：{v or '按实际研究与论证确定'}。期刊规范、语言、引用样式和排版工程分别选择。"]
    for pid in parts or []:
        spec = (s.get("parts") or {}).get(pid) or {}
        moves = spec.get("moves") or []
        chars = spec.get("chars")
        lines.append(f"- {pid}（{spec.get('heading') or '无标题'}，{chars or '长度不限'} 字）：" + "；".join(m for m in moves[:5]))
    lines.append("篇幅、图表和引文数量由论证与明确投稿要求决定；引用身份与对论断的支持需要分别核查。")
    return "\n".join(lines)


# ── 有界 LLM 调用 ───────────────────────────────────────────────────────────

class WritingResponseError(RuntimeError):
    """A bounded call exhausted recovery without producing complete content."""

    def __init__(self, *, phase: str, model: str, attempts: list[dict]) -> None:
        kind = attempts[-1]["response_kind"]
        self.result = {
            "status": "error", "reason": f"writing_{kind}_response",
            "error": "写作调用未返回完整内容；已有稿件、简报、提纲和参考文献已保留。",
            "phase": phase, "model": model, "attempts": attempts,
            "retryable": False,
            "next": "不要重复相同调用或重做前置工作；检查模型输出上限或后端响应，修复后继续。",
        }
        super().__init__(self.result["error"])


async def bounded_llm(state: Any, *, phase: str, system: str, user: str,
                      max_tokens: int = 6000, temperature: float = 0.4) -> str:
    """A complete response, with one bounded recovery for reasoning/truncation."""
    from core import cost_ledger
    from core.llm import LLMClient, LLMMessage, opening_system_prompt

    client = LLMClient()
    messages = [opening_system_prompt(system), LLMMessage(role="user", content=user)]
    budget = int(max_tokens)
    attempts = []
    for attempt in range(2):
        t0 = time.monotonic()
        resp = await client.chat(messages, tools=None, max_tokens=budget,
                                 temperature=float(temperature))
        usage = getattr(resp, "usage", None) or {}
        details = usage.get("completion_tokens_details") or {}
        reasoning_tokens = int(details.get("reasoning_tokens")
                               or usage.get("reasoning_tokens") or 0)
        reasoning_chars = len(getattr(resp, "reasoning_content", None) or "")
        content = strip_code_fence((resp.content or "").strip()).strip()
        finish = resp.finish_reason
        if finish == "length":
            kind = "truncated"
        elif finish == "content_filter":
            kind = "filtered"
        elif not content and (reasoning_tokens or reasoning_chars):
            kind = "reasoning_only"
        else:
            kind = "complete" if content else "empty"
        diagnostic = {
            "attempt": attempt + 1, "finish_reason": finish, "response_kind": kind,
            "output_budget": budget, "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": reasoning_tokens, "reasoning_chars": reasoning_chars,
            "content_chars": len(content),
        }
        attempts.append(diagnostic)
        try:
            cost_ledger.record(
                project_root=getattr(state, "project_root", None),
                run_id=getattr(state, "run_id", None), node_type=getattr(state, "node_type", "writing"),
                provider=cost_ledger.provider_label(getattr(client, "base_url", None)),
                model=getattr(client, "model", None), usage=usage,
                extra={"bounded_phase": phase, "attempt": attempt + 1},
            )
        except Exception:  # noqa: BLE001 — 观测不打断主流程
            pass
        if hasattr(state, "tokens_used"):
            state.tokens_used += int(usage.get("total_tokens") or 0)
        try:
            state.append_transcript(
                "writing_bounded_call", phase=phase, **diagnostic,
                model=getattr(client, "model", None),
                elapsed_s=round(time.monotonic() - t0, 1),
                system_chars=len(system), user_chars=len(user),
            )
        except Exception:  # noqa: BLE001
            pass
        if kind == "complete":
            return content
        # The client already retries transport failures and true blank stops.
        # Only a larger output allowance can repair a reasoning-only/length
        # result here. Never publish partial text or reasoning as manuscript.
        larger = min(32768, max(8192, budget * 2, reasoning_tokens + int(max_tokens)))
        if kind not in {"truncated", "reasoning_only"} or larger <= budget:
            break
        budget = larger
    raise WritingResponseError(phase=phase, model=getattr(client, "model", ""), attempts=attempts)


def figure_text_sample(stem: str, dirs: list[Path], limit: int = 220) -> str:
    """没有图表服务记录的图（示意图路径只交 svg/png/pdf）：从同名 svg 或 pdf 抽图内文字，当「这张图画了什么」的证据。"""
    import subprocess
    for d in dirs:
        if not d or not d.is_dir():
            continue
        svg = d / f"{stem}.svg"
        if svg.is_file():
            raw = svg.read_text(encoding="utf-8", errors="replace")
            words = [re.sub(r"<[^>]+>", "", m).strip() for m in re.findall(r"<text[^>]*>(.*?)</text>", raw, re.S)]
            words = [w for w in words if w]
            if words:
                seen: list[str] = []
                for w in words:
                    if w not in seen:
                        seen.append(w)
                return clip(" | ".join(seen), limit, "…")
        pdf = d / f"{stem}.pdf"
        if pdf.is_file():
            try:
                txt = subprocess.run(["pdftotext", str(pdf), "-"], capture_output=True, text=True, timeout=30).stdout
            except Exception:  # noqa: BLE001
                txt = ""
            words = [w for w in re.split(r"\s+", txt) if w]
            if words:
                seen = []
                for w in words:
                    if w not in seen:
                        seen.append(w)
                return clip(" | ".join(seen), limit, "…")
    return ""


def normalize_math_letters(text: str) -> tuple[str, int]:
    """把 Unicode 数学字母（U+1D400–U+1D7FF，如 𝑇 𝐴）换成普通字母；字体没有这些字，渲染成 U+FFFD。
    只碰这一段码位，不做整体 NFKC（那会把全角标点也改掉）。"""
    import unicodedata
    out: list[str] = []
    n = 0
    for ch in text:
        if 0x1D400 <= ord(ch) <= 0x1D7FF:
            base = unicodedata.normalize("NFKC", ch)
            out.append(base if base and base != ch else "?")
            n += 1
        else:
            out.append(ch)
    return "".join(out), n


def strip_code_fence(text: str) -> str:
    """模型常把 LaTeX 包在 ```latex … ``` 里；剥掉外层围栏。"""
    m = re.match(r"^```[a-zA-Z]*\s*\n(.*)\n```\s*$", text.strip(), re.S)
    return m.group(1).strip() if m else text.strip()


def extract_json(text: str) -> Any:
    """从模型回复里取出第一个 JSON 对象（容忍围栏与前后文字）。"""
    t = strip_code_fence(text)
    try:
        return json.loads(t)
    except Exception:  # noqa: BLE001
        pass
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:  # noqa: BLE001
            return None
    return None


# ── LaTeX 片段的机械检查 ────────────────────────────────────────────────────

FORBIDDEN_IN_FRAGMENT = (
    r"\\documentclass", r"\\usepackage", r"\\begin\{document\}", r"\\end\{document\}",
    r"\\maketitle", r"\\title\{", r"\\author\{", r"\\printbibliography", r"\\bibliography\{",
    r"\\section\*?\{参考文献\}", r"\\begin\{abstract\}",
)


def fragment_problems(tex: str) -> list[str]:
    problems = []
    for pat in FORBIDDEN_IN_FRAGMENT:
        if re.search(pat, tex):
            problems.append(f"片段里不该出现 {pat}")
    return problems


def cite_keys(tex: str) -> list[str]:
    keys: list[str] = []
    for m in re.finditer(r"\\(?:cite[pt]?|supercite|parencite|textcite|autocite|footcite)\*?\s*(?:\[[^\]]*\]\s*){0,2}\{([^}]*)\}", tex):
        keys.extend(k.strip() for k in m.group(1).split(",") if k.strip())
    return keys


def graphics_files(tex: str) -> list[str]:
    return [m.group(1).strip() for m in re.finditer(r"\\includegraphics\*?\s*(?:\[[^\]]*\]\s*)?\{([^}]*)\}", tex)]


def bib_keys(bib_text: str) -> dict[str, str]:
    """key → 题名（粗解析）。"""
    out: dict[str, str] = {}
    for m in re.finditer(r"@\w+\s*\{\s*([^,\s]+)\s*,(.*?)(?=\n@|\Z)", bib_text, re.S):
        key = m.group(1)
        body = m.group(2)
        t = re.search(r"title\s*=\s*[{\"](.+?)[}\"]\s*,?\s*\n", body, re.S | re.I)
        out[key] = re.sub(r"\s+", " ", t.group(1)).strip("{} ") if t else ""
    return out
