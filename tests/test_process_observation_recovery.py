"""Cross-platform child observation and same-host recovery of completed scopes."""
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from shared.lib import process_control as pc
from shared.lib.cancellable_subprocess import _settle_tree


def sample_tree(monkeypatch, platform, children):
    monkeypatch.setattr(pc, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(pc, "alive", lambda pid: True)
    monkeypatch.setattr(pc, "identity_matches", lambda *args: True)
    monkeypatch.setattr(pc, "birth_identity", lambda pid: str(pid))
    monkeypatch.setattr(pc.psutil, "Process", lambda pid: SimpleNamespace(children=children))
    tree = pc.ProcessTree(100)
    tree.sample()
    return tree


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_native_observer_does_not_need_procfs(monkeypatch, platform):
    monkeypatch.setattr(pc, "_readable_children_map", lambda *_: pytest.fail("unexpected proc scan"))
    tree = sample_tree(monkeypatch, platform, lambda recursive: [SimpleNamespace(pid=101)])
    assert set(tree.identities) == {100, 101}
    assert not tree.errors


@pytest.mark.parametrize("protected", [999, 100])
def test_linux_fallback_tolerates_only_unrelated_protected_entries(monkeypatch, protected):
    def stat(path, mode):
        pid = int(path.split("/")[2])
        if pid == protected:
            raise PermissionError
        return io.BytesIO(f"{pid} (task ) name) S {pid - 1} 0".encode())

    monkeypatch.setattr(pc, "open", stat, raising=False)
    monkeypatch.setattr(pc, "os", SimpleNamespace(listdir=lambda _: ["100", "101", "102", "999"]))
    tree = sample_tree(monkeypatch, "linux", Mock(side_effect=PermissionError))
    if protected == 100:
        assert tree.errors == ["descendants_unreadable:proc_scan"]
    else:
        assert not tree.errors
        assert set(tree.identities) == {100, 101, 102}


def test_non_linux_permission_failure_remains_unknown(monkeypatch):
    monkeypatch.setattr(pc, "_readable_children_map", lambda *_: pytest.fail("unexpected proc scan"))
    tree = sample_tree(monkeypatch, "darwin", Mock(side_effect=PermissionError))
    assert tree.errors == ["descendants_unreadable:100:PermissionError"]


@pytest.mark.asyncio
async def test_only_acknowledged_same_boot_cgroup_observation_can_recover(monkeypatch):
    host = {"hostname": "local", "boot_time": 12}
    monkeypatch.setattr(pc, "local_process_host", lambda: host)
    monkeypatch.setattr(pc, "birth_identity", lambda pid: "identity")
    monkeypatch.setattr(pc.ProcessTree, "discover", lambda self: None)
    monkeypatch.setattr(pc.ProcessTree, "remaining", lambda self: ([], []))
    tree = pc.ProcessTree(100, "a" * 32)
    tree.owns_group = lambda: False
    tree.settle = Mock(side_effect=PermissionError)
    launch = SimpleNamespace(stop_argv=["stop"], unit="test.scope", terminate=Mock(return_value=True),
                             cleanup=Mock(return_value=True))
    proc = SimpleNamespace(pid=100, wait=AsyncMock(return_value=0))
    state = SimpleNamespace(run_id="test", append_transcript=Mock(), hook_state={})
    report = await _settle_tree(state, proc, tree, None, launch, Mock(), backend_name="linux",
                                marker="a" * 32, payload_status="done", payload_returncode=0)
    assert report["cleanup_confirmed"] and report["scope"]["host"] == host
    assert report["scope"]["stop_confirmed"] is True
    launch.terminate.assert_called_once()
    launch.cleanup.assert_called_once()
    retry = dict(report, cleanup_confirmed=False, errors=report["prior_observation_errors"])
    for changed in ({"host": None}, {"host": {**host, "hostname": "remote"}},
                    {"host": {**host, "boot_time": 13}}, {"stop_confirmed": False},
                    {"kind": "job"}, {"unit": ""}):
        assert not pc.observe_previous_exit(dict(retry, scope={**report["scope"], **changed}))
    assert not pc.observe_previous_exit(dict(retry, errors=["backend_scope_stop_unconfirmed"]))
    monkeypatch.setattr(pc.ProcessTree, "remaining", lambda self: ([100], []))
    assert not pc.observe_previous_exit(retry)
