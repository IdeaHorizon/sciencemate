"""Clean model child environments retain required Windows system variables.

Process and socket methods are governed by the real executor; no Python audit
hook substitutes for the physical capability boundary.
"""
from __future__ import annotations

from nodes.experiment.tools import safe_bash as sb
from shared.lib import platform_env


def test_the_whitelist_consumes_the_shared_windows_system_list():
    # 一处回答：模型 python 子进程的白名单必须包含那份 Windows 系统变量名单，不各写一份。
    assert platform_env.WINDOWS_SYSTEM_ENV <= sb._SAFE_PYTHON_CHILD_ENV


#: 用户会话总线：Core 造墙那一层（systemd-run --user）需要，模型代码不需要。
_SESSION_BUS_ENV = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


def test_model_children_never_get_the_user_session_bus(monkeypatch):
    """#849 节点侧：宿主 AF_UNIX 可达（#845）修好之前，总线地址不交给模型子进程。

    判据落在注入结果上，不落在名单上：即便 platform_env 以后把会话变量加进透传名单，
    模型子进程的 `env -i` 赋值里也不得出现它们。
    """
    for name in _SESSION_BUS_ENV:
        assert name not in sb._SAFE_PYTHON_CHILD_ENV
    monkeypatch.setattr(sb, "_system_env_passthrough", lambda: {
        "SYSTEMROOT": r"C:\Windows",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
    })
    command = sb._command_with_safe_child_env("python foo.py", {"PYTHONPATH": "/x"})
    assert "SYSTEMROOT=" in command
    for name in _SESSION_BUS_ENV:
        assert f"{name}=" not in command, command


def test_env_i_reinjects_windows_system_vars(monkeypatch):
    """`env -i` 起干净环境，Windows 系统变量要从 os.environ 补回来。"""
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    command = sb._command_with_safe_child_env("python foo.py", {"PYTHONPATH": "/x"})
    assert "SYSTEMROOT=C:\\Windows" in command
    assert "COMSPEC=" in command
    assert "PYTHONPATH=/x" in command
    # 仍然是 env -i /bin/bash 的契约，没被破坏。
    assert "env" in command and "-i" in command and "/bin/bash" in command


def test_env_i_is_a_noop_on_posix(monkeypatch):
    for name in platform_env.passthrough_names():
        monkeypatch.delenv(name, raising=False)
    command = sb._command_with_safe_child_env("python foo.py", {"PYTHONPATH": "/x"})
    assert "SYSTEMROOT" not in command


def test_caller_value_wins_over_the_system_default(monkeypatch):
    monkeypatch.setenv("TEMP", r"C:\Windows\Temp")
    command = sb._command_with_safe_child_env("python foo.py", {"TEMP": "/run/local/tmp", "PYTHONPATH": "/x"})
    assert "TEMP=/run/local/tmp" in command
    assert r"TEMP=C:\Windows\Temp" not in command
