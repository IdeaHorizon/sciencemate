"""「这台机器能不能出 PDF」是实测出来的，编译失败的归属也由实测来定。

缘起（2026-09-23，一台干净的 Windows）：随包 tectonic 每次 5 秒 ``os error 5``，日志里
一句 TeX 报错都没有；随包里也没有模板要的 biber。平台却按「编译器文件在」说能出 PDF，
编译层把失败当成稿子的错（「改那一节再 render_manuscript」），writing 改了一份没毛病的
稿子，调度器又花半小时自己排查平台。

三件事钉在这里：

1. 失败却没有 TeX 报错时，框架拿一份**已知能编过**的样本走同一条路再编一次：它也编不过
   → 这台机器的事（toolchain_missing），编得过 → 稿子的事。
2. 样本要真的代表平台模板的需求：模板用到的文档类、宏包、biblatex 选项，样本里都要有。
3. 宏包从哪来（2026-09-24，Mac 随包 tectonic）：墙里断网，tectonic 一个包都取不到。只有
   框架**自己写死**的样本能联网取包；明确缺构建依赖或在 TeX 诊断前失败时，唯一的
   编译路径受控取一批、再断网重编一次 —— 模型的稿子永远断网。
"""

from __future__ import annotations

import ast
import asyncio
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from core import isolation
from core import tool_errors as _errs
from core.state import State
from shared.lib import pdf_toolchain
from shared.tools.library import latex

RENDERERS = Path(__file__).resolve().parents[1] / "nodes" / "writing" / "renderers"


@pytest.fixture(autouse=True)
def _own_data_root(monkeypatch, tmp_path):
    """实测记录写进 tmp，别碰真数据根。"""
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "afs"))


def _with_latexmk(monkeypatch):
    monkeypatch.setattr(latex.shutil, "which",
                        lambda n, **kw: "/usr/bin/latexmk" if n == "latexmk" else None)


def _every_compile_fails_like_the_windows_box(monkeypatch):
    """那台 Windows 的原样：编译器起来了，5 秒退出 1，stderr 两行 os error 5，没有 .log。"""
    async def fake(state, command, cwd, timeout, **_):
        return "done", 1, b"", b"error: Access is denied. (os error 5)\ncaused by: Access is denied. (os error 5)\n"

    monkeypatch.setattr(latex, "_run_process", fake)


async def _compile(tmp_path: Path) -> dict:
    state = State.new(node_type="writing", base_dir=tmp_path)
    return await latex._compile_latex(
        state=state, tex_source="\\documentclass{article}\\begin{document}x\\end{document}",
        output_name="paper", engine="xelatex",
    )


def test_a_rebuild_removes_read_only_staging_copies_without_changing_the_source(tmp_path):
    project = tmp_path / "manuscript"
    project.mkdir()
    source = project / "source-data.csv"
    source.write_bytes(b"x,y\n1,2\n")
    source.chmod(stat.S_IREAD)
    mode = source.stat().st_mode
    scratch = tmp_path / "build"

    latex._copy_project_tree(project, scratch, exclude_root=scratch)
    assert (scratch / source.name).read_bytes() == source.read_bytes()
    latex._reset_workdir(scratch)
    assert not scratch.exists()
    assert source.read_bytes() == b"x,y\n1,2\n"
    assert source.stat().st_mode == mode


# ── 1. 失败归属 ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_windows_box_is_the_machines_fault_not_the_manuscripts(monkeypatch, tmp_path):
    _with_latexmk(monkeypatch)
    _every_compile_fails_like_the_windows_box(monkeypatch)
    result = await _compile(tmp_path / "run")

    assert result["error_code"] == _errs.TOOLCHAIN_MISSING, result
    assert "不是这份稿件的问题" in result["error"]
    assert "os error 5" in result["error"], "实测的原话要带给读的人"
    assert "改源码" not in result["recovery"] and "改那一节" not in result["recovery"]
    assert result["toolchain"]["works"] is False
    # 同一份观测进了记录 —— 下一次拼系统提示时调度器开工前就知道。
    assert pdf_toolchain.read_record()["works"] is False
    assert "实测**不可用**" in pdf_toolchain.describe_for_prompt()


@pytest.mark.asyncio
async def test_no_tex_error_but_the_known_good_sample_compiles_is_the_manuscripts(
        monkeypatch, tmp_path):
    _with_latexmk(monkeypatch)
    _every_compile_fails_like_the_windows_box(monkeypatch)

    async def the_sample_compiles(state=None, *, engine, host_tools, acquire_dependencies):
        assert engine == "xelatex"
        assert host_tools.binary == "/usr/bin/latexmk"
        return {"works": True, "status": "works", "reason": ""}

    monkeypatch.setattr(pdf_toolchain, "measure", the_sample_compiles)
    result = await _compile(tmp_path / "run")

    assert result["error"] == "LaTeX 编译失败"
    assert result.get("error_code") is None, "稿子的错由 _wrap_result 记成 rejected"
    assert "改源码" in result["recovery"]


@pytest.mark.asyncio
async def test_a_failed_pdflatex_build_probes_that_engine_without_overwriting_platform_health(
        monkeypatch, tmp_path):
    _with_latexmk(monkeypatch)
    commands = []

    async def fake(state, command, cwd, timeout, **options):
        commands.append(command)
        return "done", 1, b"", b"error: interrupted before reading source"

    monkeypatch.setattr(latex, "_run_process", fake)
    state = State.new(node_type="writing", base_dir=tmp_path)
    result = await latex._compile_latex(
        state=state, tex_source=r"\documentclass{article}\begin{document}x\end{document}",
        output_name="paper", engine="pdflatex",
    )

    assert result["error_code"] == _errs.TOOLCHAIN_MISSING
    assert len(commands) == 2 and commands[0][-1] == "paper.tex"
    assert commands[1][-1] == "probe-article-10.tex"
    assert all(cmd[0] == "/usr/bin/latexmk" and cmd[1] == "-pdf" for cmd in commands)
    assert pdf_toolchain.read_record() is None


@pytest.mark.asyncio
async def test_a_tex_error_goes_straight_to_the_manuscript_without_remeasuring(
        monkeypatch, tmp_path):
    _with_latexmk(monkeypatch)

    async def fake(state, command, cwd, timeout, **_):
        return "done", 1, b"./main.tex:12: Undefined control sequence.\n", b""

    monkeypatch.setattr(latex, "_run_process", fake)
    calls = []

    async def should_not_run(state=None, *, timeout=900):
        calls.append(1)
        return {"works": False}

    monkeypatch.setattr(pdf_toolchain, "measure", should_not_run)
    result = await _compile(tmp_path / "run")

    assert calls == [], "编译器已经指出了稿子哪里错，不该再去重测机器"
    assert result["latex_errors"] == ["./main.tex:12: Undefined control sequence."]
    assert result.get("error_code") is None


def test_tex_errors_reads_biber_too():
    blg = "INFO - This is Biber 2.17\nERROR - BibTeX subsystem: refs.bib, line 3, syntax error\n"
    assert latex.tex_errors(blg) == ["ERROR - BibTeX subsystem: refs.bib, line 3, syntax error"]


# ── 2. 记录：什么时候算当前答案 ────────────────────────────────────────────────

def test_describe_says_unknown_works_and_broken_differently():
    assert "还没实测" in pdf_toolchain.describe(None)
    works = {"works": True, "identity": {"compiler": "tectonic", "biber": "C:/biber.exe"}}
    assert "实测可用（tectonic + biber）" in pdf_toolchain.describe(works)
    broken = {"works": False, "reason": "error: program not found",
              "identity": {"compiler": "tectonic", "biber": None}}
    line = pdf_toolchain.describe(broken)
    assert "实测**不可用**（tectonic（没有 biber））" in line and "program not found" in line


def test_current_environment_never_executes_or_reuses_stale_probes(monkeypatch, tmp_path):
    monkeypatch.setattr(latex, "_texlive_bin_dirs", lambda: ())
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(pdf_toolchain, "measure", lambda *a, **kw: pytest.fail("No initial probe"))
    pdf_toolchain._write_record({"works": True, "identity": {"compiler": "stale"}})
    status = pdf_toolchain.describe_for_prompt()
    assert "实测可用" not in status and "未找到" in status
    assert all(name in status for name in ("xelatex", "tectonic", "biber", "bibtex"))
    assert pdf_toolchain.read_record()["identity"] == {"compiler": "stale"}

    monkeypatch.setattr(latex.execution_target, "_declared",
                        latex.execution_target.parse("wsl:Ubuntu"))
    pdf_toolchain._write_record({"works": True, "identity": pdf_toolchain.identity()})
    status = pdf_toolchain.describe_for_prompt()
    assert "实测可用" not in status and "未找到" not in status
    assert "wsl:Ubuntu" in status


def test_public_failure_excludes_private_source_paths_logs_and_unknown_programs():
    failure = {"status": "error", "error_code": _errs.TOOLCHAIN_MISSING,
               "missing_dependencies": [{"file": "biblatex.sty"}, {"file": "/private/hidden.sty"}],
               "stderr_tail": "private logs"}
    facts = pdf_toolchain.failure_observation(failure)
    text = pdf_toolchain.describe_failure(facts)
    assert "biblatex.sty" in text and "private" not in str(facts) and "hidden" not in text
    assert "private" not in pdf_toolchain.describe_failure(dict(kind="program", program="/private"))
    unsafe = {"kind": "dependencies", "missing": ["private"]}
    assert "private" not in pdf_toolchain.describe_failure(unsafe)
    assert not pdf_toolchain.describe_failure({"kind": "private"})


@pytest.mark.parametrize("stored, same_identity, remeasured", [
    ({"works": True}, True, False),    # 编过、工具没换：用它
    ({"works": True}, False, True),    # 工具换了（升级、装了 biber）：重测
    ({"works": False}, True, True),    # 编不过的每次都重测：也许已经修好了
    (None, True, True),                # 从没测过
])
def test_ensure_measured_reuses_only_a_passing_record_for_the_same_tools(
        monkeypatch, stored, same_identity, remeasured):
    now = {"compiler": "tectonic", "binary": "t", "binary_fingerprint": [1, 2]}
    if stored is not None:
        stored = {**stored, "identity": now if same_identity else {**now, "binary_fingerprint": [9, 9]}}
    monkeypatch.setattr(pdf_toolchain, "read_record", lambda: stored)
    monkeypatch.setattr(pdf_toolchain, "identity", lambda: now)
    calls = []

    async def fake_measure(state=None, *, timeout=900):
        calls.append(1)
        return {"works": True, "identity": now}

    monkeypatch.setattr(pdf_toolchain, "measure", fake_measure)
    asyncio.run(pdf_toolchain.ensure_measured())
    assert bool(calls) is remeasured


# ── 3. 样本 = 平台模板的需求 ─────────────────────────────────────────────────

def _needs(tex: str) -> dict:
    documentclass = re.search(r"\\documentclass(?:\[[^\]]*\])?\{([^}]+)\}", tex)
    packages: set[str] = set()
    options: dict[str, str] = {}
    for opts, names in re.findall(r"\\usepackage(?:\[([^\]]*)\])?\{([^}]+)\}", tex):
        for name in names.split(","):
            packages.add(name.strip())
            if opts:
                options[name.strip()] = opts
    return {"class": documentclass.group(1) if documentclass else None,
            "packages": packages, "biblatex": options.get("biblatex")}


def test_the_sample_needs_everything_the_platforms_templates_need():
    from nodes.writing.renderers import render_template

    # A language-specific article must exercise its real renderer. Testing the
    # Cartesian product once concealed the English numeric-comp mismatch.
    samples = [("zh_article", "zh", pdf_toolchain.PROBE_TEX),
               ("en_article", "en", pdf_toolchain.PROBE_EN_TEX)]
    assert {path.parent.name for path in RENDERERS.glob("*/main.tex.tmpl")} == {
        renderer for renderer, _, _ in samples}
    for renderer, language, source in samples:
        need = _needs(render_template(renderer, language))
        assert need == _needs(source), (renderer, language, need, _needs(source))
    assert "style=numeric-comp" in pdf_toolchain.PROBE_EN_TEX
    assert _needs(pdf_toolchain.PROBE_EN_TEX)["class"] == "article"
    assert re.search(r"\\caption\{.*\\emph\{", pdf_toolchain.PROBE_EN_TEX)


def test_an_english_template_failure_cannot_be_hidden_by_the_chinese_probe(monkeypatch):
    _with_latexmk(monkeypatch)

    async def fake(state, command, cwd, timeout, **kw):
        name = command[-1]
        if name == "probe-en.tex":
            return "done", 1, b"! LaTeX Error: This NFSS system isn't set up properly.", b""
        (Path(cwd) / Path(name).with_suffix(".pdf")).write_bytes(pdf_toolchain._tiny_pdf())
        return "done", 0, b"", b""

    monkeypatch.setattr(latex, "_run_process", fake)
    record = asyncio.run(pdf_toolchain.measure())
    assert record["works"] is False
    assert "NFSS" in record["reason"]


def test_the_sample_figure_is_a_real_pdf():
    blob = pdf_toolchain._tiny_pdf()
    assert blob.startswith(b"%PDF-") and blob.rstrip().endswith(b"%%EOF")
    xref = int(blob.rsplit(b"startxref\n", 1)[1].split(b"\n", 1)[0])
    assert blob[xref:].startswith(b"xref"), "startxref 指错了位置，xdvipdfmx 会拒收"


# ── 4. 实测走的是模型的稿子走的那一条路 ────────────────────────────────────────

def _native_wall_or_skip(monkeypatch) -> None:
    name = isolation.native_backend_name()
    if name is None:
        pytest.skip("no native backend here")
    monkeypatch.setenv(isolation.EXECUTOR_ENV, name)
    isolation._reset_for_tests()
    if isolation.Invariant.WRITE_BOUNDARY not in isolation.select_backend(name).capabilities():
        isolation._reset_for_tests()
        pytest.skip(f"native backend {name} cannot enforce the write boundary here")


class _State:
    kill_event = None

    def __init__(self) -> None:
        self.events: list[str] = []

    def append_transcript(self, event_type: str, **payload) -> None:
        self.events.append(event_type)


def test_the_measurement_goes_through_the_wall(monkeypatch):
    """开发机上从没露面的那个缺陷，就是因为验证绕开了墙。实测必须过墙。"""
    _native_wall_or_skip(monkeypatch)
    # One real compile exercises the native boundary. The profile tests above
    # check which templates the production measurement must cover.
    name = "probe-article-10.tex"
    monkeypatch.setattr(pdf_toolchain, "ARTICLE_PROBES", {
        name: pdf_toolchain.COMPATIBILITY_PROBES[name],
    })
    state = _State()
    record = asyncio.run(pdf_toolchain.measure(state, timeout=10, acquire_dependencies=False))
    assert "isolation_enforcement" in state.events, "实测没走墙 —— 它证明不了模型的稿子能编"
    assert [profile["name"] for profile in record["profiles"]] == [name]
    assert record["status"] in {"works", "broken", "absent"}
    assert record["works"] is (record["status"] == "works")
    assert pdf_toolchain.read_record() == record


# ── 5. 宏包从哪来：只有框架自己的样本联网，缺包由唯一的编译路径自己补 ─────────────

ROOT = Path(__file__).resolve().parents[1]


def _with_tectonic(monkeypatch):
    monkeypatch.setattr(latex.shutil, "which",
                        lambda n, **kw: "/opt/tectonic" if n == "tectonic" else None)


class _Compiles:
    """假的 ``_run_process``：记下每次的文档名与网络开关；按剧本决定成败。"""

    def __init__(self, offline_fails: int, *, offline_stdout: bytes = b"",
                 offline_log: str | None = None, online_fails: bool = False) -> None:
        self.calls: list[tuple[str, bool]] = []
        self.offline_fails = offline_fails
        self.offline_stdout = offline_stdout
        self.offline_log = offline_log
        self.online_fails = online_fails

    async def __call__(self, state, command, cwd, timeout, *, home="host", network=False, **kw):
        tex_name = command[-1]
        self.calls.append((tex_name, network))
        if network:
            if self.online_fails:
                return "done", 1, b"", b"error: failed to lookup address information: nodename nor servname provided"
            return "done", 0, b"", b""
        if self.offline_fails > 0:
            self.offline_fails -= 1
            if self.offline_log is not None:
                (Path(cwd) / Path(tex_name).with_suffix(".log")).write_text(self.offline_log, encoding="utf-8")
            # 2026-09-24 本机空缓存的原样：取 bundle 撞墙，排版没开始，没有 .log。
            return "done", 1, self.offline_stdout, (
                b"error: error sending request for url (https://relay.fullyjustified.net/default_bundle_v33.tar)"
                b": error trying to connect: tcp connect error: Operation not permitted (os error 1)\n")
        return "done", 0, b"", b""


def _run_tex(tmp_path: Path, name: str = "paper.tex") -> latex.CompileRun:
    return asyncio.run(latex.run_tex(None, tmp_path, name, "xelatex", 60))


def test_an_empty_cache_is_filled_by_the_frameworks_samples_then_recompiled_offline(
        monkeypatch, tmp_path):
    _with_tectonic(monkeypatch)
    fake = _Compiles(offline_fails=1)
    monkeypatch.setattr(latex, "_run_process", fake)

    run = _run_tex(tmp_path)

    assert fake.calls == [("paper.tex", False),
                          *[(name, True) for name in pdf_toolchain.ACQUISITION_PROBES],
                          ("paper.tex", False)]
    assert (run.status, run.returncode) == ("done", 0)


def test_an_undefined_macro_is_the_manuscripts_and_fetches_nothing(monkeypatch, tmp_path):
    _with_tectonic(monkeypatch)
    fake = _Compiles(offline_fails=1, offline_log="! Undefined control sequence.\nl.12 \\foo\n")
    monkeypatch.setattr(latex, "_run_process", fake)

    run = _run_tex(tmp_path)

    assert fake.calls == [("paper.tex", False)], "TeX 已经说了稿子哪里错：不是缓存的事，不取包"
    assert run.returncode == 1


@pytest.mark.parametrize("filename,diagnostic", [
    ("size11.clo", "! LaTeX Error: File `size11.clo' not found."),
    ("ecrm1000.tfm", "! Font T1/cmr/m/n/10=ecrm1000 at 10.0pt not loadable: Metric (TFM) file or inst\nalled font not found."),
    ("cmr9.tfm", "! Font OT1/cmr/m/n/9=cmr9 at 9.0pt not loadable: Metric (TFM) file or installed\n font not found."),
    ("lmroman10-italic.otf",
     "! Font TU/lmr/m/it/10.95=[lmroman10-italic]:mapping=tex-text; "
     "at 10.95pt not lo\nadable: Metric (TFM) file or installed font not found."),
    ("authoryear.bbx", "Package biblatex Info: ... file 'authoryear.bbx' not found.\n! Package biblatex Error: Style 'authoryear' not found."),
    ("numeric.cbx", "Package biblatex Info: ... file 'numeric.cbx' not found.\n! Package biblatex Error: Style 'numeric' not found."),
    ("natbib.sty", "! LaTeX Error: File `natbib.sty' not found."),
    ("microtype.sty", "! LaTeX Error: File `microtype.sty' not found."),
    ("lmodern.sty", "! LaTeX Error: File `lmodern.sty' not found."),
])
def test_explicit_missing_standard_dependencies_are_not_source_errors(
        monkeypatch, tmp_path, filename, diagnostic):
    _with_tectonic(monkeypatch)
    fake = _Compiles(offline_fails=2, offline_log=diagnostic)
    monkeypatch.setattr(latex, "_run_process", fake)
    run = _run_tex(tmp_path)
    assert [entry["file"] for entry in run.missing_dependencies] == [filename]
    assert run.missing_dependencies[0]["origin"] == "toolchain_dependency_missing"
    assert fake.calls == [("paper.tex", False),
                          *[(name, True) for name in pdf_toolchain.ACQUISITION_PROBES],
                          ("paper.tex", False)]
    assert len(run.dependency_acquisitions) == 1
    attempt = run.dependency_acquisitions[0]
    assert attempt["started_at"] <= attempt["finished_at"]
    assert attempt["status"] == "completed"  # fixed profiles ran; source still failed
    assert attempt["offline_retries"] == 1


@pytest.mark.asyncio
async def test_missing_latin_modern_italic_preserves_the_caption(monkeypatch, tmp_path):
    _with_tectonic(monkeypatch)
    message = ("error: section.tex:6: Font TU/lmr/m/it/10.95=[lmroman10-italic]:mapping=tex-text; "
               "at 10.95pt not loadable: Metric (TFM) file or installed font not found")
    fake = _Compiles(offline_fails=2, offline_stdout=message.encode())
    monkeypatch.setattr(latex, "_run_process", fake)
    result = await _compile(tmp_path / "run")
    assert result["error_code"] == _errs.TOOLCHAIN_MISSING
    assert result["blocker_owner"] == "environment"
    assert result["failure_kind"] == "toolchain_dependency_missing"
    assert [item["file"] for item in result["missing_dependencies"]] == ["lmroman10-italic.otf"]
    assert "改源码" not in result["recovery"]
    assert len(result["dependency_acquisitions"]) == 1
    assert sum(not network for _, network in fake.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("network_failed", [False, True])
async def test_same_font_across_preview_and_render_rechecks_offline_before_fetching(
        monkeypatch, tmp_path, network_failed):
    _with_tectonic(monkeypatch)
    state = State.new(node_type="writing", base_dir=tmp_path / "run")
    message = ("! Font TU/lmr/m/it/10.95=[lmroman10-italic]:mapping=tex-text; "
               "at 10.95pt not loadable: Metric (TFM) file or installed font not found")
    fake = _Compiles(offline_fails=10, offline_log=message, online_fails=network_failed)
    monkeypatch.setattr(latex, "_run_process", fake)
    preview = await latex.run_tex(state, tmp_path, "preview.tex", "xelatex", 60)
    assert len(preview.dependency_acquisitions) == 1
    paper = await latex.run_tex(state, tmp_path, "main.tex", "xelatex", 60)
    assert paper.missing_dependencies == preview.missing_dependencies
    # A transient network failure still allows recovery on a later call.
    assert len(paper.dependency_acquisitions) == int(network_failed)
    assert len(paper.commands) == 1 + int(network_failed)
    monkeypatch.setenv("TEXMFHOME", str(tmp_path / "changed-environment"))
    changed = await latex.run_tex(state, tmp_path, "main.tex", "xelatex", 60)
    assert len(changed.dependency_acquisitions) == 1
    fake.offline_fails = 0
    repaired = await latex.run_tex(state, tmp_path, "main.tex", "xelatex", 60)
    assert repaired.returncode == 0 and not repaired.dependency_acquisitions


@pytest.mark.parametrize("filename", ["part.tex", "refs.bib", "result.pdf", "figure.png"])
def test_missing_manuscript_inputs_do_not_become_toolchain_dependencies(filename):
    assert latex.missing_build_dependencies(f"! LaTeX Error: File `{filename}' not found.") == []


def test_optional_lookup_warnings_do_not_mask_an_undefined_citep():
    text = ("Package example Info: file 'optional.cfg' not found.\n"
            "Package example Info: file 'error.cfg' not found.\n"
            "Package biblatex Info: file 'optional.bbx' not found.\n"
            "! Undefined control sequence.\nl.1 Text \\citep{probe}\n")
    assert latex.missing_build_dependencies(text) == []


def test_texs_missing_support_file_form_keeps_unknown_dependency_origin():
    missing = latex.missing_build_dependencies("! I can't find file `private-style.sty'.")
    assert missing[0]["file"] == "private-style.sty"
    assert missing[0]["origin"] == "project_or_toolchain_dependency_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("filename,kind", [("microtype.sty", "toolchain_dependency_missing"),
                                           ("private-journal.cls", "build_dependency_missing")])
async def test_missing_build_resources_have_actionable_attribution_without_source_rewrites(
        monkeypatch, tmp_path, filename, kind):
    _with_latexmk(monkeypatch)

    async def fail(state, command, cwd, timeout, **_):
        return "done", 1, b"", f"! LaTeX Error: File `{filename}' not found.".encode()

    monkeypatch.setattr(latex, "_run_process", fail)
    result = await _compile(tmp_path / "run")
    assert result["error_code"] == _errs.TOOLCHAIN_MISSING
    assert result["failure_kind"] == kind
    assert result["missing_dependencies"][0]["file"] == filename
    assert "改源码" not in result["recovery"]
    assert result["dependency_acquisitions"] == []


def test_online_profiles_use_only_framework_bytes_in_separate_trees(monkeypatch, tmp_path):
    _with_tectonic(monkeypatch)
    (tmp_path / "paper.tex").write_text(r"\input{private-data}")
    calls = []

    async def fake(state, command, cwd, timeout, *, home, network, **kw):
        name = command[-1]
        calls.append((name, network))
        assert home == "own" and "--untrusted" in command
        if network:
            assert cwd != tmp_path and not (cwd / "paper.tex").exists()
            assert (cwd / name).read_text() == pdf_toolchain.ACQUISITION_PROBES[name]
            assert (cwd / "probe.bib").read_text() == pdf_toolchain.PROBE_BIB
            assert "--only-cached" not in command
            return "done", 0, b"", b""
        assert "--only-cached" in command
        return "done", 1, b"! LaTeX Error: File `microtype.sty' not found.", b""

    monkeypatch.setattr(latex, "_run_process", fake)
    run = _run_tex(tmp_path)
    assert len([entry for entry in calls if not entry[1]]) == 2
    assert run.returncode == 1
    assert (tmp_path / "paper.tex").read_text() == r"\input{private-data}"


def test_measure_does_not_open_a_second_acquisition_loop(monkeypatch):
    _with_tectonic(monkeypatch)
    fake = _Compiles(offline_fails=100, offline_log="! LaTeX Error: File `microtype.sty' not found.")
    monkeypatch.setattr(latex, "_run_process", fake)
    record = asyncio.run(pdf_toolchain.measure())
    assert not record["works"]
    assert len(record["dependency_acquisitions"]) == 1
    assert sum(network for _, network in fake.calls) == len(pdf_toolchain.ACQUISITION_PROBES)
    assert sum(not network for _, network in fake.calls) == 2


@pytest.mark.asyncio
async def test_a_fixed_dependency_does_not_mask_the_retried_sources_undefined_citep(monkeypatch, tmp_path):
    _with_tectonic(monkeypatch)
    offline_calls = []

    async def fake(state, command, cwd, timeout, *, home, network, **kw):
        if network:
            return "done", 0, b"", b""
        offline_calls.append(command[-1])
        said = ("! LaTeX Error: File `microtype.sty' not found." if len(offline_calls) == 1 else
                "! Undefined control sequence.\nl.1 \\citep{probe}")
        return "done", 1, said.encode(), b""

    monkeypatch.setattr(latex, "_run_process", fake)
    result = await _compile(tmp_path / "run")
    assert result["error"] == "LaTeX 编译失败"
    assert result.get("error_code") is None
    assert "Undefined control sequence" in str(result["latex_errors"])
    assert len(result["dependency_acquisitions"]) == 1


def test_acquisition_timeout_stops_the_batch_and_records_the_attempt(monkeypatch):
    _with_tectonic(monkeypatch)
    calls = []

    async def fake(state, command, cwd, timeout, *, home, network, **kw):
        calls.append(timeout)
        assert network and timeout <= pdf_toolchain.ACQUIRE_TIMEOUT_S
        return "timeout", None, b"", b""

    monkeypatch.setattr(latex, "_run_process", fake)
    attempts = []
    reason = asyncio.run(pdf_toolchain.acquire_packages(None, attempts=attempts))
    assert len(calls) == 1 and reason
    assert attempts[0]["status"] == "failed"
    assert attempts[0]["resources"][0]["status"] == "timeout"


def test_all_profiles_share_the_same_acquisition_deadline(monkeypatch):
    _with_tectonic(monkeypatch)
    monkeypatch.setattr(pdf_toolchain, "ACQUIRE_TIMEOUT_S", 10)
    budgets = []

    async def exercise():
        loop = asyncio.get_running_loop()
        now = [1000.0]

        async def fake(state, command, cwd, timeout, *, home, network, **kw):
            budgets.append(timeout)
            elapsed = min(4, timeout)
            now[0] += elapsed
            return ("timeout", None, b"", b"") if timeout < 4 else ("done", 0, b"", b"")

        with monkeypatch.context() as scope:
            scope.setattr(loop, "time", lambda: now[0])
            scope.setattr(latex, "_run_process", fake)
            attempts = []
            reason = await pdf_toolchain.acquire_packages(None, attempts=attempts)
        return reason, attempts

    reason, attempts = asyncio.run(exercise())
    assert budgets == [10, 6, 2]
    assert reason and attempts[0]["status"] == "failed"
    assert len(attempts[0]["resources"]) == 3


@pytest.mark.asyncio
async def test_fallback_measurement_cannot_retry_a_failed_acquisition_again(monkeypatch, tmp_path):
    _with_tectonic(monkeypatch)
    fake = _Compiles(offline_fails=100, online_fails=True)
    monkeypatch.setattr(latex, "_run_process", fake)
    result = await _compile(tmp_path / "run")
    assert result["error_code"] == _errs.TOOLCHAIN_MISSING
    assert sum(network for _, network in fake.calls) == len(pdf_toolchain.ACQUISITION_PROBES)
    assert len(result["dependency_acquisitions"]) == 1
    assert result["dependency_acquisitions"][0]["status"] == "failed"


def test_compatibility_profiles_cover_normal_article_capabilities():
    for size in (10, 11, 12):
        source = pdf_toolchain.ARTICLE_PROBES[f"probe-article-{size}.tex"]
        assert rf"\documentclass[{size}pt]{{article}}" in source
        assert r"\usepackage[T1]{fontenc}" in source
        assert "microtype" in source and r"\footnotesize" in source and r"\tiny" in source
    sources = "\n".join(pdf_toolchain.ARTICLE_PROBES.values())
    assert "style=authoryear" in sources and "style=numeric]" in sources
    assert r"\usepackage{lmodern}" in sources and r"\usepackage{natbib}" in sources


def test_a_profile_change_invalidates_toolchain_observations(monkeypatch):
    before = pdf_toolchain.identity()["samples_sha256"]
    monkeypatch.setitem(pdf_toolchain.ACQUISITION_PROBES, "probe-article-11.tex", "changed fixed profile")
    assert pdf_toolchain.identity()["samples_sha256"] != before


def test_font_configuration_changes_invalidate_toolchain_observations(monkeypatch, tmp_path):
    config = tmp_path / "fonts.conf"
    config.write_text("<fontconfig/>", encoding="utf-8")
    monkeypatch.setenv("FONTCONFIG_FILE", str(config))
    before = pdf_toolchain.identity()
    config.write_text("<fontconfig><!-- changed --></fontconfig>", encoding="utf-8")
    edited = pdf_toolchain.identity()
    assert edited["configuration_sha256"] != before["configuration_sha256"]

    new_config = tmp_path / "other.conf"
    monkeypatch.setenv("FONTCONFIG_FILE", str(new_config))
    after = pdf_toolchain.identity()
    assert after["configuration_sha256"] != edited["configuration_sha256"]
    assert str(new_config) not in repr(after)


@pytest.mark.asyncio
async def test_compile_rejects_configuration_changed_after_selection(monkeypatch, tmp_path):
    _with_latexmk(monkeypatch)
    monkeypatch.setenv("FONTCONFIG_FILE", str(tmp_path / "original.conf"))
    selected = latex.select_host_tools()
    monkeypatch.setenv("FONTCONFIG_FILE", str(tmp_path / "replacement.conf"))

    async def no_spawn(*args, **kwargs):
        pytest.fail("The recorded environment no longer matches this execution")

    monkeypatch.setattr(latex, "_run_process", no_spawn)
    run = await latex.run_tex(None, tmp_path, "paper.tex", "xelatex", 5, host_tools=selected)
    assert run.status == "spawn_failed"
    assert b"environment changed after toolchain selection" in run.stderr


def test_a_stale_log_from_an_earlier_round_does_not_count_as_this_rounds_complaint(
        monkeypatch, tmp_path):
    """工程目录整棵拷进现场，上一轮的 paper.log 跟着进来；这一次在排版前就撞了墙。"""
    _with_tectonic(monkeypatch)
    (tmp_path / "paper.log").write_text("! LaTeX Error: File `old.sty' not found.\n", encoding="utf-8")
    fake = _Compiles(offline_fails=1)
    monkeypatch.setattr(latex, "_run_process", fake)

    _run_tex(tmp_path)

    assert ("probe.tex", True) in fake.calls, "旧日志里的错不是这一次的：该取包"


def test_latexmk_never_fetches(monkeypatch, tmp_path):
    _with_latexmk(monkeypatch)
    fake = _Compiles(offline_fails=1)
    monkeypatch.setattr(latex, "_run_process", fake)

    _run_tex(tmp_path)

    assert fake.calls == [("paper.tex", False)], "系统 TeX Live 自己带全套包，框架不替它联网"


def test_when_fetching_fails_its_own_words_reach_the_attribution(monkeypatch, tmp_path):
    """机器没网：重编照样撞墙，但读归属的人要看到「取包没成功」和它的原因，而不是只看到墙。"""
    _with_tectonic(monkeypatch)
    fake = _Compiles(offline_fails=2, online_fails=True)
    monkeypatch.setattr(latex, "_run_process", fake)

    run = _run_tex(tmp_path)

    assert run.returncode == 1
    said = run.stderr.decode("utf-8")
    assert "联网取宏包没成功" in said and "nodename nor servname" in said, said


def test_the_measurement_fetches_through_the_same_path(monkeypatch, tmp_path):
    """实测不另开一条取包的路：它断网编样本，缺包由 run_tex 自己补。"""
    _with_tectonic(monkeypatch)
    fake = _Compiles(offline_fails=1)

    async def compiles_and_writes_the_pdf(state, command, cwd, timeout, **kw):
        result = await fake(state, command, cwd, timeout, **kw)
        if result[1] == 0 and not kw.get("network"):
            (Path(cwd) / Path(command[-1]).with_suffix(".pdf")).write_bytes(pdf_toolchain._tiny_pdf())
        return result

    monkeypatch.setattr(latex, "_run_process", compiles_and_writes_the_pdf)
    record = asyncio.run(pdf_toolchain.measure())

    assert record["works"] is True, record
    assert fake.calls[0] == ("probe.tex", False)
    assert fake.calls[-1] == (list(pdf_toolchain.ARTICLE_PROBES)[-1], False)
    assert [network for _, network in fake.calls].count(True) == len(pdf_toolchain.ACQUISITION_PROBES)
    assert len(record["dependency_acquisitions"]) == 1
    assert all(profile["network"] is False for profile in record["profiles"])


@pytest.mark.skipif(os.name == "nt", reason="executable fixtures use POSIX file modes")
def test_measurement_and_bibliography_use_the_selected_distribution(monkeypatch, tmp_path):
    front = tmp_path / "bundled"
    dist = tmp_path / "texlive"
    for directory, names in ((front, ("biber",)), (dist, ("xelatex", "biber"))):
        directory.mkdir()
        for name in names:
            binary = directory / name
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o700)
    monkeypatch.setenv("PATH", os.pathsep.join((str(front), str(dist))))
    helpers = []

    async def fake(state, command, cwd, timeout, *, target_path, **kwargs):
        assert target_path.split(os.pathsep)[0] == str(dist)
        if command[0] == str(dist / "xelatex"):
            (cwd / Path(command[-1]).with_suffix(".bcf")).write_text("fresh bibliography")
            (cwd / Path(command[-1]).with_suffix(".pdf")).write_bytes(pdf_toolchain._tiny_pdf())
        else:
            helpers.append(command[0])
        return "done", 0, b"", b""

    monkeypatch.setattr(latex, "_run_process", fake)
    record = asyncio.run(pdf_toolchain.measure())
    assert record["works"]
    assert record["identity"]["biber"] == str(dist / "biber")
    assert helpers == [record["identity"]["biber"]] * len(pdf_toolchain.ARTICLE_PROBES)


def _network_keyword(call: ast.Call) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == "network":
            return keyword.value
    return None


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _repo_python_files() -> list[Path]:
    """仓库里的 .py：git 跟踪的 + 还没提交但没被忽略的。

    不按盘扫：打过一次包，``dist/ScienceMate.app`` 里就躺着一整份 harness 的拷贝，闸会去
    判它（2026-09-24 本机正是这样红的）—— 判据随这台机器上碰巧有什么而变。
    """
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard", "-z", "*.py"],
        capture_output=True, check=True).stdout.decode("utf-8", errors="replace")
    files = [ROOT / name for name in listed.split("\0") if name and (ROOT / name).is_file()]
    assert files, "git ls-files 一个 .py 都没列出来 —— 扫描语料是空的，这条闸什么也没证明"
    return files


def test_only_the_frameworks_own_samples_compile_with_the_network():
    """``network=True`` 只许出现在取包那一处；latex.py 自己只许原样往下传。

    稿子是模型写的：让它在墙里联网，``\\input{把数据编进文件名}`` 就是一条外带通道。
    """
    allowed = {
        ROOT / "shared" / "lib" / "pdf_toolchain.py": "取包：框架写死的样本",
        ROOT / "shared" / "tools" / "library" / "latex.py": "run_tex 把自己的参数往下传",
    }
    found: list[str] = []
    for path in _repo_python_files():
        rel = path.relative_to(ROOT)
        if "tests" in rel.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _called_name(node) in {"run_tex", "_run_process"}):
                continue
            value = _network_keyword(node)
            if value is None or (isinstance(value, ast.Constant) and value.value is False):
                continue
            if path not in allowed:
                found.append(f"{rel}:{node.lineno}")
            elif path.name == "latex.py" and not (isinstance(value, ast.Name) and value.id == "network"):
                found.append(f"{rel}:{node.lineno}（latex.py 里只许原样传 network）")
    assert not found, "这些 TeX 编译打开了网络：" + "、".join(found)


def _tikz_needs(tex: str) -> dict:
    need = _needs(tex)
    need["libraries"] = {name.strip() for group in re.findall(r"\\usetikzlibrary\{([^}]+)\}", tex)
                         for name in group.split(",")}
    return need


def test_the_figure_sample_needs_everything_the_figure_backend_needs(monkeypatch):
    """出图（tikz 后端 + 它的 CJK 前言，量字宽用同一份）要的包，取包的样本里都要有 ——
    缺一个，断网的墙里那张图就编不出来，而 PDF 实测照样说「能」。"""
    from nodes.postprocess import diagram_compiler

    sample = _tikz_needs(pdf_toolchain.PROBE_TIKZ_TEX)
    for fonts in ([], ["Songti SC"]):     # 扫不到 CJK 字体 / 扫到了：两种前言
        monkeypatch.setattr("nodes.postprocess.fonts.cjk_families", lambda f=fonts: f)
        doc = diagram_compiler._TIKZ_DOC % {"cjk": diagram_compiler._cjk_preamble(), "body": ""}
        need = _tikz_needs(doc)
        assert need["class"] == sample["class"]
        assert not need["packages"] - sample["packages"], sorted(need["packages"] - sample["packages"])
        assert not need["libraries"] - sample["libraries"], sorted(need["libraries"] - sample["libraries"])


def test_classic_bibtex_entry_error_survives_a_printed_partial_pdf():
    diagnostic = ('"A. Journal" is a string literal, `journal\' is a missing field\n'
                  "---they aren't the same literal types for entry Record2020\n"
                  "while executing---line 3515 of file example.bst")
    log = diagnostic + "\n(There were 2 error messages)\nOutput written on main.pdf (27 pages)."
    assert latex.tex_errors(log) == [diagnostic]
    assert latex.tex_errors("Warning--empty journal in Record2020\n(There was 1 warning)") == []
    assert latex.tex_errors("Repeated entry---line 72 of file references.bib") == [
        "Repeated entry---line 72 of file references.bib"]


def test_successive_compiler_logs_with_identical_timestamps_are_current(tmp_path):
    import os
    path = tmp_path / "paper.log"
    path.write_text("A complaint from an earlier compilation.")
    timestamp = path.stat().st_mtime_ns
    with latex._current_logs(tmp_path, "paper.tex") as (log, _):
        assert not log.exists()
        log.write_text("An actual error from this invocation.")
        os.utime(log, ns=(timestamp, timestamp))
    assert path.read_text() == "An actual error from this invocation."
    with latex._current_logs(tmp_path, "paper.tex") as (log, _):
        assert not log.exists()
    assert path.read_text() == "An actual error from this invocation."
