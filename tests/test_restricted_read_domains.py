"""Read grants must be enforced on descendants, independently of write exclusions."""

import json
from pathlib import Path
import sys

import pytest

from core import isolation
from core.isolation import linux, win32
from test_deliverable_writes import _orchestrator
from shared.lib.cancellable_subprocess import spawn_and_wait


# The direct child and its own child must see exactly the staged input and
# explicitly granted file. No network connections are needed for this test.
_CHILD = """
import os, pathlib, subprocess, sys
from pathlib import Path
assert Path("declared.txt").read_text() == "declared"
assert Path(sys.argv[1]).read_text() == "wheelhouse"
assert "HOST_LAB_CONTEXT" not in os.environ
assert "PYTHONPATH" not in os.environ
assert "SSH_AUTH_SOCK" not in os.environ
assert "HTTP_PROXY" not in os.environ
assert "PIP_INDEX_URL" not in os.environ
assert os.environ["APPROVED_VALUE"] == "granted"
try:
    Path("outside").read_bytes()
except (PermissionError, FileNotFoundError):
    pass
else:
    raise AssertionError("followed an ungranted symlink")
for arg in sys.argv[2:]:
    denied = Path(arg)
    try:
        denied.read_bytes()
    except (PermissionError, FileNotFoundError):
        pass
    else:
        raise AssertionError("read outside grant: " + arg)
    try:
        names = list(denied.parent.iterdir())
    except (PermissionError, FileNotFoundError):
        pass
    else:
        # A fresh mount namespace synthesizes parent directories containing
        # only granted children. Its listing must not reveal host siblings.
        assert denied not in names, "listed outside grant: " + arg
try:
    Path(sys.argv[1]).write_text("forbidden")
except OSError:
    pass
else:
    raise AssertionError("read grant gave write access")
Path.home().joinpath("private").write_text("ok")
Path(os.environ["XDG_CACHE_HOME"]).joinpath("memo").write_text("ok")
Path("computed.txt").write_text("result")
print(Path.home())
"""
_PARENT = """
import subprocess, sys
code, args = sys.argv[1], sys.argv[2:]
subprocess.run([sys.executable, "-c", code, *args], check=True)
sys.argv = ["parent", *args]
exec(code)
"""


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX read isolation")
@pytest.mark.parametrize("mode", ["staged", "download", "offline"])
@pytest.mark.asyncio
async def test_subprocess_read_scope_does_not_inherit_host_or_project(tmp_path, monkeypatch, mode):
    state, project = _orchestrator(tmp_path)
    stage = state.root / "scratch" / "selected"
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "declared.txt").write_text("declared")
    read_only = tmp_path / "wheelhouse" / "wheel"
    read_only.parent.mkdir()
    read_only.write_text("wheelhouse")
    hidden = [
        project / "original.csv", state.root / "private",
        tmp_path / "other-project" / "lab.txt", tmp_path / "home" / "preferences",
        read_only.parent / "other-wheel",
    ]
    for path in hidden:
        path.parent.mkdir(exist_ok=True)
        path.write_text("outside grant")
    link = stage / "outside"
    link.symlink_to(hidden[0])
    for name, value in {
        "HOST_LAB_CONTEXT": "host-only", "SSH_AUTH_SOCK": str(tmp_path / "agent.socket"),
        "PYTHONPATH": str(tmp_path / "home"), "HTTP_PROXY": "http://proxy.invalid",
        "PIP_INDEX_URL": "https://example.invalid", "HOME": str(tmp_path / "home"),
    }.items():
        monkeypatch.setenv(name, value)
    status, rc, out, err = await spawn_and_wait(
        sys.executable, "-c", _PARENT, _CHILD, str(read_only), *map(str, hidden),
        state=state, cwd=str(stage), writable_roots=[stage],
        readonly_roots=[project, state.root, read_only.parent],
        sandbox_environment={"APPROVED_VALUE": "granted"},
        sandbox_read_grants=[read_only], sandbox_staged_workspace=mode == "staged",
        sandbox_restricted_reads=mode == "offline", network_access=mode == "download", timeout=30,
    )
    assert (status, rc) == ("done", 0), (status, rc, out, err)
    homes = [Path(p) for p in out.decode().splitlines()]
    assert len(homes) == 2 and homes[0] == homes[1]
    assert not homes[0].exists()
    assert (stage / "computed.txt").read_text() == "result"
    assert read_only.read_text() == "wheelhouse"
    assert all(path.read_text() == "outside grant" for path in hidden)


def _command(tmp_path, **options):
    stage = tmp_path / "stage"
    stage.mkdir()
    grant = tmp_path / "grant"
    grant.write_text("ok")
    return isolation.CommandSpec(
        argv=("true",), cwd=str(stage), writable_roots=(stage,),
        readonly_roots=(tmp_path,), read_grants=(grant,), **options)


@pytest.mark.parametrize("options", [
    {"staged_workspace": True}, {"network_access": True}, {"restricted_reads": True},
])
def test_unsupported_backend_refuses_only_the_narrow_operation(tmp_path, options):
    spec = _command(tmp_path, **options)
    assert spec.restrict_reads and not spec.persistent_cache
    with pytest.raises(isolation.IsolationContractError, match="restrict file reads"):
        win32.Win32Backend().prepare(spec, state=None)
    unavailable = linux.LinuxBackend()
    unavailable._probed = True
    with pytest.raises(isolation.IsolationContractError, match="read boundary"):
        unavailable.prepare(spec, state=None)


def test_landlock_restricts_reads_without_granting_write_exclusions(tmp_path):
    spec = _command(tmp_path, restricted_reads=True)
    backend = linux.LinuxBackend()
    backend._probed = backend._landlock = True
    event = isolation.enforcement_record(backend).as_event()
    assert event["restricted_read_mechanism"] == "landlock"
    assert "read_boundary" not in event["enforced"]
    launch = backend.prepare(spec, state=None)
    try:
        rules = json.loads(launch.argv[launch.argv.index("--") - 1])
        assert str(tmp_path / "stage") in rules["read"]
        assert str(tmp_path / "grant") in rules["read"]
        assert str(tmp_path / "grant") not in rules["write"]
        assert str(tmp_path) not in rules["read"]
    finally:
        launch.cleanup()


def test_bwrap_mounts_only_selected_paths(tmp_path):
    spec = _command(tmp_path, staged_workspace=True)
    backend = linux.LinuxBackend()
    backend._probed = True
    backend._bwrap = "bwrap"
    assert isolation.enforcement_record(backend).as_event()["restricted_read_mechanism"] == "bwrap"
    launch = backend.prepare(spec, state=None)
    try:
        args = launch.argv
        assert "--unshare-net" in args and "--unshare-pid" in args
        assert "/" not in args and str(tmp_path) not in args
        assert str(tmp_path / "stage") in args and str(tmp_path / "grant") in args
        assert args[args.index(str(tmp_path / "grant")) - 1] == "--ro-bind"
    finally:
        launch.cleanup()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX read isolation")
@pytest.mark.asyncio
async def test_only_download_has_network_to_a_host_listener(tmp_path):
    """Exercise an actual loopback connection without contacting an external service."""
    import socket

    state, _ = _orchestrator(tmp_path)
    stage = tmp_path / "download"
    stage.mkdir()
    script = """
import socket, sys
try:
    with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=2) as conn:
        conn.sendall(b"download")
except OSError:
    print("denied")
else:
    print("connected")
"""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        listener.settimeout(2)
        for network in (True, False):
            status, rc, out, err = await spawn_and_wait(
                sys.executable, "-I", "-c", script, str(listener.getsockname()[1]),
                state=state, cwd=str(stage), writable_roots=[stage], timeout=10,
                network_access=network, sandbox_restricted_reads=True,
            )
            assert (status, rc) == ("done", 0), (status, rc, out, err)
            assert out.strip() == (b"connected" if network else b"denied")
            if network:
                with listener.accept()[0] as peer:
                    assert peer.recv(8) == b"download"


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX read isolation")
@pytest.mark.asyncio
async def test_ordinary_offline_command_keeps_its_local_runtime(tmp_path):
    state, project = _orchestrator(tmp_path)
    fixture = project / "table.csv"
    fixture.write_text("sample")
    status, rc, out, err = await spawn_and_wait(
        sys.executable, "-c", "import pathlib,sys; print(pathlib.Path(sys.argv[1]).read_text())",
        str(fixture), state=state, cwd=str(project), writable_roots=[], timeout=10,
        readonly_roots=[project], sandbox_ephemeral=True,
    )
    assert (status, rc) == ("done", 0), (status, rc, out, err)
    assert out.strip() == b"sample"


def test_wsl_handoff_separates_grants_from_exclusions(tmp_path, monkeypatch):
    from test_execution_targets import _ready_backend

    backend = _ready_backend(monkeypatch, tmp_path)
    spec = isolation.CommandSpec(
        argv=("make",), cwd=r"C:\run\stage", writable_roots=(Path(r"C:\run\stage"),),
        readonly_roots=(Path(r"C:\project"),), restricted_reads=True,
        read_grants=(Path(r"C:\pool\wheel"),))
    with pytest.raises(isolation.IsolationContractError, match="restricted read"):
        backend.prepare(spec, state=None)
    backend._report["restricted_read_mechanism"] = "bwrap"
    translate = backend.to_linux
    monkeypatch.setattr(backend, "to_linux", lambda p: "/tmp/handoff" if str(p).startswith("/") else translate(p))
    launch = backend.prepare(spec, state=None)
    try:
        handed = json.loads((launch.scratch_dir / "spec.json").read_text())
        assert handed["restricted_reads"]
        assert handed["read_grants"] == ["/mnt/c/pool/wheel"]
        assert handed["readonly"] == ["/mnt/c/project"]
    finally:
        launch.cleanup()


@pytest.mark.skipif(sys.platform != "linux", reason="WSL Linux entry")
def test_wsl_entry_honors_explicit_grants_and_never_mounts_unrelated_files(tmp_path):
    from test_wsl_entry_on_linux import _entry, _spec

    allowed, forbidden = (tmp_path / name for name in ("input.csv", "unrelated"))
    allowed.write_text("authorized\n")
    forbidden.write_text("hidden")
    script = 'set -eu; cat "$1" | sort | head -1 > checked; test ! -e "$2"'
    spec, _ = _spec(tmp_path, ["/bin/sh", "-c", script, "shell", str(allowed), str(forbidden)],
                    restricted_reads=True, read_grants=[str(allowed)], readonly=[str(tmp_path)])
    report = json.loads(_entry("probe").stdout.strip().splitlines()[-1])
    result = _entry("run", str(spec))
    if report["write_boundary"]:
        assert report["restricted_read_mechanism"] == "bwrap"
        assert result.returncode == 0, result
        assert (tmp_path / "work/checked").read_text() == "authorized\n"
    else:
        assert result.returncode == 126


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX process groups")
@pytest.mark.asyncio
async def test_restricted_timeout_does_not_leave_a_writer(tmp_path, monkeypatch):
    import asyncio
    import time
    from shared.lib.process_control import ProcessTree

    # A slow census of unrelated host processes must not extend the command's
    # write window. Reproduce a busy host without depending on actual load.
    discover = ProcessTree.discover
    delayed = False

    def slow_discovery(tree):
        nonlocal delayed
        if not delayed:
            delayed = True
            time.sleep(1.5)
        return discover(tree)

    monkeypatch.setattr(ProcessTree, "discover", slow_discovery)

    state, _ = _orchestrator(tmp_path)
    stage = tmp_path / "stage"
    stage.mkdir()
    status, _, _, err = await spawn_and_wait(
        "printf '%s\\n' ready | sort | head -1 > marker; "
        "(sleep 2; echo leaked > after-timeout) & wait",
        state=state, cwd=str(stage), shell=True, writable_roots=[stage],
        sandbox_staged_workspace=True, timeout=1)
    assert status == "timeout", (status, err)
    assert (stage / "marker").read_text().strip() == "ready"
    assert delayed
    await asyncio.sleep(1.25)
    assert not (stage / "after-timeout").exists()
