"""Cwd changes must have the same semantics in admission and in a payload."""
import asyncio
import shlex
import tarfile
from pathlib import Path

import pytest

from nodes.experiment.tools import env_provision, ledger, resource_manager, run_bootstrap, safe_bash as sb
from nodes.experiment.tests.test_required_workdir import state, _run_root, requires_sandbox


TAR = "tar xzf ../dl/geog.tar.gz -C ../../runtime/geog"
CHAIN = "cd build/src && echo unpack; "
WRF = (
    "cd build/src && tar xzf ../dl/v4.6.1.tar.gz && mkdir -p WPS jasper && "
    "tar xzf ../dl/v4.6.0 -C WPS --strip-components=1 && "
    "tar xzf ../dl/version-1.900.1 -C jasper --strip-components=1 && ls; "
    'echo "=== geog"; tar xzf ../dl/geog_low_res_mandatory.tar.gz -C ../../runtime/geog '
    '&& ls ../../runtime/geog; echo "=== configure arch detection"; '
    'grep -n "uname" WRF-4.6.1/configure | head -30'
)


@pytest.mark.parametrize("command", [
    WRF, CHAIN + TAR, CHAIN + "unzip ../dl/geog.zip -d ../../runtime/geog",
    CHAIN + "mkdir -p ../../runtime/geog",
    CHAIN + "cp input ../../runtime/geog", CHAIN + "echo hi > ../../runtime/geog",
    "cd build; cd src; " + TAR,
    "cd build/src 2>err.log; " + TAR,
    "cd build && cd src 2>err.log; " + TAR,
    "cd build\r\ncd src\r\n" + TAR + "\r\ntrue",
])
def test_gate_and_executor_agree(state, command, monkeypatch):
    root = _run_root(state)
    (root / "build/src").mkdir(parents=True)
    (root / "runtime").mkdir()
    observed = {}
    state.hook_state["node_inputs"]["prereg_assignment"] = {"kind": "none", "reason": "Probe"}
    asyncio.run(run_bootstrap.establish(state))
    assert ledger.bootstrap_phase(state) == "ready"
    path_guard = sb._bash_path_effects_guard

    def inspect(state, cmd, cwd, **kwargs):
        observed["checked"] = cmd
        observed["paths"] = [Path(p) for _, p in kwargs["effects"] if p != sb.UNRESOLVED]
        return path_guard(state, cmd, cwd, **kwargs)

    async def capture(state, cmd, **kwargs):
        observed["submitted"] = cmd
        return dict(status="success", returncode=0, stdout_tail="", stderr_tail="")

    monkeypatch.setattr(sb, "_bash_path_effects_guard", inspect)
    monkeypatch.setattr(sb, "_exec_and_log", capture)
    result = asyncio.run(sb._safe_run_bash(state, command, cwd=str(root)))
    assert "submitted" in observed, result
    assert root / "runtime/geog" in observed["paths"]
    assert all(p.is_relative_to(root) for p in observed["paths"]), observed
    assert observed["checked"] == observed["submitted"]
    assert "\r" not in observed["submitted"]
    assert observed["submitted"].count(sb._CD_FAILFAST_MARKER) == command.count("cd ")


@pytest.mark.parametrize("command", [
    'echo "literal; cd build/src; still literal"',
    "echo 'literal; cd build/src; still literal'",
    "echo ok # comment; cd wrong; true",
    "cat <<'TXT'\ncd not-a-command\nTXT",
    "python -c 'print(1); cd x; print(2)'",
    "cd a || echo fallback", "if cd path; then pwd; fi", "cd -",
    "echo x | cd dir", "cd a && echo ok || echo fallback",
    "(cd inner && touch file); echo ok", "while cd path; do break; done",
])
def test_unrelated_text_and_explicit_control_flow_are_unchanged(command):
    assert sb._harden_leading_cd(command) == (command, [])


@pytest.mark.parametrize("command", [
    "if cd probe; then cd real; touch out; fi",
    "for name in one two; do cd real; touch out; done",
    "(cd real; touch out)",
])
def test_only_statement_bodies_are_hardened(command):
    prepared, targets = sb._harden_leading_cd(command)
    assert targets == ["real"]
    assert sb._harden_leading_cd(prepared) == (prepared, [])


def test_after_heredoc_and_unicode():
    prefix = "printf '地形'; cat <<'END'\ncd fake\nEND\n"
    text, dirs = sb._harden_leading_cd(prefix + 'cd "目录 名"; echo ok')
    assert dirs == ['"目录 名"']
    assert text.startswith(prefix)
    assert sb._harden_leading_cd(text) == (text, [])


@pytest.mark.parametrize("command", [
    "cd build/src || echo fallback; " + TAR, "(cd build/src); " + TAR,
    TAR, "cd build/src && echo ok; mkdir -p ../../../../runtime/geog",
])
def test_real_alternative_writes_still_visible(tmp_path, command):
    cwd = tmp_path / "project/experiments"
    text, _ = sb._harden_leading_cd(command)
    effects = sb._analyze_shell_path_effects(text, str(cwd))
    assert str(tmp_path / "runtime/geog") in [p for op, p in effects]


@pytest.fixture
def foreign(tmp_path, monkeypatch):
    # POSIX pytest may run under /tmp (normally unclaimed scratch).
    # Simulate an undeclared external root only for these grant-shape tests.
    outside = tmp_path / "external"
    outside.mkdir()
    classify = sb._classify_write_path

    def external(path, state, **kwargs):
        if Path(path).is_relative_to(outside):
            return "unknown_absolute", "undeclared fixture directory"
        return classify(path, state, **kwargs)

    monkeypatch.setattr(sb, "_classify_write_path", external)
    return outside


@pytest.mark.parametrize("command,expected", [
    ("mkdir -p newroot/subdir", "newroot/subdir"),
    ("tar xf a.tar -C newroot/subdir", "newroot/subdir"),
    ("unzip a.zip -d newroot/subdir", "newroot/subdir"),
    ("install -d newroot/subdir", "newroot/subdir"),
    ("cp -t newroot/subdir a b", "newroot/subdir"),
    ("cmake -S src -B newroot/subdir", "newroot/subdir"),
    ("pip install --target newroot/subdir pkg", "newroot/subdir"),
    ("pip install --report newroot/report.json pkg", "newroot"),
    ("tar cf newroot/archive.tar src", "newroot"),
    ("echo hello > newroot/out.txt", "newroot"),
])
def test_directory_grant_never_expands_to_missing_parent(state, foreign, command, expected):
    outside = foreign
    result = sb._bash_path_effects_guard(state, command, str(outside))
    assert result["status"] == "pause", result
    meta = result["pause_event"]["metadata"]
    assert Path(meta["registers_root"]) == outside / expected
    assert not (outside / "newroot").exists()


def test_environment_and_changed_contents_bound_to_approval(state, foreign):
    root = _run_root(state)
    path = env_provision.env_path_for_state(state)
    path.parent.mkdir(exist_ok=True, parents=True)
    cmd = "cd .; echo test > " + shlex.quote((foreign / "foreign.txt").as_posix())

    def ask(value):
        path.write_text("export DATASET=" + value + "\n", encoding="utf-8")
        result = asyncio.run(sb._safe_run_bash(state, cmd, cwd=str(root)))
        assert result["status"] == "pause", result
        return result["pause_event"]["metadata"]["authorization_key"]

    first = ask("a")
    assert str(path.as_posix()) in first and sb._CD_FAILFAST_MARKER in first
    assert first == ask("a")
    assert first != ask("b")


@pytest.mark.parametrize("command", [CHAIN + TAR, WRF])
def test_managed_local_submission_renders_same_directory_check(state, command):
    root = _run_root(state)
    (root / "build/src").mkdir(parents=True)
    (root / "runtime/geog").mkdir(parents=True)
    result = asyncio.run(resource_manager._submit_job(
        state, command, scheduler="local", dry_run=True, workdir=str(root),
    ))
    assert result["status"] == "success", result
    script = Path(result["script_path"]).read_text(encoding="utf-8")
    assert sb._harden_leading_cd(command)[0] in script
    assert script.count(sb._CD_FAILFAST_MARKER) == 1


@requires_sandbox
def test_v3_real_unpack_after_chain(state):
    """Exercise actual admission, the sandbox and tar on a tiny local archive."""
    state.hook_state["node_inputs"]["prereg_assignment"] = {"kind": "none", "reason": "Probe"}
    asyncio.run(run_bootstrap.establish(state))
    assert ledger.bootstrap_phase(state) == "ready"
    root = _run_root(state)
    (root / "build/src").mkdir(parents=True)
    (root / "build/dl").mkdir()
    (root / "runtime/geog").mkdir(parents=True)
    marker = root / "sample"
    marker.write_bytes(b"WRF-path-test")
    with tarfile.open(root / "build/dl/geog.tar.gz", "w:gz") as archive:
        archive.add(marker, arcname="marker.txt")
    result = asyncio.run(sb._safe_run_bash(state, CHAIN + TAR, cwd=str(root)))
    assert result.get("returncode") == 0, result
    assert (root / "runtime/geog/marker.txt").read_bytes() == marker.read_bytes()
    assert not (root.parent.parent / "runtime/geog/marker.txt").exists()


@requires_sandbox
@pytest.mark.parametrize("exists", [True, False])
def test_managed_shell_actual_write_or_exit(state, exists):
    root = _run_root(state)
    child = root / "subdir"
    if exists:
        child.mkdir()
    result = asyncio.run(sb._safe_run_bash(
        state, "cd subdir && echo active; printf marker > result.txt", cwd=str(root),
    ))
    assert result["returncode"] == (0 if exists else 73), result
    assert not (root / "result.txt").exists()
    if exists:
        assert (child / "result.txt").read_text() == "marker"
    else:
        assert not child.exists()


@requires_sandbox
def test_failed_redirect_on_cd_cannot_write_in_inherited_directory(state):
    root = _run_root(state)
    (root / "subdir").mkdir()
    result = asyncio.run(sb._safe_run_bash(
        state, "cd subdir 2>missing/err; echo wrong > unexpected", cwd=str(root),
    ))
    assert result["returncode"] == 73, result
    assert "重定向" in result["error"]
    assert result["blocker"]["target"] == "subdir"
    assert not (root / "unexpected").exists()


def test_directory_disappearing_cannot_broaden_existing_approval(state, foreign):
    directory = foreign / "target"
    directory.mkdir()

    def key():
        result = sb._bash_path_effects_guard(state, "cp sample target", str(directory.parent))
        return result["pause_event"]["metadata"]["authorization_key"]

    existing = key()
    directory.rmdir()
    assert key() != existing


def test_unavailable_parser_leaves_source_unmodified(monkeypatch):
    monkeypatch.setattr(sb._bash_semantics, "_PARSER", None)
    assert sb._harden_leading_cd(WRF) == (WRF, [])
    source = "printf '%s' 'a\r\nb'\r\n"
    assert sb._harden_leading_cd(source) == (source, [])


@pytest.mark.parametrize("source", [
    "cd build\ncd child\nprintf OK > out.txt\n",
    "cd '目录 名'\ncd ..\nprintf OK > 'out.txt'\ntrue",
    "cd -- build\nprintf OK \\\n > out.txt",
    "printf OK |\ncat > out.txt",
    "if cd probe; then\npwd\nfi",
    "cd missing || cd build\nprintf OK > out.txt",
    "f() {\ncd build\nprintf OK > out.txt\n}\nf",
    "(cd build\nprintf OK > out.txt)",
    "bash -c 'cd build\nprintf OK > out.txt'",
    "env bash -e -c 'cd build\nprintf OK > out.txt'",
    "command sh -c 'cd build\nprintf OK > out.txt'",
    'bash -lc "cd build\nprintf OK > out.txt"',
    "printf '%s' \"$(cd build\npwd)\"\n",
    "cat <<'EOF'\nEOF\nprintf DONE",
])
def test_shell_syntax_uses_lf_before_admission(source):
    expected = sb._harden_leading_cd(source)
    actual = sb._harden_leading_cd(source.replace("\n", "\r\n"))
    assert actual == expected
    assert sb._harden_leading_cd(actual[0]) == (expected[0], [])


@pytest.mark.parametrize("data", [
    "printf '%s' 'a\r\nb'", 'printf "%s" "a\r\nb"',
    "printf '%s' $'a\r\nb'", "printf '%s' 'a\rb'",
    "python -c 'print(1)\r\nprint(2)'",
    "bash sample.sh -c 'a\r\nb'",
    "bash -c 'echo ok' 'a\r\nb'",
    "printf '%s' \"$name\r\nb\"",
    "bash -c 'printf \"%s\" \"a\r\nb\"'",
])
def test_preserve_data_even_beside_a_statement_ending(data):
    assert sb._harden_leading_cd(data + "\r\ntrue") == (data + "\ntrue", [])


@pytest.mark.parametrize("body", ["\r\n  a\r\nb\r\n", "a\nb\n", "\r\n", "a\r\nb\n"])
def test_heredoc_body_including_leading_blank_lines_is_data(body):
    raw = "cat <<'EOF'\r\n" + body + "EOF\r\nprintf DONE"
    assert sb._harden_leading_cd(raw) == ("cat <<'EOF'\n" + body + "EOF\nprintf DONE", [])


@requires_sandbox
def test_failure_reports_actual_cd_statement(state):
    root = _run_root(state)
    (root / "build").mkdir()
    result = asyncio.run(sb._safe_run_bash(
        state, "cd build; cd missing; printf WRONG > out.txt", cwd=str(root),
    ))
    assert result["returncode"] == 73, result
    assert result["blocker"]["target"] == "missing"
    assert result["blocker"]["cd_index"] == 2
    assert sb._CD_FAILFAST_MARKER not in result["stderr_tail"]
    assert not (root / "build/out.txt").exists()


@pytest.mark.parametrize("cmd", ["bash sample.sh", "bash -e sample.sh", ". ./sample.sh",
                                 "source ./sample.sh", "./sample.sh"])
def test_linux_script_conflict_and_recovery_without_rewriting_input(state, monkeypatch, cmd):
    state.hook_state["node_inputs"]["prereg_assignment"] = {"kind": "none", "reason": "Probe"}
    asyncio.run(run_bootstrap.establish(state))
    assert ledger.bootstrap_phase(state) == "ready"
    root = _run_root(state)
    script = root / "sample.sh"
    original = b"#!/bin/bash\r\ncd build\r\nprintf OK > answer\r\n"
    script.write_bytes(original)
    monkeypatch.setattr(sb, "uses_wsl_paths", lambda: True)
    result = asyncio.run(sb._safe_run_bash(state, cmd, cwd=str(root)))
    assert result["reason"] == "shell_script_crlf", result
    assert result["blocker"]["line"] == (1 if cmd == "./sample.sh" else 2)
    assert result["payload_spawned"] is False
    assert script.read_bytes() == original
    assert not (root / "answer").exists()
    copy = root / "copy.sh"
    copy.write_bytes(original.replace(b"\r\n", b"\n"))
    assert sb._script_line_ending_error(cmd.replace("sample", "copy"), str(root)) is None
    script.write_bytes(b"#!/bin/bash\ncat <<'EOF'\na\r\nb\nEOF\necho hi # comment\r\n")
    assert sb._script_line_ending_error(cmd, str(root)) is None


def test_script_diagnosis_does_not_guess_files(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "uses_wsl_paths", lambda: True)
    root = tmp_path / "work"
    root.mkdir()
    (root / "sample.sh").write_bytes(b"cd missing\r\npwd\r\n")
    (tmp_path / "sample.sh").write_bytes(b"cd missing\r\npwd\r\n")
    for cmd in ("cat sample.sh", "printf 'bash sample.sh'", "bash ../sample.sh",
                "bash $script", "bash missing.sh", "bash -c 'echo sample.sh'",
                "cd subdir && bash sample.sh", "./sample.sh", "python sample.sh"):
        assert sb._script_line_ending_error(cmd, str(root)) is None, cmd


def test_lf_opener_does_not_promote_cr_data_to_executable_code():
    cmd = "cat <<EOF\nEOF\r\ncd still_data\nEOF\n"
    assert sb._harden_leading_cd(cmd) == (cmd, [])


def test_local_job_preserves_data_while_preparing_source(state):
    root = _run_root(state)
    raw = "cd .\r\nprintf '%s' 'a\r\nb' > out.txt\r\ntrue"
    result = asyncio.run(resource_manager._submit_job(
        state, raw, scheduler="local", dry_run=True, workdir=str(root)))
    assert result["status"] == "success", result
    script = Path(result["script_path"]).read_bytes()
    assert sb._harden_leading_cd(raw)[0].encode() in script
    assert b"cd .\r\n" not in script
    assert b"'a\r\nb'" in script
