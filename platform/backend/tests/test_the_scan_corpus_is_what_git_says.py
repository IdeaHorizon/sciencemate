"""扫盘闸的语料 = git 说的那些文件。不是遍历文件树猜出来的（#878）。

## 病例

`source_files()` 曾经走 `REPO_ROOT.rglob(pattern)`，靠一组形状启发式排除非源码：
点开头的目录、`__pycache__`/`node_modules`、「装好的解释器」、`.app` 目录、以及
**`exec` 一遍打包脚本**去问它把产物写在哪。

两次事故都由这条路来的：

* 打完包的工作树里跑后端全量 → **13 红**，把 `dist/`（1.4 GB，含后端源码完整副本）
  挪出去再跑 → 5 红。「只许一处」类的闸看到了第二份、第三份。
* 打包器顶层多了一句 `sys.path.insert` + `from scripts.package import ...`，而 pytest
  收集阶段已经把**后端的** `scripts` 包放进 `sys.modules` → 打包器 import 炸 →
  `source_files()` 炸 → **每一条扫盘闸一起报错**，报错落在离病因很远的地方。

## 判据

排除规则只有一份，就是 `.gitignore`。所以这里只验两件事：

1. 被 git ignore 的东西**不在语料里**（无论它长什么样、放在哪）；
2. 没被 ignore 的源码**在语料里**，哪怕它还没 `git add`（新写的文件里的违规不该等到
   add 之后才被闸看见）。

第三条是 fail-closed：问不到 git 要**抛**，不能返回空集 —— 扫到空集是「全绿着把闸
关掉」，比红更贵。
"""
from __future__ import annotations

import os
import subprocess

import pytest

from tests.repository_sources import REPO_ROOT, RepositorySourcesUnavailable, source_files


def _ignored(repo, paths):
    # One Git invocation, even for a large tree. NUL preserves tabs, spaces and newlines.
    result = subprocess.run(
        ["git", "check-ignore", "--stdin", "-z"], cwd=repo, capture_output=True,
        input=b"".join(os.fsencode(path) + b"\0" for path in paths),
    )
    if result.returncode not in (0, 1):  # matches / no matches
        result.check_returncode()
    return [os.fsdecode(item) for item in result.stdout.split(b"\0") if item]


def test_ignore_check_preserves_path_boundaries_and_git_errors(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("dist/\n", encoding="utf-8")
    ignored = "dist/空 格\nname.py"
    assert _ignored(tmp_path, ["app/main.py", ignored]) == [ignored]
    assert not _ignored(tmp_path, ["app/main.py"])
    with pytest.raises(subprocess.CalledProcessError):
        _ignored(tmp_path, ["../outside.py"])


def test_nothing_git_ignores_is_in_the_corpus():
    """`dist/`、`.venv/`、随包解释器、`.app` 产物 —— 一条规则全覆盖。"""
    offenders = _ignored(REPO_ROOT, (rel.as_posix() for rel, _text in source_files("*.py")))
    assert not offenders, (
        "语料里混进了被 git ignore 的文件：" + ", ".join(offenders[:5])
        + "\n排除规则只该有一份（.gitignore）。"
    )


def test_a_brand_new_file_is_already_in_the_corpus(tmp_path, monkeypatch):
    """还没 `git add` 的源码也算我们的 —— 否则新文件里的违规能一路绿到 add 为止。

    在一个临时仓库里验，不往真仓库里写探针：这条曾把 `_scan_corpus_probe.py`
    写进真的 `app/` 再删掉，`-n 6` 下另一个 worker 上遍历 `app/` 的闸刚好列到它、
    读时已经没了 → FileNotFoundError（2026-10-20，PR#1241 的 public-tree 红）。
    要验的是口径（tracked ∪ untracked − ignored），口径在哪个仓库里都一样。
    """
    from tests import repository_sources

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("dist/\n", encoding="utf-8")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "brand_new.py").write_text("# not added yet\n", encoding="utf-8")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "copy.py").write_text("# build output\n", encoding="utf-8")

    monkeypatch.setattr(repository_sources, "REPO_ROOT", tmp_path)
    repository_sources._ours.cache_clear()
    try:
        seen = {rel.as_posix() for rel, _text in repository_sources.source_files("*.py")}
    finally:
        repository_sources._ours.cache_clear()
    assert "app/brand_new.py" in seen, "新写的、未 add 的源码不在语料里 —— 闸看不见它"
    assert "dist/copy.py" not in seen, "被 ignore 的东西混进了语料"


def test_the_corpus_is_not_empty():
    """非空自检：扫到空集时所有闸都会**全绿着**空转。"""
    count = sum(1 for _ in source_files("*.py"))
    assert count > 500, f"只扫到 {count} 个源文件 —— 判据多半在空转"


def test_git_being_unavailable_is_loud(monkeypatch):
    """问不到 git 要抛，不许悄悄返回空集。"""
    from tests import repository_sources

    repository_sources._ours.cache_clear()

    def boom(*_args, **_kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(repository_sources.subprocess, "run", boom)
    with pytest.raises(RepositorySourcesUnavailable):
        list(repository_sources.source_files("*.py"))
    repository_sources._ours.cache_clear()


def test_the_helper_does_not_execute_the_packager():
    """扫盘 helper 不许再 `exec` 打包器。

    那条路让**打包器任何导入期副作用**连坐全部扫盘闸，而且报错指不回病因。
    现在 `dist/` 由 `.gitignore` 排除，问打包器"你写在哪"这件事整个不需要了。
    """
    source = (REPO_ROOT / "platform" / "backend" / "tests" / "repository_sources.py").read_text(
        encoding="utf-8")
    assert "exec_module" not in source
    assert "build_mac_app" not in source
