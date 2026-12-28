"""The command approved and planned must be the one interpreted by the shell."""
import subprocess
import sys

import pytest

import shared.tools.builtin  # noqa: F401
from core import approvals, tool_registry
from core.state import State
from shared.lib.shell import bash_shell, prepare_source


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file name and bash control")
@pytest.mark.parametrize("source,expected,data", [
    ("cd build\r\nprintf OK > out.txt", "build/out.txt", b"OK"),
    ("printf OK > out.txt\r\nprintf done", "out.txt", b"OK"),
    ("printf OK |\r\ncat > out.txt", "out.txt", b"OK"),
    ("printf %s \\\r\n'中文 空格' > out.txt", "out.txt", "中文 空格".encode()),
    ("printf '%s' 'a\r\nb' > out.txt\r\nfalse || :", "out.txt", b"a\r\nb"),
    ('printf "%s" "a\r\nb" > out.txt\r\n:', "out.txt", b"a\r\nb"),
    ("cat > out.txt <<'END'\r\nA\r\nB\r\nEND\r\n:", "out.txt", b"A\r\nB\r\n"),
])
def test_statement_endings_and_literal_bytes_are_independent(tmp_path, source, expected, data):
    (tmp_path / "build").mkdir()
    command = prepare_source(source)
    assert prepare_source(command) == command
    subprocess.run([bash_shell(), "-o", "pipefail", "-c", command], cwd=tmp_path, check=True)
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == [tmp_path / expected]
    assert (tmp_path / expected).read_bytes() == data


@pytest.mark.asyncio
async def test_approval_and_dispatch_share_the_same_command(tmp_path, monkeypatch):
    from core.bootstrap import bootstrap
    bootstrap()
    state = State.new("experiment", tmp_path / "runs")
    observed = []

    async def dispatch(tool, state, **kwargs):
        observed.append((approvals.current_operation(state)["arguments"]["cmd"], kwargs["cmd"]))
        return {"status": "success"}

    monkeypatch.setattr(tool_registry, "_execute_with_witness", dispatch)
    for name in ("run_bash", "safe_run_bash"):
        await tool_registry.execute(name, state, cmd="cd build\r\npwd")
        for bad in ("cat <<EOF\r\nhi\nEOF\npwd", "echo 'open\r\npwd", "cat <<EOF\r\nhi"):
            receipt = await tool_registry.execute(name, state, cmd=bad)
            assert receipt["executed"] is False
            assert receipt["error_code"] == "ambiguous_shell_source"
    assert observed == [("cd build\npwd", "cd build\npwd")] * 2


@pytest.mark.asyncio
async def test_unrepresentable_data_fails_before_approval_only_on_native_msys(tmp_path, monkeypatch):
    from core import execution_target
    from core.bootstrap import bootstrap
    from shared.lib import shell

    bootstrap()
    state = State.new("experiment", tmp_path / "runs")
    observed = []

    async def dispatch(tool, state, **kwargs):
        approved = approvals.current_operation(state)["arguments"]["cmd"]
        observed.append((approved, kwargs["cmd"]))
        return {"status": "success"}

    monkeypatch.setattr(tool_registry, "_execute_with_witness", dispatch)
    monkeypatch.setattr(shell, "_WINDOWS", True)
    monkeypatch.setattr(execution_target, "current", lambda: execution_target.LOCAL)
    cases = [
        ("printf %s 'a\rb'", 1),
        ('cd build\r\nprintf %s "a\r\nb"', 2),
        ("cat <<'EOF'\r\na\r\nb\r\nEOF\r\n:", 2),
    ]
    for name in ("run_bash", "safe_run_bash"):
        for source, row in cases:
            receipt = await tool_registry.execute(name, state, cmd=source)
            assert receipt["executed"] is False
            assert "Git Bash" in receipt["error"] and f"第 {row} 行" in receipt["error"]
    assert not observed

    explicit = r"printf 'a\r\nb'"
    await tool_registry.execute("run_bash", state, cmd="cd build\r\n" + explicit)
    assert observed == [("cd build\n" + explicit,) * 2]
    monkeypatch.setattr(execution_target, "current", lambda: execution_target.parse("wsl:Ubuntu"))
    for source, _ in cases:
        await tool_registry.execute("safe_run_bash", state, cmd=source)
        assert observed[-1] == (prepare_source(source),) * 2
    assert len(observed) == len(cases) + 1
