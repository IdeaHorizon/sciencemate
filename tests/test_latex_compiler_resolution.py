"""compile_latex 优先使用 latexmk 和原生引擎，缺少原生工具时使用 tectonic。

真机缘起（09-08 非管理员 Windows）：Windows 上没有任何 LaTeX（pdflatex/xelatex/latexmk
全无），产品跑到 writing 出 PDF 那步就没工具可用。tectonic 单文件、非管理员、自带按需取包 +
多轮 + BibTeX、bundle 版本锁定。

tectonic 的格式文件写入私有家目录，公开宏包单独跨命令保留。只有框架固定样本
能写入宏包缓存。用户稿件离线编译。latexmk 继续使用宿主 TeX Live。
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from shared.tools.library import latex

# ── 选择 ─────────────────────────────────────────────────────────────────────

def test_resolve_prefers_latexmk(monkeypatch):
    monkeypatch.setattr(latex.shutil, "which",
                        lambda n, **kw: "/usr/bin/latexmk" if n == "latexmk" else None)
    assert latex._resolve_compiler() == ("latexmk", "/usr/bin/latexmk")


def test_resolve_falls_back_to_tectonic_when_no_native_tex(monkeypatch):
    monkeypatch.setattr(latex.shutil, "which",
                        lambda n: r"C:\afs\tectonic.exe" if n == "tectonic" else None)
    assert latex._resolve_compiler() == ("tectonic", r"C:\afs\tectonic.exe")


@pytest.mark.parametrize("engine", ["xelatex", "pdflatex", "lualatex"])
def test_selected_engine_beats_tectonic_without_latexmk(engine):
    target = {"tectonic": "/app/tectonic", engine: f"/tex/{engine}"}
    assert latex._resolve_compiler(engine, which=target.get) == (engine, target[engine])


@pytest.mark.skipif(os.name != "posix", reason="POSIX service PATH")
def test_linux_service_finds_compatible_texlive_outside_path(monkeypatch, tmp_path):
    root = tmp_path / "texlive"
    bundled = tmp_path / "bundled"
    dist = root / "2026/bin/x86_64-linux"
    for directory, names in (
        (bundled, ["tectonic", "biber"]),
        (root / "2027/bin/x86_64-linux", ["latexmk", "pdflatex"]),
        (root / "2027/bin/aarch64-linux", ["latexmk", "xelatex"]),
        (dist, ["latexmk", "xelatex", "biber", "bibtex"]),
        (root / "2025/bin/x86_64-linux", ["latexmk", "xelatex"]),
    ):
        directory.mkdir(parents=True)
        for name in names:
            binary = directory / name
            binary.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(bundled))
    monkeypatch.setattr(latex.sys, "platform", "linux")
    monkeypatch.setattr(latex.os, "uname", lambda: SimpleNamespace(machine="x86_64"))
    monkeypatch.setattr(latex, "_TEXLIVE_ROOT", root)

    tools = latex.select_host_tools()
    assert (tools.kind, tools.binary) == ("latexmk", str(dist / "latexmk"))
    assert tools.engine_binary == str(dist / "xelatex")
    assert tools.helper("biber") == str(dist / "biber")
    assert tools.helper("bibtex") == str(dist / "bibtex")
    assert tools.search_path.split(os.pathsep)[0] == str(dist)
    assert os.environ["PATH"] == str(bundled)
    assert latex.absent_compilers() == [] and not latex.no_tex_engine()
    assert latex.select_host_tools(path_only=True).binary == str(bundled / "tectonic")
    assert latex._resolve_compiler(which={}.get) == ("latexmk", "latexmk")
    (dist / "latexmk").unlink()
    assert latex._resolve_compiler() == ("xelatex", str(dist / "xelatex"))
    monkeypatch.setenv("PATH", str(root / "2025/bin/x86_64-linux"))
    assert latex.select_host_tools().binary == str(root / "2025/bin/x86_64-linux/latexmk")


def test_resolve_defaults_to_latexmk_when_neither_on_path(monkeypatch):
    # 两者都不在 PATH：照常拼 latexmk 命令交给 spawn，**不在这里下结论**。
    # 控制面的 PATH 只是对沙箱环境的猜测；"这台机器到底有没有 LaTeX"由真正起
    # 进程的那一层回答（spawn 的 status=spawn_failed → _launch_failure 现算）。
    monkeypatch.setattr(latex.shutil, "which", lambda n, **kw: None)
    assert latex._resolve_compiler() == ("latexmk", "latexmk")


# ── 命令拼装 ─────────────────────────────────────────────────────────────────

def _capture_run_process(monkeypatch):
    captured: dict = {}

    async def fake(state, command, cwd, timeout, *, home="host", network=False, **kw):
        captured["command"] = command
        captured["cwd"] = cwd
        captured["home"] = home
        captured["network"] = network
        return "done", 0, b"", b""

    monkeypatch.setattr(latex, "_run_process", fake)
    return captured


@pytest.mark.asyncio
async def test_latexmk_keeps_caller_cwd_without_imported_rc_or_shell_escape(monkeypatch, tmp_path):
    monkeypatch.setattr(latex.shutil, "which",
                        lambda n, **kw: "/usr/bin/latexmk" if n == "latexmk" else None)
    cap = _capture_run_process(monkeypatch)
    run = await latex.run_tex(
        None, tmp_path, "paper.tex", "xelatex", 60)
    assert run.returncode == 0 and run.compiler == "latexmk"
    assert cap["command"] == [
        "/usr/bin/latexmk", "-xelatex", "-norc", "-no-shell-escape", "-cd-", "-interaction=nonstopmode",
        "-halt-on-error", "-file-line-error", "paper.tex",
    ]
    assert cap["home"] == "host", "系统 TeX Live 是用户的程序：要看见用户的家（TEXMFHOME 里的个人宏包）"
    assert cap["network"] is False, "稿子是模型写的：编译默认断网"


@pytest.mark.asyncio
async def test_tectonic_command_keeps_logs_and_writes_into_compile_dir(monkeypatch, tmp_path):
    # 只有 tectonic：命令要 --keep-logs（版式审计读 .log）+ --outdir compile_dir。
    monkeypatch.setattr(latex.shutil, "which",
                        lambda n, **kw: "tectonic" if n == "tectonic" else None)
    cap = _capture_run_process(monkeypatch)
    compile_dir = tmp_path / "cd"
    compile_dir.mkdir()
    run = await latex.run_tex(
        None, compile_dir, "paper.tex", "xelatex", 60)
    assert run.returncode == 0 and run.compiler == "tectonic"
    assert cap["command"] == [
        "tectonic", "--untrusted", "--keep-logs", "--only-cached", "--outdir", str(compile_dir), "paper.tex",
    ]
    assert not (compile_dir / ".tectonic-cache").exists()
    assert cap["home"] == "own", (
        "tectonic 自成一体：住墙给的家。照用用户的家，干净 Windows 上它的 formats 目录建不出来")
    assert cap["network"] is False, "稿子是模型写的：编译默认断网（宏包由框架自己的样本取）"


@pytest.mark.asyncio
async def test_neither_on_path_still_builds_latexmk_command(monkeypatch, tmp_path):
    # 两者都不在 PATH：仍拼 latexmk 命令并走 _run_process。真机上由 spawn 报
    # not-found，归属在 _launch_failure 里定 —— 判决属于知道真相的那一层。
    monkeypatch.setattr(latex.shutil, "which", lambda n, **kw: None)
    cap = _capture_run_process(monkeypatch)
    await latex.run_tex(None, tmp_path, "paper.tex", "pdflatex", 60)
    assert cap["command"][0] == "latexmk"


@pytest.mark.asyncio
@pytest.mark.parametrize("target_latexmk", ["/usr/bin/latexmk", None])
async def test_wsl_discovers_tex_in_its_own_managed_path(
    monkeypatch, tmp_path, target_latexmk,
):
    monkeypatch.setattr(latex.execution_target, "_declared",
                        latex.execution_target.parse("wsl:Ubuntu"))
    monkeypatch.setattr(latex.shutil, "which", lambda n: r"C:\MiKTeX\latexmk.exe")
    commands = []

    async def managed(state, command, cwd, timeout, **options):
        commands.append((command, options))
        assert cwd == tmp_path and not options.get("network")
        if len(commands) == 1:
            assert command[:3] == ["python3", "-I", "-c"]
            programs = {"latexmk": target_latexmk, "tectonic": "/mnt/c/bin/tectonic.exe"}
            return "done", 0, json.dumps(["/usr/bin:/bin", programs]).encode(), b""
        assert options["target_path"] == "/usr/bin:/bin"
        return "done", 0, b"", b""

    monkeypatch.setattr(latex, "_run_process", managed)
    result = await latex.run_tex(None, tmp_path, "paper.tex", "xelatex", 20)
    assert result.execution_target == "wsl:Ubuntu"
    if target_latexmk:
        assert result.status == "done"
        assert result.commands[0][0] == target_latexmk
        assert "-no-shell-escape" in result.commands[0]
    else:
        assert len(commands) == 1 and result.status == "spawn_failed"
        error = latex._launch_failure(result, "", {})
        assert error["error_code"] == latex._errs.TOOLCHAIN_MISSING
        assert error["execution_target"] == "wsl:Ubuntu"


@pytest.mark.skipif(os.name != "posix", reason="POSIX TeX Live frontends")
def test_texlive_symlink_finds_sibling_programs_without_replacing_engine(monkeypatch, tmp_path):
    """A service can see two links while latexmk's PDF converter is absent from PATH."""
    import shutil

    links, dist = tmp_path / "bin", tmp_path / "texlive/bin/arch"
    links.mkdir()
    dist.mkdir(parents=True)
    for name in ("latexmk", "xetex", "xdvipdfmx", "bibtex"):
        (dist / name).touch(mode=0o755)
    (dist / "xelatex").symlink_to("xetex")
    for name in ("latexmk", "xelatex"):
        (links / name).symlink_to(dist / name)
    monkeypatch.setenv("PATH", str(links))
    tools = latex.select_host_tools()
    assert tools.engine_binary == str(links / "xelatex")
    assert tools.helper("bibtex") == str(dist / "bibtex")
    assert shutil.which("xdvipdfmx", path=tools.search_path) == str(dist / "xdvipdfmx")
    assert latex.select_host_tools(path_only=True).search_path == os.environ["PATH"] == str(links)


@pytest.mark.asyncio
async def test_public_tex_bundle_is_writable_only_for_acquisition(tmp_path, monkeypatch):
    from core.isolation import _native
    from shared.lib import cancellable_subprocess

    monkeypatch.setattr(_native, "cache_root", lambda: tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    helper = tmp_path / "biber"
    helper.touch()
    seen = []

    async def capture(*args, **options):
        seen.append(options)
        return "done", 0, b"", b""

    monkeypatch.setattr(cancellable_subprocess, "spawn_and_wait", capture)
    monkeypatch.setattr(latex.shutil, "which", lambda name, **kw: str(helper))
    for online in (True, False):
        await latex._run_process(None, ["tectonic"], work, 10, home="own", network=online)
    download, compile_ = seen
    cache = tmp_path / "sciencemate-tectonic"
    assert download["writable_roots"] == [work, cache]
    assert download["sandbox_read_grants"] == [helper]
    assert compile_["writable_roots"] == [work]
    assert compile_["readonly_roots"] == [cache]
    for options in seen:
        assert options["sandbox_private_cache"] is True
        assert options["sandbox_environment"]["TECTONIC_CACHE_DIR"] == str(cache)
    if os.name != "nt":
        cache.rmdir()
        cache.symlink_to(work, target_is_directory=True)
        status, *_ = await latex._run_process(None, ["tectonic"], work, 10, home="own", network=True)
        assert status == "spawn_failed" and len(seen) == 2
