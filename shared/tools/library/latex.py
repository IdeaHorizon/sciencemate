"""Compile single-file or project-style LaTeX sources in the trusted image.

优先用 latexmk 和稿件选定的引擎。没有 latexmk 时可直接用选定的原生引擎，
由本工具管理多轮编译和参考文献。缺少原生工具时才用随包的 tectonic。

**失败分四类，各归各的下一步**（2026-09-09 修：此前四类压成一句"LaTeX 编译失败"，
界面统一建议"去查你的源码"，于是缺工具链那次模型连查三轮完全正确的稿子）：

  编译器跑完拒绝源码  → rejected          模型照 TeX 报错改稿再来
  工具链或标准字体缺失 → toolchain_missing 修复环境后再编译
  失败却没有 TeX 报错，且已知能编过的样本在同一条路上也编不过
                      → toolchain_missing 这台机器出不了 PDF（shared/lib/pdf_toolchain 实测）
  有编译器但起不来    → command_failed    平台侧执行环境故障
  人按了停止          → 取消，不是失败

判据由**知道真相的那一层**给：`_run_process` 原样交回 spawn 的 status，
`_launch_failure` 在失败当时重新检查可用的编译器。

issue #107：这是 writing 节点原本的增强版实现（single-file + structured
project、CJK 引擎自动选择、PDF 校验、路径逃逸防护）迁移上来的，取代了旧版
只支持单文件的极简实现。writing 不再同名覆盖这个工具——白名单可用，全节点
可用（跟被替换前的旧版一样是框架级默认工具，不限定 allowed_node_types）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from core import execution_target
from core import tool_errors as _errs
from core.state import State
from core.tool_registry import ToolDefinition, register_tool
from shared.lib.latex_layout import audit_latex_log

_VALID_OUTPUT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CJK_TEXT = re.compile(
    "[\u2e80-\u2eff\u3000-\u303f\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]"
)
_ENGINES = {"auto", "pdflatex", "xelatex", "lualatex"}
_LATEXMK_FLAGS = {
    "pdflatex": "-pdf",
    "xelatex": "-xelatex",
    "lualatex": "-lualatex",
}


def _error(message: str, **details: Any) -> dict[str, Any]:
    return {"status": "error", "error": message, **details}


#: TeX / biber 自己报错的那几种行。writing 的出稿报告与失败归属读的是同一份。
_TEX_ERROR_LINES = tuple(re.compile(p, re.M) for p in (
    r"^! (.+)$",
    r"^(\S+\.tex:\d+: .+)$",
    r"^(.*LaTeX Error: .+)$",
    r"^(.*Emergency stop.*)$",
    r"^(.*Runaway argument.*)$",
    r"^(.*Undefined control sequence.*)$",
    r"^(ERROR - .+)$",           # biber 的 .blg
    # Classic BibTeX reports a value/type error, then identifies the entry
    # and the executing .bst line. The paper's .log can still say PDF written.
    r"^((?:[^\n]{1,300}\n)?---[^\n]+ for entry [^\n]+\nwhile executing---line \d+ of file [^\n]+)$",
    r"^((?:Repeated entry|I was expecting [^\n]+|Illegal, [^\n]+)---line \d+ of file [^\n]+)$",
))


def tex_errors(text: str, *, limit: int = 10) -> list[str]:
    """日志里 TeX / biber **自己**说出来的错（去重、保序）。

    报错行只是事实；缺包/字体也是 TeX 报错，不能据此直接归咎稿件。
    """
    found: list[str] = []
    for pattern in _TEX_ERROR_LINES:
        found.extend(match.group(1).strip() for match in pattern.finditer(text or ""))
    return list(dict.fromkeys(line for line in found if line))[:limit]


@contextmanager
def _current_logs(compile_dir: Path, tex_name: str):
    """Read only logs produced by this compiler invocation, even on coarse-clock filesystems."""
    stem = compile_dir / Path(tex_name).stem
    paths = (stem.with_suffix(".log"), stem.with_suffix(".blg"))
    with tempfile.TemporaryDirectory(dir=compile_dir) as previous:
        preserved = []
        try:
            for path in paths:
                if path.is_file() or path.is_symlink():
                    old = Path(previous) / path.name
                    path.replace(old)
                    preserved.append((path, old))
            yield paths
        finally:
            for path, old in preserved:
                if not path.exists() and not path.is_symlink():
                    old.replace(path)


# Build resources, not manuscript inputs (.tex/.bib/graphics). An unknown custom
# class/package can be absent from the original project as well as the toolchain;
# report that uncertainty without instructing the author to rewrite the paper.
_BUILD_RESOURCE_SUFFIXES = {".sty", ".cls", ".clo", ".bbx", ".cbx", ".lbx", ".bst",
                            ".tfm", ".fd", ".def", ".cfg", ".enc", ".map", ".pfb",
                            ".otf", ".ttf"}
_STANDARD_RESOURCES = {
    "article.cls", "ctexart.cls", "size10.clo", "size11.clo", "size12.clo",
    "fontenc.sty", "lmodern.sty", "natbib.sty", "microtype.sty", "biblatex.sty",
    "numeric.bbx", "numeric.cbx", "numeric-comp.bbx", "numeric-comp.cbx",
    "authoryear.bbx", "authoryear.cbx", "plainnat.bst",
}


def missing_build_dependencies(text: str) -> list[dict[str, str]]:
    """Recognize explicit missing support files; never infer from undefined macros.

    These names are diagnostics only: they are never interpolated into TeX,
    shell commands, URLs, or requests to the package transport.
    """
    found: dict[str, dict[str, str]] = {}
    patterns = (
        r"(?:[Ff]ile|I can't find file)\s*[`'\"]([^`'\"\n]+)[`'\"]\s*(?:not found|was not found|could not be found)",
        r"(?:I can't find file|could not find (?:input )?file)\s*[`'\"]([^`'\"\n]+)[`'\"]",
        r"[Ff]ile\s+([^\s`'\"]+\.(?:sty|cls|clo|bbx|cbx|lbx|bst|tfm|fd))\s+(?:not found|missing)",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text or "", re.I):
            filename = match.group(1)
            if Path(filename).suffix.lower() not in _BUILD_RESOURCE_SUFFIXES:
                continue
            line_start = text.rfind("\n", 0, match.start()) + 1
            line_end = text.find("\n", match.end())
            line = text[line_start:line_end if line_end >= 0 else len(text)]
            fatal_style = (Path(filename).suffix.lower() in {".bbx", ".cbx"}
                           and re.search(r"Package biblatex Error: Style [^\n]+not found", text))
            # Optional .fd/.cfg lookup failures and missing .bbl on the first
            # pass are routine. Require a fatal diagnostic, not mere lookup.
            if not fatal_style and not re.search(
                    r"(?:^\s*!|(?:LaTeX|Package\s+\S+)\s+Error:|^\s*error:|I can't find file|could not find (?:input )?file)",
                    line, re.I):
                continue
            found.setdefault(filename, {"file": filename, "evidence": match.group(0)[:500]})
    # XeTeX's [lmroman10-italic]:mapping=tex-text; is an OpenType resource.
    # The same fatal diagnostic also covers classic metrics. TeX can wrap even
    # in the middle of a word, so unfold only the bounded diagnostic suffix.
    for match in re.finditer(r"\bFont [^\n=]{1,100}=", text or "", re.I):
        suffix = text[match.end():match.end() + 256].replace("\r", "").replace("\n", "")
        failure = re.match(
            r"(?:\[(?P<otf>lm(?:roman|sans|mono)[a-z0-9-]+)(?:\.otf)?\]\S*|(?P<tfm>[^\s=\[\]]+))"
            r"\s+at\s+[\d.]+pt\s+not loadable:\s*Metric \(TFM\) file or installed\s*font not found",
            suffix, re.I)
        if failure:
            filename = failure["otf"] + ".otf" if failure["otf"] else failure["tfm"] + ".tfm"
            found.setdefault(filename, {"file": filename, "evidence": match[0] + failure[0]})
    for filename, item in found.items():
        basename = Path(filename).name
        standard_font = bool(re.fullmatch(
            r"(?:(?:cm|ec|lm)[a-z]+\d+\.tfm|lm(?:roman|sans|mono)[a-z0-9-]+\.otf)", basename))
        item["origin"] = ("toolchain_dependency_missing" if basename in _STANDARD_RESOURCES or standard_font
                          else "project_or_toolchain_dependency_missing")
    return list(found.values())[:32]


def _standard_dependencies(missing: list[dict[str, str]]) -> list[str]:
    if any(item["origin"] != "toolchain_dependency_missing" for item in missing):
        return []
    return sorted(item["file"] for item in missing)


def _safe_output_name(raw: str) -> str | None:
    if raw in {".", ".."} or not _VALID_OUTPUT_NAME.fullmatch(raw):
        return None
    return raw


def _safe_main_tex(raw: str) -> Path | None:
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts or path.suffix.lower() != ".tex":
        return None
    return path


def _resolve_source_dir(state: State, raw: str) -> tuple[Path | None, str | None]:
    """把 source_dir 解析成绝对路径，边界交给统一的作用域解析器。

    以前这里自己要求"必须位于 state.root 之内"。`state.root` 是 run 缓存目录，
    而 manuscript 工程属于 writing 节点在 Project worktree 里的目录 —— 于是这道
    自制边界会把节点自己的稿子判成越界。边界只有一个真相源
    `resolve_tool_path`（worktree 内可读、只能写自己目录），这里只负责把"编译源
    不能是整棵树/必须是目录"这两条**本工具自己的**约束说清楚。
    """
    from core.project_workspace import resolve_tool_path

    try:
        path = resolve_tool_path(state, raw)
    except Exception as exc:
        return None, f"source_dir 越界或无法解析: {exc}"
    for boundary in (getattr(state, "project_worktree", None), state.root):
        if boundary is not None and path == Path(boundary).resolve():
            return None, "source_dir 不能是整个工作区根目录"
    if not path.is_dir():
        return None, f"source_dir 不存在或不是目录: {path}"
    return path, None


def _paths_overlap(first: Path, second: Path) -> bool:
    for candidate, parent in ((first, second), (second, first)):
        try:
            candidate.relative_to(parent)
        except ValueError:
            continue
        return True
    return False


def _path_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _unlink_read_only_build_copy(remove, path, exception_info) -> None:
    error = exception_info[1]
    if remove is not os.unlink or getattr(error, "winerror", None) != 5:
        raise error
    file = os.lstat(path)
    if (not stat.S_ISREG(file.st_mode) or file.st_nlink != 1
            or not file.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
        raise error
    # A private staging copy can inherit the Windows read-only bit from a material.
    os.chmod(path, stat.S_IWRITE)
    remove(path)


def _reset_workdir(workdir: Path) -> None:
    if workdir.is_symlink() or workdir.is_file():
        workdir.unlink()
    elif workdir.exists():
        shutil.rmtree(workdir, onerror=_unlink_read_only_build_copy)


def _copy_project_tree(source: Path, workdir: Path,
                       exclude_root: Path | None = None) -> list[str]:
    """把工程树拷进编译现场。**产物目录和现场本身永远跳过。**

    现场已经搬回 run 缓存，所以 source 不会再包含 workdir。但 source 仍然会
    包含**产物**目录（`<worktree>/writing/latex_build/`，上一次编译提升上去的
    PDF 就在里面）—— 那些 PDF 不是编译输入，跟着拷进现场只会让每一轮都背上
    前一轮的产物。`exclude_root` 跳的就是它。

    "整个 writing 当 source_dir"是完全合法的布局，不许因此拒绝
    （E2E v22 实测：writing 连撞 4 次"source_dir 不能与 latex_build 重叠"，
    论文改不动）。跳过就够安全了 —— 拒绝的本意是防"把自己拷进自己"的无限
    递归，跳过同样达到目的，还不堵死合法布局。
    """
    source_root = source.resolve()
    # 跳整个 **latex_build 根**，不只是本次的输出子目录 —— 后者的父目录仍在
    # source 里，照样会被拷进去（第一版就漏在这：只跳 workdir，`latex_build/`
    # 本身照拷不误）。
    excluded = [workdir.resolve()]
    if exclude_root is not None:
        excluded.append(exclude_root.resolve())
    skipped: list[str] = []
    workdir.mkdir(parents=True)
    for path in sorted(source.rglob("*")):
        resolved_early = path.resolve()
        if any(resolved_early == ex or _path_within(resolved_early, ex) for ex in excluded):
            continue                     # 构建目录：不拷自己
        rel = path.relative_to(source)
        if any(part in {".git", ".research", ".state", ".ssh", "__pycache__"} for part in rel.parts):
            continue
        from core.secrets import is_sensitive_path
        if is_sensitive_path(path):
            skipped.append(str(rel))
            continue
        if path.is_symlink():
            skipped.append(str(rel))
            continue
        resolved = path.resolve()
        if not _path_within(resolved, source_root):
            skipped.append(str(rel))
            continue
        dest = workdir / rel
        if path.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
    return skipped


PROVENANCE_NAME = "build.json"
_FINGERPRINT_SUFFIXES = {".tex", ".bib", ".cls", ".sty", ".bst"}


def _display(state: State, path: Path | None) -> str | None:
    if path is None:
        return None
    from core import paths

    return paths.display_relpath(state, path)


def _source_fingerprint(
    source: Path | None, tex_path: Path, source_text: str
) -> dict[str, Any]:
    """把"这份 PDF 是从什么源编出来的"压成**定长**的几个字段。

    不列文件清单：清单会随稿件规模增长，而 build.json 要进 Git、要进工作区
    观测事件 —— 一个会长大的字段就是把刚拆掉的那颗雷重新埋回去。

    定长仍然够用：`main_tex` + 它的哈希回答"这份 PDF 的入口是哪个 .tex"
    （review / clean 之分就在这一条上），`source_tree_sha256` 回答"整棵源码
    树后来动过没有"。要具体差异，去 Project Git 里比 —— 那才是源码的真相源。
    """
    entry_sha = hashlib.sha256(tex_path.read_bytes()).hexdigest()
    if source is None:
        return {
            "main_tex_sha256": entry_sha,
            "source_tree_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
            "source_file_count": 1,
        }
    digest = hashlib.sha256()
    count = 0
    for path in sorted(source.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix.lower() not in _FINGERPRINT_SUFFIXES:
            continue
        try:
            body = path.read_bytes()
        except OSError:
            continue
        digest.update(str(path.relative_to(source)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(body).digest())
        count += 1
    return {
        "main_tex_sha256": entry_sha,
        "source_tree_sha256": digest.hexdigest(),
        "source_file_count": count,
    }


def _promote(outdir: Path, pdf_path: Path, provenance: dict[str, Any]) -> tuple[Path, Path]:
    """把交付物从编译现场提升到产物目录。**只搬 PDF，外加一份出处。**

    "只搬这两个"是本函数的全部意义 —— 现场里那份源码副本和 TeX 中间件
    （.aux/.log/.out/.bbl）留在 run 缓存里就好：它们可由源码重算，没有人
    在下一个 session 需要它们，而它们进了 Git 目录就会变成每次编译一份
    64 KB 的观测 diff（2026-08-19 那次把整条 run 杀掉的就是它）。
    """
    outdir.mkdir(parents=True, exist_ok=True)
    delivered = outdir / pdf_path.name
    shutil.copy2(pdf_path, delivered)
    record = outdir / PROVENANCE_NAME
    record.write_text(
        json.dumps(provenance, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return delivered, record


def _read_project_tex(project_dir: Path) -> str:
    chunks: list[str] = []
    total = 0
    for path in sorted(project_dir.rglob("*.tex")):
        if total >= 5_000_000:
            break
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:2_000_000]
        except OSError:
            continue
        chunks.append(text)
        total += len(text)
    return "\n".join(chunks)


def _is_pdf_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(5) == b"%PDF-"
    except OSError:
        return False


def _select_engine(requested: str, source_text: str) -> tuple[str | None, str | None]:
    if requested not in _ENGINES:
        return None, f"engine 必须是以下之一: {', '.join(sorted(_ENGINES))}"

    if requested != "auto":
        return requested, None

    magic = re.search(r"(?im)^\s*%\s*!\s*TEX\s+(?:program|TS-program)\s*=\s*(xelatex|lualatex|pdflatex)\b", source_text)
    if magic:
        return magic.group(1).lower(), None
    unicode_engine = re.search(r"\\(?:usepackage|RequirePackage)(?:\[[^\]]*\])?\s*\{[^}]*\b(?:fontspec|unicode-math|xeCJK)\b", source_text)
    contains_cjk = bool(_CJK_TEXT.search(source_text)) or bool(unicode_engine)
    # Engine availability belongs to the trusted sandbox image contract, not
    # the host Python environment running the control plane.
    return ("xelatex" if contains_cjk else "pdflatex"), None


_COMPILERS = ("latexmk", "tectonic")
_TEX_ENGINES = ("xelatex", "pdflatex", "lualatex")
_TEXLIVE_ROOT = Path("/usr/local/texlive")


def _texlive_bin_dirs():
    """Standard host installations often absent from a service's PATH."""
    if sys.platform == "darwin":
        yield Path("/Library/TeX/texbin")
        arch = "universal-darwin"
    elif sys.platform == "linux":
        arch = f"{os.uname().machine}-linux"
    else:
        return
    for root in (_TEXLIVE_ROOT, Path.home() / "texlive"):
        for release in sorted(root.glob("[0-9][0-9][0-9][0-9]"), reverse=True):
            yield release / "bin" / arch


def _host_tex_programs(engine: str = "xelatex") -> dict[str, str | None]:
    programs = {name: shutil.which(name) for name in (*_COMPILERS, *_TEX_ENGINES)}
    if engine in _TEX_ENGINES and not programs[engine]:
        for directory in _texlive_bin_dirs():
            if binary := shutil.which(str(directory / engine)):
                # Keep the engine and its driver together. select_host_tools
                # puts just this directory first for the compiler's children.
                programs[engine] = binary
                programs["latexmk"] = shutil.which(str(directory / "latexmk"))
                break
    return programs


def _resolve_compiler(engine: str = "xelatex", *, which=None) -> tuple[str, str]:
    """Use the selected native engine before falling back to bundled XeTeX.

    A supplied lookup (e.g. a WSL execution target) is authoritative. If all
    tools are absent, preserve the spawn layer's missing-program diagnosis.
    """
    if which is None:
        which = _host_tex_programs(engine).get
    if found := which("latexmk"):
        return "latexmk", found
    if engine in _TEX_ENGINES and (found := which(engine)):
        return engine, found
    if found := which("tectonic"):
        return "tectonic", found
    if engine in _TEX_ENGINES and any(which(name) for name in _TEX_ENGINES):
        # A different engine cannot stand in for the manuscript's selection.
        # Launch the selected name so the missing-program report is precise.
        return engine, engine
    return _COMPILERS[0], _COMPILERS[0]


def tex_configuration() -> tuple[tuple[str, str], ...]:
    from core.secrets import inherited_child_environment

    environment = inherited_child_environment()
    keys = ("FONTCONFIG_FILE", "FONTCONFIG_PATH", "FONTCONFIG_SYSROOT", "TEXMFCNF",
            "TEXMFHOME", "TEXMFVAR", "TEXMFCONFIG", "TEXMFSYSVAR", "TEXMFSYSCONFIG")
    return tuple((key, environment[key]) for key in keys if key in environment)


@dataclass(frozen=True)
class HostTexTools:
    kind: str
    binary: str
    search_path: str
    configuration: tuple[tuple[str, str], ...]
    engine_binary: str | None
    bibliography_tools: tuple[tuple[str, str | None], ...]

    def helper(self, program: str) -> str | None:
        return dict(self.bibliography_tools).get(program)


def select_host_tools(engine: str = "xelatex", *, path_only: bool = False) -> HostTexTools:
    # The installer smoke test deliberately excludes the build machine's TeX.
    kind, binary = (_resolve_compiler(engine, which=shutil.which) if path_only
                    else _resolve_compiler(engine))
    search_path = os.environ.get("PATH", os.defpath)
    executable = Path(binary)
    if executable.is_absolute() and search_path.split(os.pathsep, 1)[0] != str(executable.parent):
        search_path = os.pathsep.join((str(executable.parent), search_path))
    engine_binary = shutil.which(engine, path=search_path) if kind == "latexmk" else None
    # A user bin directory often contains only frontend links. Keep the
    # requested engine name (xelatex and xetex select different formats), but
    # also let its children find the distribution's sibling executables.
    frontend = binary if kind in _TEX_ENGINES else engine_binary
    if frontend and not path_only and Path(frontend).is_symlink():
        directory = Path(frontend).resolve().parent
        if str(directory) not in search_path.split(os.pathsep):
            search_path = os.pathsep.join((search_path, str(directory)))
    helpers = tuple((name, shutil.which(name, path=search_path)) for name in ("biber", "bibtex"))
    return HostTexTools(kind, binary, search_path, tex_configuration(), engine_binary, helpers)


def absent_compilers() -> list[str]:
    """Missing build managers, using the same discovery as compilation."""
    programs = _host_tex_programs()
    return [name for name in _COMPILERS if not programs[name]]


def no_tex_engine() -> bool:
    """这台机器上一个我们认得的编译器都没有。「有没有 TeX」只有这一个问法 —— 出图、
    量字宽、测试的 skip 条件都问它，不各自 ``which("xelatex")``。"""
    if execution_target.current().kind == "wsl":
        return False  # Absence has to be established inside the selected distro.
    return not any(_host_tex_programs().values())


def _launch_failure(
    run: "CompileRun", stderr_text: str, common: dict[str, Any]
) -> dict[str, Any]:
    """编译器**没能启动**。这里回答唯一有用的问题：接下来该谁动手？

    `spawn_failed` 有两个来源，下一步完全不同，所以必须在这里分开 ——
    分不开的代价实测过：两者都显示成"LaTeX 编译失败 / Review the document
    source"，而那句话对两者**都是错的**。

      · 两个编译器都不在 PATH  → 这台机器缺东西，**人**去装（模型改稿无用）
      · 有编译器但进程起不来   → 沙箱/隔离后端的问题，**我们**去查

    判据是**现算**的（每次失败重新 `which` 一遍），不是开局采样的快照：装好
    texlive 之后下一次调用就该自己好起来，不该被上一次的记录关在门外。
    """
    if run.execution_target:
        missing = run.toolchain_missing
        program = run.commands[-1][0] if run.commands else run.argv0
        recovery = (
            f"在执行目标 {run.execution_target} 内安装 Linux 原生 TeX 工具链（如 `sudo apt install texlive-xetex latexmk biber`），"
            "或将项目执行目标切换回已安装编译器的环境；不要改写稿件内容或改派 Experiment 代替 Writing 出稿。"
            if missing
            else f"检查执行目标 {run.execution_target} 中 {program} 的受管启动日志（stderr_tail）；"
                 "这是执行环境/隔离启动故障，不是稿件源码错误。"
        )
        return _error(
            f"{run.execution_target} 未找到所选 TeX 工具链（需要 {program}）。" if missing
            else f"{run.execution_target} 无法启动 {program}，请查看受管执行回执。",
            error_code=_errs.TOOLCHAIN_MISSING if missing else _errs.COMMAND_FAILED,
            blocker_owner="environment",
            recovery=recovery,
            stderr_tail=stderr_text[-1500:],
            execution_target=run.execution_target,
            **common,
        )
    programs = _host_tex_programs(common.get("engine", "xelatex"))
    absent = [name for name in _COMPILERS if not programs[name]]
    engines = [name for name in _TEX_ENGINES if programs[name]]
    tail = stderr_text[-1500:]
    if len(absent) == len(_COMPILERS):
        if engines:
            failed = Path(run.commands[-1][0]).stem if run.commands else run.compiler
            return _error(
                f"已检测到 TeX 引擎 {', '.join(engines)}；本次所需程序 {failed!r} 未能启动。"
                "这是所选引擎或参考文献依赖缺失，不能解释为机器没有 LaTeX。",
                error_code=_errs.TOOLCHAIN_MISSING,
                blocker_owner="environment",
                recovery=f"在同一 TeX 发行版中安装或修复 {failed}，保留稿件与文献后端后重新编译。",
                available_engines=engines, missing_program=failed,
                stderr_tail=tail, **common,
            )
        return _error(
            "这台机器上没有 LaTeX 工具链："
            + "、".join(_COMPILERS)
            + " 都不在 PATH 上，编译器进程没能启动。"
            "**这与稿件内容无关**——改 LaTeX 源码不会让它变好，重试也不会。"
            "把这一条当作环境 blocker 上报，别继续尝试编译。",
            error_code=_errs.TOOLCHAIN_MISSING,
            blocker_owner="environment",
            recovery="需要在运行 harness 的机器上装 LaTeX："
                     "Linux `apt install texlive-full latexmk`，"
                     "或把 tectonic 放进 PATH。装好后重新编译即可。",
            missing_compilers=list(_COMPILERS),
            stderr_tail=tail,
            **common,
        )
    return _error(
        f"编译器 {run.argv0!r} 没能启动（隔离后端/沙箱问题，不是稿件问题）："
        + (tail.strip().splitlines() or [""])[-1][:300],
        error_code=_errs.COMMAND_FAILED,
        blocker_owner="environment",
        recovery="这是平台侧的执行环境故障，改稿件无用；请把 stderr_tail 交给平台维护者。",
        available_compilers=[n for n in _COMPILERS if n not in absent],
        stderr_tail=tail,
        **common,
    )


async def _run_process(
    state: State,
    command: list[str],
    cwd: Path,
    timeout: float,
    *,
    home: str = "host",
    network: bool = False,
    target_path: str | None = None,
) -> tuple[str, int | None, bytes, bytes]:
    """起编译进程，**原样交回 spawn 的 status**（done / cancelled / timeout / spawn_failed）。

    以前这里把 status 压成两个信号：timeout→`(None, …, True)`、spawn_failed→**退出码
    127**、其余（含 cancelled）→退出码原样。压平之后下游只剩"退出码非零"一种事实，
    于是三件完全不同的事在界面上是同一句话：

      · 稿子里有 TeX 错误        → 模型改源码就能过
      · 这台机器没装 latexmk     → 模型改多少次都没用，要人去装
      · 人按了停止               → 谁都没错

    2026-09-09 实测第二种：三轮 `bwrap: execvp latexmk: No such file or directory`
    全部显示成"LaTeX 编译失败 / Review the document source"，模型三轮都在查一份
    完全正确的稿子。**归属只能在知道真相的那一层定**，而知道的就是这里。

    2026-09-15 node20 又见同一病、另一个长相：Landlock 启动器自己起来了，`os.execvp
    latexmk` 才 ENOENT —— 启动器以 traceback + 非零码退出，咽喉把它记成 done/rc≠0，
    这里原样交出去仍是「编译失败」。bwrap / sandbox-exec 自己 execvp 失败也是同一形状
    （普通非零码，09-09 那三轮其实从来不是 spawn_failed）。所以「载荷没起来」这句话
    改由**墙的最内层**（我们自己的启动器）说：stderr 一行 `HARNESS_ISOLATION_ERROR
    exec_failed:…`，咽喉读到即报 spawn_failed（`core.isolation.launcher_refusal`）。

    走唯一咽喉：后端由它选、kill_event / 超时 / 整组清扫 / 记账都在那里。
    以前这里自己 prepare_attempt_command + create_subprocess_exec，是三处
    「已在墙内但绕开咽喉」之一（PR C 收掉）。
    """
    from core.sandbox import SandboxLimits
    from shared.lib.cancellable_subprocess import spawn_and_wait

    writable = [cwd]
    options = {}
    environment = {"PATH": target_path} if target_path is not None else {}
    if home == "own" and execution_target.current().kind == "local":
        # A networked probe has a disposable HOME. Pass only its public
        # bundle cache across the boundary, never the shared application
        # cache or manuscript output. Formats and helper state stay private.
        from core.isolation._native import cache_root
        from shared.lib.private_files import mkdir_private

        cache = cache_root().resolve() / "sciencemate-tectonic"
        if cache.is_symlink() or cache.resolve() != cache:
            return "spawn_failed", None, b"", b"TeX package cache was redirected"
        if network:
            mkdir_private(cache)
            writable.append(cache)
            helper = shutil.which("biber", path=target_path)
            if helper and Path(helper).is_absolute() and Path(helper).is_file():
                options["sandbox_read_grants"] = [Path(helper).resolve()]
        elif cache.is_dir():
            options["readonly_roots"] = [cache]
        if cache.is_dir():
            environment["TECTONIC_CACHE_DIR"] = str(cache)
        options["sandbox_private_cache"] = True

    status, returncode, stdout, stderr = await spawn_and_wait(
        *command,
        state=state,
        timeout=max(1.0, float(timeout)),
        cwd=str(cwd),
        writable_roots=writable,
        sandbox_home=home,
        network_access=network,
        sandbox_environment=environment or None,
        **options,
        sandbox_limits=SandboxLimits(
            memory_bytes=4 * 1024**3,
            cpus=2,
            pids=128,
            walltime_seconds=max(1, int(timeout)),
            storage_bytes=4 * 1024**3,
            output_bytes=16 * 1024**2,
        ),
    )
    return status, returncode, stdout, stderr


def _remaining_timeout(deadline: float) -> float:
    return max(0.1, deadline - asyncio.get_running_loop().time())


class CompileRun(NamedTuple):
    """一次编译跑完之后的**全部事实**。判决在 `_compile_latex` 里下，这里只记录。

    以前这是个 6 元组，最后一位 `sequence_error` **恒为 None** —— 那是更早以前
    "latexmk 失败就退回逐轮 pdflatex+bibtex" 那套多命令脚手架的残骸；脚手架删了，
    槽位留着，`if sequence_error:` 于是成了一条永不执行的死路。留着空槽比没有更糟：
    读代码的人以为"起不来"已经有人处理了。具名字段就没有藏得住的空槽。
    """

    status: str                    # done / cancelled / timeout / spawn_failed / unknown
    returncode: int | None
    commands: list[list[str]]
    stdout: bytes
    stderr: bytes
    compiler: str                  # "latexmk" / "tectonic"
    argv0: str
    workdir: str | None = None

    dependency_acquisitions: tuple[dict[str, Any], ...] = ()
    missing_dependencies: tuple[dict[str, str], ...] = ()
    final_diagnostics: str | None = None
    execution_target: str | None = None
    toolchain_missing: bool = False


def unconfirmed_compile_result(run: CompileRun, **facts: Any) -> dict[str, Any]:
    """A compiler's unconfirmed process scope cannot become a source error."""
    from shared.lib.cancellable_subprocess import process_tree_receipt

    if run.workdir:
        facts.setdefault("staging_path", run.workdir)
    stderr = (run.stderr or b"").decode("utf-8", errors="replace")
    return {**facts, "status": "unknown", "error_code": "unconfirmed_tool_outcome",
            "outcome": "unknown", "execution_outcome": "unconfirmed",
            "do_not_resubmit": True, "safe_to_retry": False,
            "returncode": None, "compiler": run.compiler, "commands": run.commands,
            "dependency_acquisitions": list(run.dependency_acquisitions),
            "missing_dependencies": list(run.missing_dependencies),
            "process_tree_receipt": process_tree_receipt(stderr),
            "stdout_tail": (run.stdout or b"").decode("utf-8", errors="replace")[-1500:],
            "stderr_tail": stderr[-1500:],
            "error": "The compiler process scope is unconfirmed. Runtime retains the original action; reconcile it before recompiling."}


async def run_tex(
    state: State | None,
    compile_dir: Path,
    tex_name: str,
    engine: str,
    timeout: float,
    *,
    network: bool = False,
    recorder: bool = False,
    acquire_dependencies: bool = True,
    host_tools: HostTexTools | None = None,
) -> CompileRun:
    """把 ``compile_dir/tex_name`` 编成 PDF —— **框架的每一次 TeX 编译都走这里。**

    调用方：稿件（``compile_latex``）、PDF 实测（``shared.lib.pdf_toolchain``）、示意图的
    tikz 后端（``nodes/postprocess/tools/figure.py::_finish_tikz_render``）和它排版前的
    量字宽道次（``nodes/postprocess/text_metrics``）。「用哪个编译器、跑在哪堵墙后、住哪个
    家」只在这里答一次：写死 ``xelatex`` 的出图路径曾经是第二个答案 —— 只有随包 tectonic
    的 Windows 上示意图一张都出不来，而 PDF 实测说「能」。

    墙：可写的只有 ``compile_dir``（``_run_process`` 的 ``writable_roots``）。家：latexmk 是
    用户的 TeX Live（``host``），tectonic 是平台自带的（``own``），见下面分支里的注释。
    ``state`` 为 None = 框架自己发起、不属于任何 run 的编译：没有停止按钮，也不记 transcript。

    网：**默认断网**（墙在 macOS / Linux 上真断，Windows 上断不了、记在账上）。tectonic 按
    需联网取宏包，而稿子是模型写的 —— 让它在墙里联网，``\\input{把数据编进文件名}`` 就是
    一条外带通道（「网络与数据不同框」）。所以 ``network=True`` 只给框架**自己写死**的样本
    （``shared.lib.pdf_toolchain.acquire_packages`` 取宏包进缓存），模型的稿子永远断网、用
    缓存里的包；没有别的调用方打开它由 ``tests/test_pdf_toolchain_is_measured.py`` 扫盘钉住。
    明确缺构建依赖、或没有 TeX 报错的取 bundle 失败，最多触发一次可信固定 profiles
    取包与一次断网重编。未定义宏属于源码接口错误，不触发取包。measure 禁止另开补包循环。
    """
    deadline = asyncio.get_running_loop().time() + timeout
    commands: list[list[str]] = []
    stdout_parts: list[bytes] = []
    stderr_parts: list[bytes] = []
    acquisitions: list[dict[str, Any]] = []
    missing: list[dict[str, str]] = []
    current: str | None = None
    target = execution_target.current()
    target_path = None

    async def run(command: list[str], *, home: str = "host") -> tuple[str, int | None]:
        if asyncio.get_running_loop().time() >= deadline:
            return "timeout", None
        if execution_target.current() != target:
            stderr_parts.append(b"The execution target changed after TeX discovery.")
            return "spawn_failed", None
        if host_tools and tex_configuration() != host_tools.configuration:
            stderr_parts.append(b"The TeX environment changed after toolchain selection. Start a fresh build to apply it.")
            return "spawn_failed", None
        # network 只从 run_tex 的参数来，不在分支里另给。
        commands.append(command)
        status, returncode, stdout, stderr = await _run_process(
            state,
            command,
            compile_dir,
            _remaining_timeout(deadline),
            home=home,
            network=network,
            **({"target_path": target_path} if target_path is not None else {}),
        )
        stdout_parts.append(stdout)
        stderr_parts.append(stderr)
        return status, returncode

    wsl_programs: dict[str, str] = {}
    if target.kind == "wsl":
        if host_tools is not None:
            return CompileRun("spawn_failed", None, [], b"",
                              b"The execution target changed after host TeX selection.",
                              host_tools.kind, host_tools.binary,
                              workdir=str(compile_dir), execution_target=target.spec)
        names = (*_COMPILERS, *_TEX_ENGINES, "biber", "bibtex")
        probe = [
            "python3", "-I", "-c",
            "import json, os, shutil, sys; "
            "print(json.dumps([os.environ.get('PATH', ''), "
            "{name: shutil.which(name) for name in sys.argv[1:]}]))",
            *names,
        ]
        status, returncode, stdout, stderr = await _run_process(
            state, probe, compile_dir, _remaining_timeout(deadline), network=False,
        )
        if status != "done" or returncode != 0:
            return CompileRun(status if status != "done" else "spawn_failed", returncode,
                              [probe], stdout, stderr, "TeX discovery", "python3",
                              workdir=str(compile_dir), execution_target=target.spec)
        try:
            target_path, observed = json.loads(stdout)
            if not isinstance(target_path, str) or not isinstance(observed, dict):
                raise ValueError("Invalid TeX discovery result")
        except (ValueError, TypeError):
            return CompileRun("spawn_failed", returncode, [probe], stdout,
                              b"Invalid TeX discovery result", "TeX discovery", "python3",
                              workdir=str(compile_dir), execution_target=target.spec)
        programs = {
            name: path for name in names
            if isinstance((path := observed.get(name)), str)
            and path.startswith("/") and not path.lower().endswith(".exe")
        }
        wsl_programs = programs
        kind, binary = _resolve_compiler(engine, which=programs.get)
        if kind not in programs:
            return CompileRun("spawn_failed", None, [], b"", b"", kind, binary,
                              workdir=str(compile_dir), execution_target=target.spec,
                              toolchain_missing=True)
        compiler_dir = str(PurePosixPath(binary).parent)
        if target_path.split(":", 1)[0] != compiler_dir:
            target_path = f"{compiler_dir}:{target_path}"
    else:
        host_tools = host_tools or select_host_tools(engine)
        kind, binary, target_path = host_tools.kind, host_tools.binary, host_tools.search_path
    if kind == "latexmk":
        command = [
            binary,
            _LATEXMK_FLAGS[engine],
            "-norc",              # imported project rc files are executable Perl
            "-no-shell-escape",
            "-cd-",               # caller owns the chosen project working root
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-file-line-error",
        ]
        if recorder:
            command.append("-recorder")
        command.append(tex_name)
        status, returncode = await run(command)
    elif kind in _TEX_ENGINES:
        command = [binary, "-no-shell-escape", "-interaction=nonstopmode",
                   "-halt-on-error", "-file-line-error"]
        if recorder:
            command.append("-recorder")
        command.append(tex_name)
        bcf = compile_dir / (Path(tex_name).stem + ".bcf")
        previous_bcf = bcf.stat().st_mtime_ns if bcf.is_file() else None
        status, returncode = await run(command)
        if status == "done" and returncode == 0:
            aux = compile_dir / (Path(tex_name).stem + ".aux")
            helper = ("biber" if bcf.is_file() and bcf.stat().st_mtime_ns != previous_bcf else
                      "bibtex" if aux.is_file() and r"\bibdata{" in aux.read_text(
                          encoding="utf-8", errors="replace") else None)
            if helper:
                # Ask the selected distribution first, preserving its engine /
                # biblatex compatibility. Never silently rewrite the manuscript.
                # Every pass uses the same PATH, including helpers started by
                # latexmk, tectonic, or the selected engine itself.
                helper_binary = (
                    wsl_programs.get(helper)
                    if target.kind == "wsl"
                    else (host_tools.helper(helper) if host_tools else None)
                )
                status, returncode = await run([helper_binary or helper, Path(tex_name).stem])
            # Cross-references and bibliography need repeated TeX passes. Bound
            # convergence by the same deadline and record every actual command.
            previous = None
            for iteration in range(4):
                if status != "done" or returncode != 0:
                    break
                status, returncode = await run(command)
                digest = hashlib.sha256()
                for suffix in (".aux", ".toc", ".out"):
                    path = compile_dir / (Path(tex_name).stem + suffix)
                    if path.is_file():
                        digest.update(suffix.encode() + path.read_bytes())
                current_digest = digest.hexdigest()
                if current_digest == previous:
                    break
                previous = current_digest
            else:
                if status == "done" and returncode == 0:
                    returncode = 1
                    stderr_parts.append(b"Cross-reference files did not converge within five TeX passes")
    else:  # tectonic：自己按需取包 + 多轮 + BibTeX/Biber，单条命令即可。
        # 包缓存单独传递。格式文件和字体缓存仍写入沙盒提供的私有家目录。
        # latexmk 走系统的 TeX Live，是用户的程序（home="host"：个人宏包在 TEXMFHOME 里）。
        # --keep-logs 让它落 <stem>.log，版式审计要读。engine（xelatex/pdflatex）对 tectonic
        # 无意义：它就是 XeTeX（xelatex 的超集）。
        command = [binary, "--untrusted", "--keep-logs"]
        if not network:
            # Defense in depth: no network lookup even on an OS backend whose
            # network boundary is only observed rather than enforceable.
            command.append("--only-cached")

        async def compile_once():
            from shared.lib import pdf_toolchain

            # Resolve again on the offline retry after a cold-cache download.
            args = command.copy()
            if not network and target.kind == "local" and pdf_toolchain.needs_offline_bundle():
                from shared.lib.tectonic_bundle import verified_bundle

                try:
                    bundle = verified_bundle()
                except (OSError, ValueError) as exc:
                    stderr_parts.append(str(exc).encode())
                    return "spawn_failed", None, str(exc), []
                if bundle is not None:
                    args.extend(["--bundle", str(bundle)])
            args.extend(["--outdir", str(compile_dir), tex_name])
            with _current_logs(compile_dir, tex_name) as logs:
                status, code = await run(args, home="own")
                if status in {"unknown", "cancelled"}:
                    return status, code, None, []
                pieces = [p.read_text(encoding="utf-8", errors="replace") for p in logs
                          if p.is_file() and not p.is_symlink()]
                pieces.extend(part.decode("utf-8", errors="replace")
                              for part in stdout_parts[-1:] + stderr_parts[-1:])
                diagnostic = "\n".join(pieces)
                return status, code, diagnostic, missing_build_dependencies(diagnostic)

        status, returncode, current, missing = await compile_once()
        # A preview and the final paper may fail on the same font despite edits.
        # Always try the real document offline. Do not rerun a completed set of
        # fixed probes that just failed to supply the same standard resources.
        should_acquire = (not network and acquire_dependencies and status == "done"
                          and returncode != 0 and (bool(missing) or not tex_errors(current)))
        memo = getattr(state, "hook_state", None)
        dependency_key = None
        if should_acquire:
            from shared.lib import pdf_toolchain

            if memo is not None and (resources := _standard_dependencies(missing)):
                dependency_key = {
                    "files": resources, "identity": pdf_toolchain.identity(host_tools),
                }
                if memo.get("_unresolved_tex_dependencies") == dependency_key:
                    should_acquire = False
                    stderr_parts.append(b"Previous probes could not supply these dependencies.")
        if should_acquire:
            trigger = {"kind": "missing_build_dependencies" if missing else "pre_tex_failure",
                       "missing_dependencies": missing}
            failed = await pdf_toolchain.acquire_packages(
                state, attempts=acquisitions, trigger=trigger, host_tools=host_tools,
            )
            if isinstance(failed, CompileRun):
                return failed._replace(commands=[*commands, *failed.commands],
                    stdout=b"\n".join([*stdout_parts, failed.stdout]),
                    stderr=b"\n".join([*stderr_parts, failed.stderr]),
                    dependency_acquisitions=tuple(acquisitions))
            if failed:
                stderr_parts.append(f"error: 联网取宏包没成功：{failed}".encode("utf-8"))
            # Environment preparation has its own recorded global deadline;
            # the source receives exactly one fresh offline compilation budget.
            deadline = asyncio.get_running_loop().time() + timeout
            status, returncode, current, missing = await compile_once()
            if (dependency_key and not failed and status == "done" and returncode != 0
                    and _standard_dependencies(missing) == dependency_key["files"]):
                memo["_unresolved_tex_dependencies"] = dependency_key
            retry_observation = {
                "network": False, "status": status, "returncode": returncode,
                "missing_dependencies": missing,
            }
            if acquisitions:
                acquisitions[-1]["offline_retry"] = retry_observation
            if state is not None:
                try:
                    state.append_transcript("pdf_dependency_offline_retry", retry=retry_observation)
                except OSError:
                    pass
    return CompileRun(
        status=status,
        returncode=returncode,
        commands=commands,
        stdout=b"\n".join(stdout_parts),
        stderr=b"\n".join(stderr_parts),
        compiler=kind,
        argv0=binary,
        workdir=str(compile_dir),
        dependency_acquisitions=tuple(acquisitions),
        missing_dependencies=tuple(missing),
        final_diagnostics=current,
        execution_target=target.spec if target.kind == "wsl" else None,
    )


def _copied_input_hashes(workdir: Path) -> dict[str, str]:
    return {path.relative_to(workdir).as_posix(): "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            for path in workdir.rglob("*") if path.is_file() and not path.is_symlink()}


def _recorded_project_inputs(workdir: Path, compile_dir: Path, stem: str,
                             main_relative: str, before: dict[str, str]) -> dict[str, Any]:
    """Map TeX's recorder back to copied project inputs, excluding system files.

    BibTeX/Biber inputs are also read from their generated logs/control file;
    TeX's .fls alone does not observe the bibliography processor.
    """
    recorder = compile_dir / f"{stem}.fls"
    observed: set[str] = {main_relative}
    lookup_basenames: set[str] = set()
    generated_paths: set[str] = set()
    generated = {".aux", ".log", ".bcf", ".blg", ".out", ".fls", ".fdb_latexmk",
                 ".toc", ".lof", ".lot", ".xdv", ".dvi"}
    limitations = []
    if recorder.is_file():
        recorder_lines = recorder.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in recorder_lines:
            if line.startswith("OUTPUT "):
                raw_output = Path(line[7:].strip().strip('"'))
                output = raw_output.resolve() if raw_output.is_absolute() else (compile_dir / raw_output).resolve()
                if output.is_relative_to(workdir.resolve()):
                    generated_paths.add(output.relative_to(workdir.resolve()).as_posix())
        for line in recorder_lines:
            if not line.startswith("INPUT "):
                continue
            raw = Path(line[6:].strip().strip('"'))
            path = raw.resolve() if raw.is_absolute() else (compile_dir / raw).resolve()
            if path.suffix.lower() in {".tex", ".sty", ".cls", ".def", ".cfg", ".bst", ".bbx", ".cbx", ".ttf", ".otf"}:
                lookup_basenames.add(path.name)
            if not path.is_relative_to(workdir.resolve()):
                continue
            local = path.relative_to(workdir.resolve()).as_posix()
            if local in generated_paths or local not in before:
                continue  # compiler-created auxiliary files are not editable input
            if path.suffix.lower() == ".bbl" and path.is_file():
                # An unchanged supplied .bbl is a valid source-only bibliography.
                # A newly generated .bbl is covered by its actual .bib below.
                if "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() != before[local]:
                    continue
            observed.add(local)
        mode = "tex_recorder"
    else:
        mode = "project_fallback"
        prefix = compile_dir.relative_to(workdir) / stem
        entry_products = {str(prefix) + suffix for suffix in generated | {".pdf"}}
        observed.update(name for name in before if name not in entry_products)
        limitations.append("This compiler did not emit a recorder; project files are a conservative fallback")

    bibliography_paths = set()
    bcf = compile_dir / f"{stem}.bcf"
    if bcf.is_file():
        import xml.etree.ElementTree as ET
        try:
            document = ET.fromstring(bcf.read_text(encoding="utf-8", errors="replace"))
            bibliography_paths.update(element.text.strip() for element in document.iter()
                                      if element.tag.rsplit("}", 1)[-1] == "datasource" and element.text)
        except ET.ParseError:
            limitations.append("Bibliography control XML could not be parsed")
    blg = compile_dir / f"{stem}.blg"
    if blg.is_file():
        log = blg.read_text(encoding="utf-8", errors="replace")
        bibliography_paths.update(re.findall(r"Database file #\d+:\s*(.+)", log))
        bibliography_paths.update(re.findall(r"Found BibTeX data source ['\"](.+?)['\"]", log))
    for raw in bibliography_paths:
        path = (compile_dir / raw).resolve()
        if path.is_relative_to(workdir.resolve()):
            local = path.relative_to(workdir.resolve()).as_posix()
            if local in before:
                observed.add(local)
    # Successful simple/older toolchains may omit a bibliography control file.
    # Conservatively retain .bib files, rather than silently losing references.
    if not bibliography_paths:
        bibs = [name for name in before if Path(name).suffix.lower() == ".bib"]
        if bibs:
            observed.update(bibs)
            limitations.append("Bibliography processor inputs unavailable; all project .bib files retained")
    return {"mode": mode, "files": [{"path": name, "sha256": before[name]}
                                      for name in sorted(observed) if name in before],
            "limitations": limitations,
            "lookup_basenames": sorted(lookup_basenames),
            "generated_paths": sorted(generated_paths),
            "scope": "Copied project inputs and bibliography controls; system packages/fonts and arbitrary Python I/O are not fully captured"}


async def _compile_latex(
    state: State,
    tex_source: str | None = None,
    output_name: str = "paper",
    timeout: int = 180,
    bibtex_source: str | None = None,
    source_dir: str | None = None,
    main_tex: str = "main.tex",
    engine: str = "auto",
    project_cwd: str = "main",
    record_dependencies: bool = False,
    **_: Any,
) -> dict[str, Any]:
    """Compile either tex_source or a project directory into a fresh PDF."""
    safe_output_name = _safe_output_name(output_name)
    if not safe_output_name:
        return _error("output_name 只能包含字母、数字、点、下划线和连字符，且不能是路径")
    if project_cwd not in {"main", "root"}:
        return _error("project_cwd must be main or root")

    has_source = bool(tex_source and tex_source.strip())
    has_project = bool(source_dir and source_dir.strip())
    if has_source == has_project:
        return _error("必须且只能提供 tex_source 或 source_dir 其中之一")

    from core import paths

    # 现场（run 缓存，随便清空）和产物（节点 Git 目录，只放 PDF + build.json）
    # 是两个目录 —— 见 paths.latex_build_dir 的 docstring。
    workdir = paths.latex_scratch_dir(state, output_name=safe_output_name)
    outdir = paths.latex_build_dir(state, output_name=safe_output_name)
    from core.side_effect_contract import promised_read_only
    protected = promised_read_only(state) is not None
    if protected:
        from uuid import uuid4
        from core.project_workspace import resolve_tool_path, run_scratch_directory

        # Keep compiler writes private. A protected build gets a fresh
        # publication directory and never resets an earlier project's files.
        name = f"{safe_output_name}-{uuid4().hex}"
        scratch = run_scratch_directory(state)
        workdir = resolve_tool_path(state, str(scratch / name), write=True)
        target = outdir.parent if state.project_worktree is not None else scratch / "outputs"
        outdir = resolve_tool_path(state, str(target / name), write=True)
    source: Path | None = None
    safe_main_tex: Path | None = None
    skipped_project_paths: list[str] = []

    if has_project:
        source, source_error = _resolve_source_dir(state, source_dir or "")
        if source_error:
            return _error(source_error)
        safe_main_tex = _safe_main_tex(main_tex)
        if not safe_main_tex:
            return _error("main_tex 必须是 source_dir 内的相对 .tex 路径，且不能包含 '..'")
        assert source is not None
        # 只拒**真正退化**的：source 落在这一轮会被清空的两个目录里的任何一个
        # （现场、产物）。source **包含**产物目录是合法的常见布局，
        # 交给 _copy_project_tree 跳过即可。
        source_resolved = source.resolve()
        requested_main = (source_resolved / safe_main_tex).resolve()
        if not requested_main.is_relative_to(source_resolved):
            return _error("main_tex resolves outside source_dir; no source or build directory was modified")
        if not requested_main.is_file():
            return _error(f"main_tex 不存在: {safe_main_tex}")
        for wiped in (workdir, outdir):
            wiped_resolved = wiped.resolve()
            if source_resolved == wiped_resolved or _path_within(source_resolved, wiped_resolved):
                return _error(
                    "source_dir 不能是 latex_build 输出目录本身或它的子目录"
                    "（构建前会被清空）。请把稿件源放在 latex_build 之外，"
                    f"例如 {source_resolved.parent.name}/ 下的工程目录。"
                )
            if requested_main == wiped_resolved or _path_within(requested_main, wiped_resolved):
                return _error("main_tex is inside a latex_build directory that this compilation would reset; move or copy the source to a dedicated source directory. No files were removed.")

    # 两个都先清空。产物目录也必须清 —— 否则一次失败的编译会把上一轮的 PDF
    # 留在原地冒充这一轮的交付物（下游只按路径取件，认不出它是旧的）。
    if not protected:
        _reset_workdir(workdir)
        _reset_workdir(outdir)

    if has_project:
        assert source is not None
        assert safe_main_tex is not None
        skipped_project_paths = _copy_project_tree(
            source, workdir, exclude_root=paths.latex_build_dir(state))
        tex_path = workdir / safe_main_tex
        if not tex_path.is_file():
            return _error(f"main_tex 不存在: {safe_main_tex}")
        source_text = _read_project_tex(workdir)
        source_mode = "project"
    else:
        workdir.mkdir(parents=True)
        tex_path = workdir / f"{safe_output_name}.tex"
        tex_path.write_text(tex_source or "", encoding="utf-8")
        source_text = tex_source or ""
        source_mode = "single_file"

    if bibtex_source:
        (tex_path.parent / f"{tex_path.stem}.bib").write_text(
            bibtex_source,
            encoding="utf-8",
        )

    selected_engine, engine_error = _select_engine(engine, source_text)
    if engine_error:
        return _error(engine_error, requested_engine=engine)
    assert selected_engine is not None

    compile_dir = workdir if has_project and project_cwd == "root" else tex_path.parent
    tex_argument = tex_path.relative_to(compile_dir).as_posix()
    build_entry = compile_dir / tex_path.name
    # An imported tree can contain old products and latexmk timestamps. Neither
    # an old PDF nor an old recorder may become this run's successful output.
    for suffix in (".pdf", ".aux", ".log", ".out", ".fls", ".fdb_latexmk"):
        build_entry.with_suffix(suffix).unlink(missing_ok=True)
    source_fingerprint = _source_fingerprint(workdir if has_project else None, tex_path, source_text)
    copied_inputs = _copied_input_hashes(workdir) if record_dependencies else {}
    host_tools = select_host_tools(selected_engine) if execution_target.current().kind != "wsl" else None
    run = await run_tex(state, compile_dir, tex_argument, selected_engine, timeout,
                        recorder=record_dependencies, host_tools=host_tools)
    returncode = run.returncode
    commands = run.commands

    decoded_stdout = run.stdout.decode("utf-8", errors="replace")
    decoded_stderr = run.stderr.decode("utf-8", errors="replace")
    if run.status == "unknown":
        return unconfirmed_compile_result(run, engine=selected_engine,
            source_mode=source_mode, workdir=str(workdir), output_dir=str(outdir))
    build_log_path = compile_dir / f"{tex_path.stem}.harness-build.log"
    command_text = "\n".join(" ".join(command) for command in commands)
    build_log_path.write_text(
        f"commands:\n{command_text}\n\nstdout:\n{decoded_stdout}\n\nstderr:\n{decoded_stderr}\n"
        + "\ndependency_acquisitions:\n"
        + json.dumps(list(run.dependency_acquisitions), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    final_log_path = build_entry.with_suffix(".log")
    result_log_path = final_log_path if final_log_path.exists() else build_log_path
    final_log_text = result_log_path.read_text(encoding="utf-8", errors="replace")
    layout_audit = audit_latex_log(final_log_text)

    common = {
        "engine": selected_engine,
        "source_mode": source_mode,
        # workdir = 编译现场（run 缓存，日志在这儿，失败时来这里看）；
        # output_dir = 交付目录（节点 Git 目录，成功后只有 PDF + build.json）。
        "workdir": str(workdir),
        "output_dir": str(outdir),
        "log_path": str(result_log_path),
        "build_log_path": str(build_log_path),
        "commands": commands,
        "returncode": returncode,
        "skipped_project_paths": skipped_project_paths,
        "layout_audit": layout_audit,
        "project_cwd": project_cwd,
        "compile_directory": str(compile_dir),
        "dependency_acquisitions": list(run.dependency_acquisitions),
    }
    if run.status == "spawn_failed":
        return _launch_failure(run, decoded_stderr, common)
    if run.status == "timeout":
        return {
            "status": "timeout",
            "timeout_s": timeout,
            **common,
        }
    if run.status == "cancelled":
        # 人按了停止。这不是稿子的问题、也不是我们的 bug —— 压成"编译失败"会让
        # 模型回头去改一份没毛病的稿子（这正是压平 status 的代价）。
        return {"status": "cancelled", "error": "编译被取消（有人停止了这次运行）",
                "error_code": _errs.REJECTED,
                "recovery": "本次没有交付 PDF；后续执行由用户决定。", **common}

    pdf_path = build_entry.with_suffix(".pdf")
    if returncode != 0:
        blg = build_entry.with_suffix(".blg")
        diagnostics = run.final_diagnostics if run.final_diagnostics is not None else "\n".join((
            final_log_text,
            blg.read_text(encoding="utf-8", errors="replace") if blg.is_file() else "",
            decoded_stdout,
            decoded_stderr,
        ))
        errors = tex_errors(diagnostics)
        missing = list(run.missing_dependencies) or missing_build_dependencies(diagnostics)
        if missing:
            standard = bool(_standard_dependencies(missing))
            return _error(
                "LaTeX 构建依赖缺失：" + "、".join(item["file"] for item in missing),
                error_code=_errs.TOOLCHAIN_MISSING,
                failure_kind=("toolchain_dependency_missing" if standard else "build_dependency_missing"),
                missing_dependencies=missing, latex_errors=errors,
                **({"blocker_owner": "environment"} if standard else {}),
                recovery=(
                    f"{run.compiler} 缺少标准排版依赖。请保留稿件源码，停止反复改稿或重编，"
                    "先交付可编辑源码并上报环境问题。补齐依赖或启用完整 TeX Live 后再编译。"
                    if standard else
                    "缺少构建资源；目前不能确认它属于原工程未附的自定义依赖还是工具链。"
                    "核对原工程附件与工具链安装，补齐明确列出的依赖后重编；保留当前源码。"
                ),
                stdout_tail=decoded_stdout[-3000:], stderr_tail=decoded_stderr[-1500:], **common,
            )
        if not errors:
            # 编译器起来了、失败了，却**一句 TeX 报错都没留下**。这不能直接当成稿子的错：
            # 2026-09-23 干净 Windows 上 tectonic 每次 5 秒 `os error 5`，日志是空的，
            # 旧代码照样说「改那一节再编」，writing 就去改了一份没毛病的稿子，调度器又
            # 花半小时自己排查平台。判据在这里现算：拿一份**已知能编过**的样本走同一条路
            # 再编一次 —— 它也编不过，就是这台机器的事。
            from shared.lib import pdf_toolchain

            # This build already spent its one acquisition batch. A fallback
            # capability measurement may observe offline, never start another.
            verdict = await pdf_toolchain.measure(
                state, acquire_dependencies=not run.dependency_acquisitions,
                engine=selected_engine, host_tools=host_tools,
            )
            from core.conversation_store import tool_result_is_unconfirmed
            if tool_result_is_unconfirmed(verdict) or verdict.get("status") == "cancelled":
                return {**verdict, "compilation": common}
            if not verdict.get("works"):
                return _error(
                    "这台机器现在出不了 PDF —— 不是这份稿件的问题。框架拿一份已知能编过的"
                    "样本在同一条路上重编了一次，也失败了："
                    + (verdict.get("reason") or "没有留下原因"),
                    error_code=_errs.TOOLCHAIN_MISSING,
                    recovery=(
                        "别改稿、别重试、别自己排查平台（那不在你的权限里，也修不好）："
                        "把这一条原样作为环境 blocker 上报。稿件源码完好，在 workdir，"
                        "可以先把源码交付出去。"
                    ),
                    toolchain=verdict,
                    stdout_tail=decoded_stdout[-3000:],
                    stderr_tail=decoded_stderr[-1500:],
                    **common,
                )
        # 编译器读了稿子、拒绝了它（或者样本在同一条路上编得过）：下一步在写稿的人手里。
        # 不自带 code：由 _wrap_result 记成 rejected（ReAct 的正常一步）。
        return _error(
            "LaTeX 编译失败",
            latex_errors=errors,
            stdout_tail=decoded_stdout[-3000:],
            stderr_tail=decoded_stderr[-1500:],
            recovery=(
                "按 latex_errors 里的 <文件>:<行> 改源码里那一段，然后重新编译。" if errors else
                "编译器拒绝了这份源码但没留下 TeX 报错行（同一条路上已知能编过的样本编得过，"
                "所以是稿件的事）：看 stderr_tail 与 log_path，改源码后重新编译。"
            ),
            **common,
        )
    if not pdf_path.is_file() or pdf_path.stat().st_size <= 0:
        return _error(
            "LaTeX 命令返回成功，但本轮未生成有效 PDF",
            stdout_tail=decoded_stdout[-3000:],
            stderr_tail=decoded_stderr[-1500:],
            **common,
        )
    if not _is_pdf_file(pdf_path):
        return _error(
            "LaTeX 命令返回成功，但生成文件不是有效 PDF",
            stdout_tail=decoded_stdout[-3000:],
            stderr_tail=decoded_stderr[-1500:],
            pdf_path=str(pdf_path),
            **common,
        )

    # 判决拆除（verdicts_shared latex:514）：版面审计失败**不再销毁 PDF、不再拒绝**。
    # 审计结果本来就如实随返回值走（layout_audit 在 common 里）——检测一直诚实，
    # 旧拒绝分支只多做了"毁尸"一件事：看不见版面的科学家连调试都做不了（S5），
    # 而"这版没过版面审计"这句话由 layout_audit.passed=false 如实承载（S2）。
    pdf_bytes = pdf_path.read_bytes()
    build_record = {
        "schema_version": 2,
        "output_name": safe_output_name,
        "engine": selected_engine,
        "source_mode": source_mode,
        "main_tex": str(safe_main_tex) if safe_main_tex else tex_path.name,
        "project_cwd": project_cwd,
        "source_dir": _display(state, source),
        "commands": commands,
        "returncode": returncode,
        "pdf_sha256": hashlib.sha256(pdf_bytes).hexdigest(),
        "pdf_size_bytes": len(pdf_bytes),
        "layout_audit": layout_audit,
        "dependency_acquisitions": list(run.dependency_acquisitions),
        # This is the staged input snapshot supplied to the compiler, captured
        # before await; later author or compiler writes cannot rewrite history.
        **source_fingerprint,
    }
    if protected:
        outdir.mkdir(parents=True, exist_ok=False)
    delivered_pdf, provenance_path = _promote(outdir, pdf_path, build_record)
    build_receipt_id: str | None = None
    if state.node_type == "writing":
        from core.artifact_capabilities import save_typed_artifact

        receipt_payload = {
            "artifact_type": "latex_build_receipt",
            "schema_version": 1,
            "pdf_path": str(delivered_pdf),
            "pdf_sha256": build_record["pdf_sha256"],
            "build_provenance_path": str(provenance_path),
            "build_record": build_record,
        }
        saved_receipt = save_typed_artifact(
            state,
            artifact_type="latex_build_receipt",
            name=(
                f"{safe_output_name}_{build_record['pdf_sha256'][:12]}_"
                f"{build_record['source_tree_sha256'][:12]}"
            ),
            content=json.dumps(receipt_payload, ensure_ascii=False, indent=2),
            metadata={
                "pdf_sha256": build_record["pdf_sha256"],
                "layout_audit_passed": bool(layout_audit.get("passed")),
                "output_name": safe_output_name,
            },
        )
        build_receipt_id = saved_receipt["id"]
    dependencies = (_recorded_project_inputs(workdir, compile_dir, tex_path.stem,
                    tex_path.relative_to(workdir).as_posix(), copied_inputs)
                    if record_dependencies else None)
    return {
        "status": "success",
        "pdf_path": str(delivered_pdf),
        "build_provenance_path": str(provenance_path),
        "latex_build_receipt_id": build_receipt_id,
        "scratch_pdf_path": str(pdf_path),
        "size_bytes": len(pdf_bytes),
        "pdf_sha256": hashlib.sha256(pdf_bytes).hexdigest(),
        "log_tail": decoded_stdout[-2000:],
        **({"project_dependencies": dependencies} if dependencies is not None else {}),
        **common,
    }


register_tool(
    ToolDefinition(
        name="compile_latex",
        description=(
            "把单文件 LaTeX 或完整 LaTeX 项目编译成全新的 PDF。提供 tex_source，"
            "或提供位于当前 run 目录内的 source_dir + main_tex；两种模式二选一。"
            "engine 可选 auto、pdflatex、xelatex、lualatex；auto 检测到 CJK 时优先"
            "XeLaTeX。优先使用 latexmk，其次直接运行所选原生引擎，最后使用 tectonic（按需取包、"
            "多轮编译和 BibTeX/Biber；此时 engine 参数无意义——tectonic 就是 XeTeX）。"
            "找不到编译工具时返回 error_code=toolchain_missing，那是环境缺失、"
            "不是稿件问题，重试和改源码都无效。明确缺宏包/字体时返回具体依赖与受控取包记录，"
            "不通过删宏包改写稿件绕过缺失；未知自定义依赖保留工程或环境归属不确定性。"
            "编译失败却没有 TeX 报错时，框架会用一份"
            "已知能编过的样本在同一条路上重编：样本也编不过同样返回 toolchain_missing"
            "（附 toolchain 实测记录）。返回 PDF、构建日志、实际引擎和 SHA-256。"
            "TeX 返回后保留实际日志与版面诊断；失败编译不提升旧PDF，成功生成的新PDF不会因启发式版面诊断被销毁。"
            "project_cwd=root可在所选工程根运行嵌套main_tex；record_dependencies=true返回实际项目recorder及书目处理器输入。"
            "编译在 run 缓存里进行，成功后只把 PDF 和一份 build.json（编译出处）"
            "提升到 latex_build/<output_name>/ —— 源码副本和 .aux/.log 等中间件"
            "**不**进工作区，需要时按返回的 workdir/log_path 去 run 缓存里读。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "tex_source": {"type": "string", "description": "完整单文件 .tex 源码。"},
                "source_dir": {
                    "type": "string",
                    "description": "当前项目内的LaTeX工程目录；复用普通工作区路径解析。",
                },
                "main_tex": {
                    "type": "string",
                    "default": "main.tex",
                    "description": "项目模式入口 .tex，相对于 source_dir。",
                },
                "output_name": {
                    "type": "string",
                    "default": "paper",
                    "description": "隔离构建目录名；单文件模式下也作为 PDF 文件名。",
                },
                "engine": {
                    "type": "string",
                    "enum": ["auto", "pdflatex", "xelatex", "lualatex"],
                    "default": "auto",
                },
                "project_cwd": {"type": "string", "enum": ["main", "root"], "default": "main",
                                "description": "main从入口文件父目录编译；root从所选source_dir编译，保留工程根相对input/graphics路径。"},
                "record_dependencies": {"type": "boolean", "default": False,
                                        "description": "记录实际TeX与BibTeX/Biber项目输入及其编译前副本哈希；不能捕获全部系统或Python I/O。"},
                "timeout": {
                    "type": "integer",
                    "default": 180,
                    "minimum": 10,
                    "maximum": 1800,
                },
                "bibtex_source": {
                    "type": "string",
                    "description": "可选 .bib 内容，写入入口 tex 同目录的同名 .bib 文件。",
                },
            },
        },
        risk_level="medium",
    ),
    _compile_latex,
)
