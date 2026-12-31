"""这台机器能不能出平台要的 PDF —— **实测**出来，不按「编译器文件在不在」猜。

## 为什么要实测（2026-09-23，一台干净的 Windows）

平台说「能出 PDF」的依据曾经是 tectonic.exe 这个文件存在（doctor、打包自检都这么判）。
那台机器上文件在，可它每次编译 5 秒就 ``os error 5``；随包里也根本没有 zh_article
模板要的 biber。writing 照着「ctexart + biblatex/biber」写了 45 分钟，最后一步才撞上，
调度器又花 30 分钟自己排查平台、最后用 matplotlib 手排了一份预览。开发机上一切正常 ——
缺的那个目录早就在，biber 是系统 TeX Live 带的。

所以「能不能」只有一种答法：拿一份**已知能编过**的样本，走**模型的稿子走的同一条路**
（同一个编译器选择、同一堵墙、墙给的同一个家）真编一次。编过了就是能；编不过，原因
就是这次实测的原话。

## 同一份观测，三处消费

    measure() ──→ toolchain/pdf.json（最近一次实测的记录，带时间与工具身份）
                   ├─→ 系统提示里的平台资源登记（调度器 / writing 开工前就知道）
                   ├─→ doctor（读记录）与打包自检（装完在安装位置真编一次）
                   └─← 编译失败而没有明确源码诊断时，latex.py 当场重测一次，据此
                       判「稿子的错」还是「这台机器的事」

记录不是配置：它记的是「什么时候、用哪套工具、编没编过」。工具身份（编译器与 biber 的
路径和指纹、墙的后端）变了，记录就不再被当作当前的答案，下一次 ``ensure_measured``
或明确诊断请求时可以重新实测。保存写作简报不运行这些样本，也不以观测记录作为写稿许可。

## 宏包从哪来（随包 tectonic）

墙里断网（macOS / Linux 真断），而 tectonic 的宏包是按需联网取的。取包只在框架**自己
写死**的样本上联网（:func:`acquire_packages`：这里的中英文稿件与出图样本 = 平台模板 + 出图前言要的
全部宏包），模型的稿子永远断网、只用缓存。触发点在唯一的编译路径上（``latex.run_tex``：
明确缺构建依赖，或在 TeX 诊断前失败 → 一次取包 → 一次断网重编），所以不管第一次编的是
稿子、示意图还是量字宽，也不管缓存是不是被清过，都是同一条路。

## 样本 = 平台模板的需求

中英文样本直接使用各自真实 renderer；另外固定普通文章 profiles 覆盖 10/11/12pt、
T1/Latin Modern、常用文本/数学字号、natbib/microtype 与 numeric/authoryear 书目。
两边的对齐由 ``tests/test_pdf_toolchain_is_measured.py`` 机械钉住 —— 模板加了一个宏包而
样本没跟上，那条测试就红，而不是让实测对一个模板用不到的子集说「能」。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from shared.tools.library.latex import CompileRun, HostTexTools

from core import paths


def _article_probe(language: str) -> str:
    # Exercise the actual template, including language-dependent dependencies.
    from nodes.writing.renderers import render_template

    body = r"""\section{Measurement}
Text and formula $\int_0^1 e^x\,\mathrm{d}x=e-1$, citation\cite{probe}.
\texttt{Code} and \textbf{\texttt{bold code}}.
\textit{\texttt{Italic code}} and \textbf{\textit{\texttt{bold italic code}}}.
\begin{figure}[H]\centering\includegraphics[width=1cm]{probe-figure.pdf}
\caption{Probe with \emph{italic text} and \textbf{\emph{bold italic text}}}\end{figure}
"""
    if language == "zh":
        body += "中文正文。\n"
    return (render_template("en_article" if language == "en" else "zh_article", language)
            .replace("<<TITLE>>", "Compiler probe").replace("<<AUTHORS>>", "Anonymous")
            .replace("<<SECTIONS>>", body).replace("<<APPENDIX>>", "")
            .replace(r"\input{sections/abstract}", "Probe abstract.")
            .replace("refs.bib", "probe.bib"))


PROBE_TEX = _article_probe("zh")
PROBE_EN_TEX = _article_probe("en")

PROBE_BIB = """@book{probe,
  author = {Smith, Alice and Jones, Bob},
  title = {Numerical Analysis},
  publisher = {Example Press},
  year = {2020},
}
"""

#: 出图（tikz 后端，``nodes/postprocess/diagram_compiler._TIKZ_DOC`` + 它的 CJK 前言；排版前
#: 的量字宽用同一份前言）要的宏包。只用来**取宏包**（:func:`acquire_packages`），不参与
#: 结论：tectonic 在断网的墙里只认缓存，出图要的包也得先取进来（对齐同样由测试钉住）。
PROBE_TIKZ_TEX = r"""\documentclass[border=6pt]{standalone}
\usepackage{fontspec}
\usepackage{tikz}
\usetikzlibrary{positioning,fit,backgrounds,arrows.meta}
\usepackage{ctex}
\begin{document}
\begin{tikzpicture}\node[draw] (a) {示意 A}; \node[draw,right=of a] (b) {B};
\draw[-{Stealth}] (a) -- (b);\end{tikzpicture}
\end{document}
"""


def _compatibility_probe(size: int) -> str:
    """Fixed ordinary-article profiles, never composed from a manuscript/log.

    Standard/T1/Latin Modern text, small text and math exercise real font
    metrics; the variants cover BibTeX/natbib and both common biblatex families.
    """
    packages = r"\usepackage[T1]{fontenc}" + "\n"
    if size != 10:
        packages += r"\usepackage{lmodern}" + "\n"
    packages += r"\usepackage{microtype,amsmath,amssymb}" + "\n"
    if size == 10:
        packages += r"\usepackage{natbib}" + "\n"
        citation = r"Citation \citep{probe}."
        references = r"\bibliographystyle{plainnat}\bibliography{probe}"
    else:
        style = "authoryear" if size == 11 else "numeric"
        packages += (r"\usepackage[backend=biber,style=" + style + r"]{biblatex}" + "\n"
                     + r"\addbibresource{probe.bib}" + "\n")
        citation = r"Citation \autocite{probe}."
        references = r"\printbibliography"
    body = "\n".join(
        "{" + command + r" Text $x_1+\sum_{i=1}^n i=\frac{n(n+1)}{2}$.}" for command in
        (r"\normalsize", r"\small", r"\footnotesize", r"\scriptsize", r"\tiny", r"\large"))
    return (rf"\documentclass[{size}pt]{{article}}" + "\n" + packages
            + r"\begin{document}" + "\n" + body + "\n" + citation + "\n"
            + references + "\n" + r"\end{document}" + "\n")


# Product capabilities, not case-specific filenames. Network access is granted
# only to these immutable sources, in fresh framework-owned temporary trees.
COMPATIBILITY_PROBES = {f"probe-article-{size}.tex": _compatibility_probe(size) for size in (10, 11, 12)}
ARTICLE_PROBES = {"probe.tex": PROBE_TEX, "probe-en.tex": PROBE_EN_TEX, **COMPATIBILITY_PROBES}
ACQUISITION_PROBES = {**ARTICLE_PROBES, "probe-tikz.tex": PROBE_TIKZ_TEX}

#: 平台的 PDF 能力在提示里叫什么 —— 模型据此判断哪些交付受它影响。
WHAT = "PDF 排版（中英文正文 + 常用文章字体与书目 + 插图）"


def _tiny_pdf() -> bytes:
    """一页 20×20pt 的 PDF，当样本里的插图（论文的图就是 PDF，走 xdvipdfmx 嵌入）。"""
    content = b"0 0 1 rg 2 2 16 16 re f"
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 20 20] /Contents 4 0 R /Resources << >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(bodies, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(bodies) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(bodies) + 1, xref)
    return bytes(out)


def record_path() -> Path:
    return paths.toolchain_facts_dir() / "pdf.json"


def read_record() -> dict[str, Any] | None:
    try:
        record = json.loads(record_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _write_record(record: dict[str, Any]) -> None:
    target = record_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False)
    scratch = Path(stream.name)
    try:
        with stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
        os.replace(scratch, target)
    finally:
        scratch.unlink(missing_ok=True)


def _fingerprint(binary: str | None) -> list[int] | None:
    if not binary:
        return None
    try:
        info = Path(binary).stat()
    except OSError:
        return None
    return [info.st_size, info.st_mtime_ns]


def _backend_name() -> str:
    # 只读快照：拿后端实例是咽喉一家的事（test_model_commands_reach_the_os_through_one_throat）。
    from core import isolation

    return isolation.enforcement_snapshot().get("backend") or "none"


def identity(host_tools: HostTexTools | None = None) -> dict[str, Any]:
    """这一次会用哪套工具 —— 记录是不是当前答案，就看它和这个对不对得上。"""
    from core import execution_target
    from shared.tools.library import latex

    target = execution_target.current()
    if target.kind == "wsl":
        return {"execution_target": target.spec, "backend": _backend_name()}
    tools = host_tools or latex.select_host_tools()
    biber = tools.helper("biber")
    bibtex = tools.helper("bibtex")
    configuration = dict(tools.configuration)
    font_config = configuration.get("FONTCONFIG_FILE")
    font_file = _fingerprint(font_config) if font_config and Path(font_config).is_absolute() else None
    return {
        "compiler": tools.kind,
        "binary": tools.binary,
        "binary_fingerprint": _fingerprint(tools.binary if Path(tools.binary).is_absolute() else None),
        "engine_binary": tools.engine_binary,
        "engine_fingerprint": _fingerprint(tools.engine_binary),
        "biber": biber,
        "biber_fingerprint": _fingerprint(biber),
        "bibtex": bibtex,
        "bibtex_fingerprint": _fingerprint(bibtex),
        "configuration_sha256": hashlib.sha256(
            json.dumps((tools.search_path, configuration, font_file), sort_keys=True).encode(),
        ).hexdigest(),
        "backend": _backend_name(),
        "samples_sha256": hashlib.sha256(
            json.dumps({**ACQUISITION_PROBES, "probe.bib": PROBE_BIB},
                       sort_keys=True).encode()).hexdigest(),
    }


def _reason(run: Any, compile_dir: Path, timeout: int, tex_name: str = "probe.tex") -> str:
    from shared.tools.library import latex

    if run.status == "timeout":
        return (f"实测 {timeout} 秒没编完 —— 第一次编译要联网取宏包，多半是网络太慢或断了")
    if run.status == "cancelled":
        return "实测被停止了"
    stderr = run.stderr.decode("utf-8", errors="replace")
    stdout = run.stdout.decode("utf-8", errors="replace")
    if run.status == "spawn_failed":
        last = [line for line in stderr.splitlines() if line.strip()]
        return "编译器没能启动：" + (last[-1][:300] if last else run.argv0)
    said = [line.strip() for line in (stderr + "\n" + stdout).splitlines()
            if line.strip().lower().startswith("error:")]
    stem = compile_dir / tex_name
    logs = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in (stem.with_suffix(".log"), stem.with_suffix(".blg")) if path.is_file())
    said += latex.tex_errors(logs)
    if not said:
        said = [line.strip() for line in (stderr + "\n" + stdout).splitlines() if line.strip()][-3:]
    return "；".join(dict.fromkeys(said))[:600] or f"编译器退出码 {run.returncode}，没有留下原因"


def _write_samples(work: Path) -> None:
    for name, source in ACQUISITION_PROBES.items():
        (work / name).write_text(source, encoding="utf-8")
    (work / "probe.bib").write_text(PROBE_BIB, encoding="utf-8")
    (work / "probe-figure.pdf").write_bytes(_tiny_pdf())


#: 取宏包的预算。第一次要把平台用到的包全取下来（2026-09-24 本机，空缓存：约 4 分钟、
#: 47 MB）；它不占调用方的编译预算 —— 那是在准备环境，不是在编那份稿子。
ACQUIRE_TIMEOUT_S = 900


def needs_offline_bundle() -> bool:
    # Native Windows refuses networked processes that need restricted reads.
    return sys.platform == "win32"


async def acquire_packages(state: Any | None, *, attempts: list[dict[str, Any]] | None = None,
                           trigger: dict[str, Any] | None = None,
                           host_tools: HostTexTools | None = None) -> str | CompileRun:
    """tectonic：用平台**自己写死**的中英文稿件与出图样本联网编一次，把平台要的宏包取进持久缓存。

    调用方只有一个：``latex.run_tex`` —— 明确缺构建依赖或在排版前失败时，它调这里，
    再断网重编一次。这是框架拼的取物命令（``CommandSpec.network_access``
    留给的正是这一类）：文档里没有一个字来自模型；之后模型的稿子、框架的示意图与量字宽，
    都在断网的墙里用这里取进来的包。macOS / Linux 的墙真断网，不取，随包 tectonic 一个包
    都拿不到（2026-09-24 本机：``tcp connect error: Operation not permitted``）。

    返回取包失败的原话（都编过了为空）。unknown/cancelled返回原CompileRun，
    不再启动下一个profile或原稿重试；真实未确认scope保留原现场与拥有者。
    """
    from core import execution_target
    from shared.tools.library import latex

    if execution_target.current().kind != "wsl":
        host_tools = host_tools or latex.select_host_tools()

    root = Path(tempfile.mkdtemp(prefix="hf-pdf-acquire-")).resolve()
    said: list[str] = []
    started = time.monotonic()
    unsettled = False
    stopped = None
    deadline = asyncio.get_running_loop().time() + ACQUIRE_TIMEOUT_S
    record: dict[str, Any] = {
        "kind": "trusted_template_profiles", "started_at": datetime.now(timezone.utc).isoformat(),
        "timeout_s": ACQUIRE_TIMEOUT_S, "max_batches": 1, "offline_retries": 1,
        "resources": [], "status": "running",
        "identity": identity(host_tools), "trigger": trigger or {},
    }
    if attempts is not None:
        attempts.append(record)
    if state is not None:
        try:
            state.append_transcript("pdf_dependency_acquisition_started", acquisition=record.copy())
        except OSError:
            pass
    try:
        if (execution_target.current().kind == "local" and host_tools is not None
                and host_tools.kind == "tectonic"
                and needs_offline_bundle()):
            import httpx

            from core.cancellation import execution_for
            from shared.lib import tectonic_bundle

            record["kind"] = "pinned_tectonic_bundle"
            interruption = execution_for(state).event
            if interruption.is_set():
                stopped = "cancelled"
                return latex.CompileRun(stopped, None, [], b"", b"TeX download cancelled",
                                        "tectonic", host_tools.binary, dependency_acquisitions=(record,))
            download = asyncio.create_task(tectonic_bundle.install(state))
            cancel = asyncio.create_task(interruption.wait())
            try:
                done, _ = await asyncio.wait(
                    (download, cancel), timeout=max(0, deadline - asyncio.get_running_loop().time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel in done or not done:
                    stopped = "cancelled" if cancel in done else "timeout"
                    return latex.CompileRun(stopped, None, [], b"", b"TeX download interrupted",
                                            "tectonic", host_tools.binary, dependency_acquisitions=(record,))
                path = download.result()
                record["resources"].append({"name": path.name, "network": True, "status": "done"})
                return ""
            except (ValueError, OSError, httpx.HTTPError) as exc:
                said.append(f"TeX bundle download failed: {exc}")
                return said[0]
            finally:
                for task in (download, cancel):
                    task.cancel()
                await asyncio.gather(download, cancel, return_exceptions=True)

        for name, source in ACQUISITION_PROBES.items():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                said.append(f"固定 profiles 取包达到总预算 {ACQUIRE_TIMEOUT_S} 秒")
                break
            work = root / name.removesuffix(".tex")
            work.mkdir()
            _write_samples(work)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                said.append(f"固定 profiles 取包达到总预算 {ACQUIRE_TIMEOUT_S} 秒")
                break
            resource_started = time.monotonic()
            run = await latex.run_tex(state, work, name, "xelatex", remaining, network=True,
                                      acquire_dependencies=False, host_tools=host_tools)
            reason = ""
            if not (run.status == "done" and run.returncode == 0):
                reason = ("dependency acquisition process scope is unconfirmed"
                          if run.status == "unknown" else _reason(run, work, ACQUIRE_TIMEOUT_S, name))
                said.append(f"{name}: {reason}")
            record["resources"].append({
                "name": name, "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "network": True, "status": run.status, "returncode": run.returncode,
                "seconds": round(time.monotonic() - resource_started, 3), "reason": reason,
                "commands": run.commands,
                "stdout_tail": run.stdout.decode("utf-8", errors="replace")[-2000:],
                "stderr_tail": run.stderr.decode("utf-8", errors="replace")[-2000:],
            })
            if run.status in {"unknown", "cancelled"}:
                unsettled = run.status == "unknown"
                stopped = run.status
                return run._replace(dependency_acquisitions=(record,))
            if run.status in {"timeout", "spawn_failed"}:
                break
    except BaseException as exc:
        said.append(f"取包未完成：{type(exc).__name__}")
        raise
    finally:
        record.update({"status": stopped or ("failed" if said else "completed"),
                       "finished_at": datetime.now(timezone.utc).isoformat(),
                       "seconds": round(time.monotonic() - started, 3), "reason": "；".join(said)})
        if state is not None:
            try:
                state.append_transcript("pdf_dependency_acquisition_finished", acquisition=record.copy())
            except OSError:
                pass
        if not unsettled:
            shutil.rmtree(root, ignore_errors=True)
    return "；".join(said)


async def measure(state: Any | None = None, *, timeout: int = 900,
                  acquire_dependencies: bool = True, engine: str = "xelatex",
                  host_tools: HostTexTools | None = None) -> dict[str, Any]:
    """真编一次样本，写下记录并返回它。

    走 ``latex.run_tex`` —— 模型的稿子走的那一条：同一个编译器选择、同一堵墙、墙给的
    同一个家、**同样断网**（缓存里缺包时它自己先取，见 :func:`acquire_packages`）。给了
    ``state`` 就用它（停止按钮对实测同样有效）；没给就是框架自己发起的实测。
    """
    from core import execution_target
    from shared.tools.library import latex

    if host_tools is None and execution_target.current().kind != "wsl":
        host_tools = latex.select_host_tools(engine)
    ident = identity(host_tools)
    # Test non-default engines with fixed, portable article profiles. The
    # platform-wide record describes the standard XeLaTeX templates.
    profiles = ARTICLE_PROBES if engine == "xelatex" else COMPATIBILITY_PROBES
    started = time.monotonic()
    measured: list[dict[str, Any]] = []
    acquisitions: list[dict[str, Any]] = []
    work = Path(tempfile.mkdtemp(prefix="hf-pdf-probe-")).resolve()
    unsettled = False
    works = False
    try:
        _write_samples(work)
        for name, source in profiles.items():
            run = await latex.run_tex(state, work, name, engine, timeout,
                                      acquire_dependencies=acquire_dependencies and not acquisitions,
                                      host_tools=host_tools)
            acquisitions.extend(run.dependency_acquisitions)
            pdf = work / Path(name).with_suffix(".pdf")
            works = (run.status == "done" and run.returncode == 0 and pdf.is_file()
                     and latex._is_pdf_file(pdf))
            measured.append({"name": name, "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                             "network": False, "status": run.status, "returncode": run.returncode,
                             "works": None if run.status in {"unknown", "cancelled"} else works,
                             "missing_dependencies": list(run.missing_dependencies),
                             "execution_target": run.execution_target,
                             "compiler": run.argv0,
                             "commands": run.commands})
            if run.status == "unknown":
                unsettled = not run.workdir or Path(run.workdir).resolve().is_relative_to(work)
                return latex.unconfirmed_compile_result(run, works=None,
                    staging_path=run.workdir or str(work), identity=ident, profiles=measured)
            if run.status == "cancelled":
                return {"status": "cancelled", "works": None, "identity": ident,
                        "reason": "Toolchain measurement was cancelled", "profiles": measured,
                        "dependency_acquisitions": acquisitions}
            if not works:
                break
        if works:
            status, reason = "works", ""
        elif run.toolchain_missing:
            status = "absent"
            reason = f"{run.execution_target} 未找到所选 TeX 工具链（需要 {run.argv0}）。"
        elif not run.execution_target and latex.no_tex_engine():
            status = "absent"
            reason = "这台机器上没有 LaTeX：" + "、".join(latex._COMPILERS) + " 都不在"
        else:
            status, reason = "broken", _reason(run, work, timeout, name)
    finally:
        if not unsettled:
            shutil.rmtree(work, ignore_errors=True)
    record = {
        "schema_version": 1,
        "requested_engine": engine,
        "works": works,
        "status": status,
        "reason": reason,
        "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seconds": round(time.monotonic() - started, 1),
        "identity": ident,
        "profiles": measured,
        "dependency_acquisitions": acquisitions,
    }
    if engine == "xelatex":
        _write_record(record)
    return record


def _current_record(current: dict[str, Any]) -> dict[str, Any] | None:
    # WSL tool paths are measured inside the managed target; host file stats
    # cannot prove that a previously measured compiler is still the same.
    if current.get("execution_target"):
        return None
    record = read_record()
    return record if record and record.get("identity") == current else None


async def ensure_measured(state: Any | None = None, *, timeout: int = 900) -> dict[str, Any]:
    """记录编过、且工具身份没变，就用它；否则重新实测（编不过的也重测：也许已经修好了）。"""
    record = _current_record(identity())
    if record and record.get("works"):
        return record
    return await measure(state, timeout=timeout)


def describe(record: dict[str, Any] | None) -> str:
    """给系统提示与 doctor 的一行。不带时间戳：答案不变，这一行就不变。"""
    if not record:
        return (f"{WHAT}：这台机器上还没实测过（刚装好或工具链刚换过）；"
                "保存写作简报不触发实测；需要 PDF 时编译实际工程，必要诊断随该调用记录。")
    if record.get("status") == "unknown" or record.get("outcome") == "unknown":
        return f"{WHAT}：本次实测尚未确认；原编译进程与现场仍由运行时接管。"
    if record.get("status") == "cancelled":
        return f"{WHAT}：本次实测已取消，未形成当前工具链可用性结论。"
    ident = record.get("identity") or {}
    tools = ident.get("compiler") or "?"
    if ident.get("compiler") == "tectonic":
        tools += " + biber" if ident.get("biber") else "（没有 biber）"
    if ident.get("execution_target"):
        tools += f" @ {ident['execution_target']}"
    if record.get("works"):
        return f"{WHAT}：实测可用（{tools}）。"
    return (f"{WHAT}：实测**不可用**（{tools}）—— {record.get('reason') or '原因没留下'}。"
            "这是已记录的工具链观察；保留真实诊断，按需要修复环境或先交付 LaTeX 源码，"
            "不必为保存简报或继续写稿重跑预检。")


def describe_for_prompt() -> str:
    """Inspect the worker's real search path, without running TeX or downloading packages."""
    from shared.tools.library import latex

    current = identity()
    if target := current.get("execution_target"):
        return f"{WHAT}：需在执行目标 {target} 内核验。宿主机的安装情况和历史实测无法确认当前环境。"
    if record := _current_record(current):
        return describe(record)
    programs = latex._host_tex_programs()
    programs.update(bibtex=current["bibtex"], biber=current["biber"])
    missing = [name for name, path in programs.items() if not path]
    inventory = "运行环境未找到 " + "、".join(missing) + "。" if missing else ""
    return describe(None) + inventory


def failure_observation(result: dict[str, Any]) -> dict[str, Any]:
    """Keep only public build facts. Compiler logs and source excerpts remain private."""
    from core import tool_errors
    from shared.tools.library import latex

    facts = {"engine": result.get("engine")}
    if result.get("status") == "timeout":
        return dict(facts, kind="timeout")
    if result.get("error_code") == tool_errors.TOOLCHAIN_MISSING:
        if missing := result.get("missing_dependencies"):
            names = [Path(item["file"]).name for item in missing]
            return dict(facts, kind="dependencies", missing=[
                name for name in names if name in latex._STANDARD_RESOURCES][:5])
        if result.get("toolchain"):
            return dict(facts, kind="failed_probe")
        return dict(facts, kind="program", program=result.get("missing_program"))
    if result.get("blocker_owner") == "environment":
        return dict(facts, kind="launch")
    return dict(facts, kind="compile")


def describe_failure(observation: Any) -> str:
    """Describe the last attempt for this project, never claim the new revision was built."""
    from shared.tools.library import latex

    if not isinstance(observation, dict):
        return ""
    program = observation.get("program") or observation.get("engine")
    if program not in (*latex._TEX_ENGINES, *latex._COMPILERS, "bibtex", "biber"):
        program = "TeX"
    missing = observation.get("missing")
    names = "、".join(name for name in missing[:5] if isinstance(name, str)
                     and name in latex._STANDARD_RESOURCES) if isinstance(missing, list) else ""
    reasons = {
        "program": (f"运行环境未找到所需的 {program} 工具链。"
                    "请在运行服务的机器上配置完整的 TeX Live 和服务的 PATH。"),
        "dependencies": f"缺少排版依赖{' ' + names if names else ''}。请核对工程附件及 TeX 安装。",
        "failed_probe": "同一环境中的标准样稿也未能编译。请检查 TeX 安装、字体及宏包。",
        "launch": "未能启动编译器。请检查运行服务的隔离环境和执行权限。",
        "timeout": "编译超时。请检查编译日志和运行时限。",
        "compile": "编译失败。请根据编译日志检查源码及依赖。",
    }
    kind = observation.get("kind")
    if not isinstance(kind, str) or kind not in reasons:
        return ""
    return ("正式 PDF 尚未交付。该工程最近一次编译时，" + reasons[kind]
            + "修复后可用原论文工程重编并核验。")


def main(argv: list[str]) -> int:
    """``python -m shared.lib.pdf_toolchain {ensure|measure|show}`` —— 打印记录（JSON）。

    给人在命令行上查 / 重测用。平台自己**不在启动时**实测：个人版刚装好不该在用户开口
    之前联网（RFC X8）。编过返回 0，编不过返回 2。
    """
    action = argv[1] if len(argv) > 1 else "show"
    if action == "show":
        print(json.dumps(read_record(), ensure_ascii=False))
        return 0
    if action not in {"ensure", "measure"}:
        print("usage: python -m shared.lib.pdf_toolchain {ensure|measure|show}", file=sys.stderr)
        return 64
    run = ensure_measured if action == "ensure" else measure
    record = asyncio.run(run())
    print(json.dumps(record, ensure_ascii=False))
    return 0 if record.get("works") else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
