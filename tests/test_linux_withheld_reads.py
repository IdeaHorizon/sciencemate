"""Read-only review commands may recompute data while prior feedback is sealed."""
import subprocess
import sys

import pytest

from core.isolation import CommandSpec, IsolationContractError
from core.isolation import _landlock_exec as landlock
from core.isolation.linux import LinuxBackend

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths")


@pytest.fixture
def project(tmp_path):
    root = tmp_path.resolve()
    paper = root / "paper"
    paper.mkdir()
    (paper / "data").write_text("input")
    (paper / "reply").write_text("sealed")
    (root / "alias").symlink_to(paper / "reply")
    return root


def _command(project, *, locked=True):
    return CommandSpec(
        argv=("/bin/sh", "-c", 'cat paper/data && for f in paper/reply alias; do cat "$f" 2>/dev/null || :; done'),
        cwd=str(project), writable_roots=(), readonly_roots=(project,), ephemeral=True,
        withheld_files=(project / "paper/reply",) if locked else (),
    )


def test_landlock_grants_siblings_without_granting_a_parent_or_alias(project):
    hidden = project / "paper/reply"
    rules = dict(landlock._filesystem_rules([], landlock.READ_FILE, (str(hidden),)))
    assert rules[str(project / "paper/data")] == landlock.READ_FILE
    assert str(project / "alias") not in rules
    assert all(str(p) not in rules for p in [hidden, *hidden.parents])
    assert "/dev" not in rules


def test_prepare_requires_enforcement_and_propagates_the_file(project, monkeypatch):
    backend = LinuxBackend()
    backend._probed = True
    command = _command(project)
    with pytest.raises(IsolationContractError, match="Withholding files"):
        backend.prepare(command, state=None)
    backend._landlock = True
    launch = backend.prepare(command, state=None)
    try:
        args = launch.argv
        def capture(roots, *, network, withheld_files):
            assert not network
            assert withheld_files == (str(project / "paper/reply"),)
            raise RuntimeError("reached kernel boundary")

        monkeypatch.setattr(landlock, "restrict_writes_to", capture)
        with pytest.raises(RuntimeError, match="reached kernel boundary"):
            landlock.main(args[args.index("--network") - 1:])
    finally:
        launch.cleanup()
    backend._bwrap = "bwrap"
    launch = backend.prepare(command, state=None)
    try:
        args = launch.argv
        mask = args.index("/dev/null")
        assert args[mask - 1:mask + 2] == ["--ro-bind", "/dev/null", str(project / "paper/reply")]
        assert args.index(str(project)) < mask
    finally:
        launch.cleanup()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires a Linux kernel")
@pytest.mark.parametrize("mechanism", ["landlock", "bwrap"])
def test_real_process_hides_only_withheld_bytes_until_unlocked(project, mechanism):
    backend = LinuxBackend()
    backend.capabilities()
    if not getattr(backend, "_" + mechanism):
        pytest.skip(f"{mechanism} unavailable")
    if mechanism == "landlock":
        backend._bwrap = None
    backend._systemd = None
    for locked, expected in [(True, b"input"), (False, b"inputsealedsealed")]:
        launch = backend.prepare(_command(project, locked=locked), state=None)
        try:
            result = subprocess.run(launch.argv, cwd=launch.cwd, env=launch.env,
                                    capture_output=True, timeout=15)
            assert (result.returncode, result.stdout) == (0, expected), result.stderr
        finally:
            launch.cleanup()


def test_restricted_read_grant_does_not_unseal_feedback(project):
    """An explicit grant for a directory still excludes the sealed review."""
    from dataclasses import replace
    import json

    paper = project / "paper"
    hidden = paper / "reply"
    command = replace(_command(project), read_grants=(paper,))
    backend = LinuxBackend()
    backend._probed = backend._landlock = True
    launch = backend.prepare(command, state=None)
    try:
        argv = launch.argv
        grants = json.loads(argv[argv.index("--") - 1])
        withheld = json.loads(argv[argv.index("--withhold") + 1])
        assert withheld == [str(hidden)] and str(paper) in grants["read"]
        access = landlock.READ_FILE | landlock.READ_DIR | landlock.WRITE_FILE | landlock.IOCTL_DEV
        rules = dict(landlock._filesystem_rules(grants["write"], access, withheld, grants["read"]))
        assert str(hidden) not in rules and str(project / "alias") not in rules
        assert not any(str(p) in rules for p in hidden.parents)
        assert rules[str(paper / "data")] & landlock.READ_FILE
        assert not rules[str(paper / "data")] & (landlock.WRITE_FILE | landlock.IOCTL_DEV)
    finally:
        launch.cleanup()

    backend._bwrap = "bwrap"
    launch = backend.prepare(command, state=None)
    try:
        argv = launch.argv
        assert "/" not in argv and "--dev-bind" not in argv
        assert argv.index(str(paper)) < argv.index(str(hidden))
        idx = argv.index(str(hidden))
        assert list(argv[idx-2:idx]) == ["--ro-bind", "/dev/null"]
    finally:
        launch.cleanup()


def test_only_enumerated_siblings_may_disappear_before_open(project, monkeypatch):
    import os

    # On non-Linux POSIX hosts read the synthetic files instead of using O_PATH.
    monkeypatch.setattr(os, "O_PATH", getattr(os, "O_PATH", os.O_RDONLY), raising=False)
    sibling = project / "transient"
    sibling.touch()
    data = project / "paper/data"
    sealed = project / "paper/reply"
    missing = project / "required"
    rules = list(landlock._rule_sources([str(missing)], landlock.READ_FILE,
                                        (str(sealed),), [str(project)]))
    flags = {path: optional for path, _, optional in rules}
    assert str(sealed) not in flags and str(project / "alias") not in flags
    assert not flags[str(missing)]
    assert flags[str(sibling)]
    sibling.unlink()
    assert landlock._open_rule(str(sibling), flags[str(sibling)]) is None
    fd = landlock._open_rule(str(data), flags[str(data)])
    os.close(fd)
    with pytest.raises(FileNotFoundError):
        landlock._open_rule(str(missing), flags[str(missing)])
    explicit = list(landlock._rule_sources([], landlock.READ_FILE, (), [str(missing)]))
    rights = landlock.READ_FILE | landlock.EXECUTE | landlock.READ_DIR
    assert explicit[0] == (str(missing), rights, False)
    with monkeypatch.context() as patch:
        def denied(*args):
            raise PermissionError
        patch.setattr(os, "open", denied)
        with pytest.raises(PermissionError):
            landlock._open_rule(str(data), True)
