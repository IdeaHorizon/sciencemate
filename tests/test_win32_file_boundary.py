"""An existing input below a writable directory must stay readable and immutable."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.isolation import CommandSpec, Invariant, IsolationContractError, _win32_exec, win32


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
def test_launch_holds_each_file_until_job_cleanup(tmp_path, monkeypatch, legacy, conflict):
    source = tmp_path / "a-labels.json"
    source.write_bytes(b"pinned")
    code = tmp_path / "z.py"
    code.write_text("pass")
    nested = tmp_path / "deps"
    nested.mkdir()
    actions = []

    def acquire(path, access, sharing, security, disposition, flags, template):
        assert (access, sharing, security, disposition) == (0x80000000, 1, None, 3)
        actions.append(("hold", path))
        if conflict and path == str(code):
            return _win32_exec.V(-1).value
        return path

    kernel = SimpleNamespace(
        CreateFileW=acquire, CloseHandle=lambda h: actions.append(("close", h)))
    monkeypatch.setattr(_win32_exec, "_win32", lambda: (kernel, None))
    monkeypatch.setattr(_win32_exec.ctypes, "get_last_error", lambda: 32, raising=False)
    monkeypatch.setattr(_win32_exec, "_permission_labels", lambda *args: nullcontext())
    monkeypatch.setattr(_win32_exec, "_make_job", lambda *args, **kwargs: "job")
    monkeypatch.setattr(_win32_exec, "_Integrity", lambda *args: SimpleNamespace(
        enforce=lambda p, directory, mode: actions.append(("L" if mode == "rw" else "M", p)),
        seen=0, changed=0))
    monkeypatch.setattr(_win32_exec, "_spawn_low_and_wait",
                        lambda *args, **kw: actions.append(("run", "payload")) or 7)
    readonly = [str(nested), str(source), str(code)]
    spec = {"writable": [str(tmp_path)], "readonly": readonly}
    if not legacy:
        spec.update(layers=[[str(tmp_path), "rw"], *[[p, "ro"] for p in readonly]],
                    readonly_files=[str(source), str(code)])
    if conflict:
        with pytest.raises(OSError, match="Cannot protect read-only input"):
            _win32_exec.run(spec, ["payload"])
        assert actions == [("hold", str(source)), ("hold", str(code)), ("close", str(source))]
    else:
        assert _win32_exec.run(spec, ["payload"]) == 7
        assert actions == [
            ("hold", str(source)), ("hold", str(code)), ("L", str(tmp_path)),
            ("M", str(nested)), ("run", "payload"), ("close", "job"),
            ("close", str(code)), ("close", str(source)),
        ]


def test_directory_only_probe_cannot_admit_a_file_job(tmp_path, monkeypatch):
    source = tmp_path / "labels.json"
    source.write_bytes(b"pinned")
    monkeypatch.setattr(win32, "sys", SimpleNamespace(platform="win32", executable="python"))
    probe = Mock(return_value=SimpleNamespace(
        stdout='{"write_boundary":true,"readonly_carveout":true}', stderr=""))
    monkeypatch.setattr(win32.subprocess, "run", probe)
    backend = win32.Win32Backend()
    assert Invariant.READONLY_CARVEOUT not in backend.capabilities()
    with pytest.raises(IsolationContractError, match="readonly_carveout"):
        backend.prepare(CommandSpec(argv=["python"], cwd=str(tmp_path),
                                    writable_roots=[tmp_path], readonly_roots=[source]), state=None)


def test_saved_spec_distinguishes_pre_existing_files_from_directories(tmp_path, monkeypatch):
    source = tmp_path / "labels.json"
    source.write_bytes(b"pinned")
    deps = tmp_path / "deps"
    deps.mkdir()
    backend = win32.Win32Backend()
    monkeypatch.setattr(backend, "capabilities", lambda: {Invariant.READONLY_CARVEOUT})
    launch = backend.prepare(
        CommandSpec(argv=["python"], cwd=str(tmp_path), writable_roots=[tmp_path],
                    readonly_roots=[source, deps]), state=None)
    try:
        spec = json.loads(launch.argv[launch.argv.index("run") + 1])
        assert spec["readonly_files"] == [str(source.resolve())]
        assert [str(deps.resolve()), "ro"] in spec["layers"]
    finally:
        launch.cleanup()
