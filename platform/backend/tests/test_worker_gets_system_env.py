"""worker 是个 python.exe——Windows 上缺了 SYSTEMROOT 等系统变量就起不来（连
ws2_32 / 加密 DLL 都加载不了）。`_child_environment` 必须把它们放行。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import harness_sessions as hs


@pytest.fixture
def _stub_provider(monkeypatch):
    backend = SimpleNamespace(id="b", model="m", context_window_tokens=0)
    monkeypatch.setattr(hs, "reasoning_backend", lambda _rb: backend)
    monkeypatch.setattr(hs, "_provider_base_url", lambda _b: "http://127.0.0.1:1/v1")
    monkeypatch.setattr(hs, "resolved_api_key", lambda _b: "key")
    monkeypatch.setattr(hs, "role_delivery_payload", lambda _rb: "payload")
    return backend


def test_windows_system_vars_reach_the_worker(monkeypatch, _stub_provider):
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT")
    env = hs._child_environment(Path("/harness/root"), {"reasoning": object()})
    assert env["SYSTEMROOT"] == r"C:\Windows"
    assert env["COMSPEC"] == r"C:\Windows\System32\cmd.exe"
    assert env["PATHEXT"] == ".COM;.EXE;.BAT"


def test_the_worker_inherits_the_published_data_root(monkeypatch, _stub_provider):
    """worker 用 core.paths 读 HARNESS_FRAMEWORK_HOME 当数据根；后端 publish 把它写进
    os.environ。不透传的话 worker 退回自己的默认根 → 两边分叉（Windows 上尤其致命）。"""
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", r"C:\Users\u\AppData\Local\afs")
    env = hs._child_environment(Path("/harness/root"), {"reasoning": object()})
    assert env["HARNESS_FRAMEWORK_HOME"] == r"C:\Users\u\AppData\Local\afs"


def test_credentials_still_do_not_leak_through(monkeypatch, _stub_provider):
    # 放行的是系统变量，凭据仍走 HARNESS_MODEL_ROLES 一条通道，不透传随机 env。
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "should-not-pass")
    env = hs._child_environment(Path("/harness/root"), {"reasoning": object()})
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "SYSTEMROOT" in env


def test_resource_bridge_uses_the_workers_selected_harness(monkeypatch, _stub_provider, tmp_path):
    monkeypatch.setenv("HARNESS_ROOT", str(tmp_path / "old-bundle"))
    root = tmp_path / "payload" / "harness"
    env = hs._child_environment(root, {"reasoning": object()})
    assert env["HARNESS_ROOT"] == str(root)


def test_model_concurrency_reaches_the_worker_and_other_harness_processes(
    monkeypatch, _stub_provider, tmp_path,
):
    monkeypatch.setenv("HARNESS_LLM_MAX_CONCURRENT", "3")
    env = hs._child_environment(tmp_path, {"reasoning": object()})
    assert env["HARNESS_LLM_MAX_CONCURRENT"] == "3"
    assert hs.harness_subprocess_env(tmp_path)["HARNESS_LLM_MAX_CONCURRENT"] == "3"


def test_platform_file_configuration_flows_to_model_workers(monkeypatch, tmp_path):
    from app.config import Settings

    env_file = tmp_path / "platform.env"
    env_file.write_text("HARNESS_LLM_MAX_CONCURRENT=2\n", encoding="utf-8")
    monkeypatch.delenv("HARNESS_LLM_MAX_CONCURRENT", raising=False)
    configured = Settings(_env_file=env_file).harness_llm_max_concurrent
    monkeypatch.setattr(hs.settings, "harness_llm_max_concurrent", configured)
    assert hs.harness_subprocess_env(tmp_path)["HARNESS_LLM_MAX_CONCURRENT"] == "2"


@pytest.mark.parametrize("enabled,budget", [("0", 3000), ("1", 0), ("1", -1), ("1", 3000)])
def test_only_opted_in_session_workers_get_the_review_budget(
    monkeypatch, _stub_provider, tmp_path, enabled, budget,
):
    from app.config import Settings

    flag, limit = "HARNESS_LEARNING_REVIEW", "HARNESS_LEARNING_TOKENS_PER_DAY"
    monkeypatch.delenv(flag, raising=False)
    monkeypatch.delenv(limit, raising=False)
    config = tmp_path / "platform.env"
    config.write_text(f"{flag}={enabled}\n{limit}={budget}\n", encoding="utf-8")
    monkeypatch.setattr(hs, "settings", Settings(_env_file=config))
    worker = hs._child_environment(tmp_path, {"reasoning": object()})
    other = hs.harness_subprocess_env(tmp_path)
    assert flag not in other and limit not in other
    if enabled == "1" and budget > 0:
        assert worker[flag] == enabled and worker[limit] == str(budget)
    else:
        assert flag not in worker and limit not in worker
