"""Transitions of native Windows write authority, including pre-existing Low objects."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.isolation import _win32_exec as launcher
from core.isolation._native import write_layers


def test_decode_mandatory_label_only_and_reject_unrecognized_policies():
    unlabeled = bytes.fromhex("0100008000000000000000000000000000000000")
    low = bytes.fromhex(
        "010010880000000000000000140000000000000002001c0001000000"
        "1113140001000000010100000000001000100000"
    )
    assert launcher._label(unlabeled) == (8192, 0)
    assert launcher._label(low) == (4096, 19)
    for raw in (low[:-1], low[:32] + b"\x03" + low[33:], b""):
        with pytest.raises(OSError, match="unsupported"):
            launcher._label(raw)


def test_walk_does_not_infer_descendant_permissions_from_parent(tmp_path):
    tree = tmp_path / "workspace"
    exposed = tree / "old" / "deep"
    grant = tree / "job"
    protected = grant / ".git" / "objects"
    for p in (exposed, protected):
        p.mkdir(parents=True)
    for p in (exposed, grant, protected):
        (p / "data").touch()
    held = grant / "source"
    held.touch()
    policy = {}
    access = SimpleNamespace(
        enforce=lambda name, directory, mode: policy.update({Path(name): mode})
    )
    rules = [(tree, "ro"), (grant, "rw"), (protected, "rw"), (held, "ro")]
    launcher._apply_layers(access, rules, {held})
    assert policy[exposed / "data"] == policy[exposed] == "ro"
    assert policy[protected / "data"] == "ro"
    assert policy[grant / "data"] == "rw" and held not in policy
    with pytest.raises(OSError, match="required"):
        launcher._apply_layers(access, [*rules, (tree / "missing", "rw")], {held})


native = pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows MIC")


def _launch(root, writable, source, *, wait=True):
    layers = write_layers(writable, [root], persistent_cache=False)
    spec = {
        "layers": [[str(path), mode] for path, mode in layers.ordered],
        "journal": str(root.parent / "permissions.jsonl"),
    }
    args = [
        sys.executable,
        "-I",
        "-B",
        launcher.__file__,
        "run",
        json.dumps(spec),
        "--",
        sys.executable,
        "-I",
        "-B",
        "-c",
        source,
    ]
    if not wait:
        return subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=45)


@native
def test_previous_writable_grandchild_is_revoked_but_can_be_granted_again(tmp_path):
    root = tmp_path / "run"
    previous = root / "outputs" / "experiment" / "runtime"
    previous.mkdir(parents=True)
    scratch = root / "scratch"
    scratch.mkdir()
    output = previous / "result.txt"
    create = f"open({str(output)!r}, 'wb').write(b'49\\r\\n')"
    producer = _launch(root, [previous], create)
    assert producer.returncode == 0, producer.stderr
    before = output.stat().st_mtime_ns
    verifier = _launch(
        root,
        [scratch],
        f"""
from pathlib import Path
source = Path({str(output)!r})
allowed = Path({str(scratch)!r}) / "scratch.txt"
allowed.write_bytes(b"scratch")
for op in (lambda: source.write_bytes(b"wrong"), lambda: source.open("wb").close(),
           source.unlink, lambda: allowed.replace(source), lambda: source.rename(allowed.with_suffix(".old"))):
    try:
        op()
    except PermissionError:
        continue
    raise AssertionError("unexpected write")
print("verified")
""",
    )
    assert verifier.returncode == 0 and b"verified" in verifier.stdout, verifier.stderr
    assert (scratch / "scratch.txt").read_bytes() == b"scratch"
    assert output.read_bytes() == b"49\r\n" and output.stat().st_mtime_ns == before
    assert _launch(root, [previous], create.replace("49", "51")).returncode == 0
    assert output.read_bytes() == b"51\r\n"


@native
def test_native_rechecks_after_label_edit_move_and_replacement(tmp_path):
    root = tmp_path / "project"
    archive = root / "archive"
    nested = archive / "nested"
    nested.mkdir(parents=True)
    file = nested / "output"
    file.write_bytes(b"ok")
    scratch = root / "scratch"
    scratch.mkdir()
    attack = f"open({str(file)!r}, 'wb').write(b'changed')"

    def denied():
        result = _launch(root, [scratch], attack)
        assert result.returncode == 1 and b"PermissionError" in result.stderr, result.stderr
        assert file.read_bytes() == b"ok"
        rows = [json.loads(s) for s in (tmp_path / "permissions.jsonl").read_text().splitlines()]
        return [r for r in rows if r["op"] == "integrity_preflight"][-1]

    assert denied()["changed"] == 1
    assert not denied()["changed"]
    subprocess.run(
        ["icacls", str(file), "/setintegritylevel", "L"], check=True, capture_output=True
    )
    assert denied()["changed"]
    for target in (nested, archive):
        denied()
        target.rename(tmp_path / ("old-" + target.name))
        nested.mkdir(parents=True)
        file.write_bytes(b"ok")
        subprocess.run(
            ["icacls", str(nested), "/setintegritylevel", "(OI)(CI)L"],
            check=True,
            capture_output=True,
        )
        assert denied()["changed"]


@native
def test_setup_error_never_starts_payload_and_interrupted_grants_are_rechecked(tmp_path):
    root = tmp_path / "projects"
    writable = root / "task"
    writable.mkdir(parents=True)
    output = writable / "output"
    output.touch()
    alias = tmp_path / "outside"
    os.link(output, alias)
    payload = f"open({str(output)!r}, 'wb').write(b'wrong');print('started')"
    result = _launch(root, [writable], payload)
    assert result.returncode == 127 and b"win32_setup_failed" in result.stderr
    assert not result.stdout and not output.read_bytes() and not alias.read_bytes()
    alias.unlink()
    # Previous preparation stopped after making the directory writable.
    result = _launch(root, [], payload)
    assert result.returncode == 1 and b"PermissionError" in result.stderr
    assert not output.read_bytes()


@native
def test_killed_setup_cannot_publish_a_partial_check(tmp_path):
    root = tmp_path / "root"
    work = root / "results"
    work.mkdir(parents=True)
    for i in range(800):
        (work / str(i)).touch()
    marker = work / "started"
    proc = _launch(root, [work], f"open({str(marker)!r},'w').close()", wait=False)
    journal = tmp_path / "permissions.jsonl"
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            if journal.exists() and "setintegritylevel" in journal.read_text():
                break
            time.sleep(0.002)
        assert proc.poll() is None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)
    assert not marker.exists()
    assert (
        "setintegritylevel" in journal.read_text() and "payload_started" not in journal.read_text()
    )
    result = _launch(root, [], f"open({str(marker)!r},'w').close()")
    assert result.returncode == 1 and b"PermissionError" in result.stderr
    assert not marker.exists()


@native
@pytest.mark.parametrize("overlap", [True, False])
def test_wait_is_distinguishable_from_payload_time(tmp_path, overlap):
    root = tmp_path / "root"
    other = root if overlap else tmp_path / "other"
    root.mkdir()
    other.mkdir(exist_ok=True)
    marker = root / "started"
    first = _launch(
        root, [root], f"import time;open({str(marker)!r},'w').close();time.sleep(1.5)", wait=False
    )
    try:
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists()
        result = _launch(other, [], "print('second')")
        assert result.returncode == 0 and b"second" in result.stdout
    finally:
        first.communicate(timeout=10)
    assert first.returncode == 0
    events = [
        json.loads(line) for line in (tmp_path / "permissions.jsonl").read_text().splitlines()
    ]
    checks = [e for e in events if e["op"] == "integrity_preflight"]
    assert len(checks) == 2 and checks[1]["wait_seconds"] > 0
    assert sum(e["op"] == "payload_started" for e in events) == 2
    assert sum(e["op"] == "payload_exited" for e in events) == 2


@native
def test_out_of_tree_hard_link_cannot_hide_a_changed_label(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "input"
    alias = tmp_path / "alias"
    path.write_bytes(b"original")
    attack = f"open({str(path)!r},'wb').write(b'changed')"
    assert _launch(root, [], attack).returncode == 1
    os.link(path, alias)
    subprocess.run(
        ["icacls", str(alias), "/setintegritylevel", "L"], check=True, capture_output=True
    )
    denied = _launch(root, [], attack)
    assert denied.returncode == 127 and b"win32_setup_failed" in denied.stderr
    assert path.read_bytes() == alias.read_bytes() == b"original"
    alias.unlink()
    assert _launch(root, [], attack).returncode == 1
    assert path.read_bytes() == b"original"


def test_large_preflight_reads_every_child_and_orders_writes(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    for i in range(1100):
        (root / str(i)).touch()
    seen = []
    access = SimpleNamespace(
        read_batch=lambda chunk: [(str(path), 0) for path, _, _ in chunk],
        enforce=lambda path, directory, mode, observed: seen.append((path, observed[0], mode)),
    )
    launcher._apply_layers(access, [(root, "ro")], set())
    assert len(seen) == len({p for p, _, _ in seen}) == 1101
    assert all(path == checked and mode == "ro" for path, checked, mode in seen)


@native
def test_workspace_snapshot_history_survives_permission_transitions(tmp_path):
    from core.project_workspace import _git, _workspace_tree

    root = tmp_path / "repo"
    work = root / "experiments"
    work.mkdir(parents=True)
    _git(root, "init", "--quiet")
    state = SimpleNamespace(root=tmp_path / "run")
    for i in range(256):
        (work / str(i)).write_bytes(str(i).encode())
    before = _workspace_tree(state, root, "experiments")
    marker = root / ".git" / "HEAD"
    original = marker.read_bytes()
    code = f"""
from pathlib import Path
Path({str(work / "0")!r}).write_bytes(b'revised')
try:
    Path({str(marker)!r}).write_bytes(b'bad')
except PermissionError:
    print('protected')
"""
    for _ in range(2):
        result = _launch(root, [work], code)
        assert result.returncode == 0 and b"protected" in result.stdout, result.stderr
    after = _workspace_tree(state, root, "experiments")
    assert before != after
    assert _git(root, "show", f"{before}:experiments/0") == "0"
    assert _git(root, "show", f"{after}:experiments/0") == "revised"
    assert _git(root, "diff", "--name-only", before, after).strip() == "experiments/0"
    assert marker.read_bytes() == original


@pytest.mark.parametrize("failure", ["GetFileSecurityW", "CreateFileW", "SetFileSecurityW", None])
def test_access_denial_keeps_the_failed_object_and_never_runs_payload(
    tmp_path, monkeypatch, failure,
):
    """Use the real rules, checks and journal. Substitute only Windows API calls."""
    from contextlib import nullcontext
    from unittest.mock import Mock

    kernel, security = Mock(), Mock()
    work = tmp_path / "latex_build"
    work.mkdir()
    journal = tmp_path / "permissions.jsonl"
    medium = bytes.fromhex("0100008000000000000000000000000000000000")
    low = bytes.fromhex(
        "010010880000000000000000140000000000000002001c0001000000"
        "1103140001000000010100000000001000100000"
    )

    def read(path, label, buffer, _, size):
        assert path == str(work) and label == 0x10
        raw = low if security.SetFileSecurityW.called else medium
        buffer[:len(raw)] = raw
        size.value = len(raw)
        return failure != "GetFileSecurityW"

    security.GetFileSecurityW.side_effect = read
    kernel.CreateFileW.return_value = launcher.V(-1).value if failure == "CreateFileW" else 42
    security.SetFileSecurityW.return_value = failure != "SetFileSecurityW"
    monkeypatch.setattr(launcher._Integrity, "descriptor", lambda *args: b"label")
    monkeypatch.setattr(launcher, "_JOURNAL", None)
    monkeypatch.setattr(launcher, "_win32", lambda: (kernel, security))
    monkeypatch.setattr(launcher.ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(launcher.ctypes, "WinError", lambda _: PermissionError("拒绝访问"), raising=False)
    monkeypatch.setattr(launcher, "_permission_labels", lambda *args: nullcontext())
    monkeypatch.setattr(launcher, "_make_job", Mock(return_value=43))
    payload = Mock(return_value=0)
    monkeypatch.setattr(launcher, "_spawn_low_and_wait", payload)
    spec = {"layers": [[str(work), "rw"]], "journal": str(journal)}
    assert launcher.main(["launcher", "run", json.dumps(spec), "--", "latexmk"]) == (127 if failure else 0)
    rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    receipt = next(row for row in rows if row["op"] == "integrity_preflight")
    if failure:
        payload.assert_not_called()
        launcher._make_job.assert_not_called()
        assert receipt["failure"] == {"operation": failure, "path": str(work), "winerror": 5}
        assert receipt["changed"] == 0
        if failure == "SetFileSecurityW":
            kernel.CloseHandle.assert_called_once_with(42)
        else:
            security.SetFileSecurityW.assert_not_called()
    else:
        payload.assert_called_once()
        assert "failure" not in receipt and receipt["changed"] == 1
        assert security.GetFileSecurityW.call_count == 2
