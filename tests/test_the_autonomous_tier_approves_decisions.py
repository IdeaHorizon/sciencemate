"""审批档和高危类别授权分别下发。只有旧版全授权预设允许 bypass。"""
from __future__ import annotations

from types import SimpleNamespace

from core import pause_driver, session_driver
from shared.lib import dangerous_commands as dc


def _state(**hook):
    return SimpleNamespace(hook_state=dict(hook))


def _pause(kind: str):
    return SimpleNamespace(metadata={"type": kind})


def test_autonomous_with_no_preauthorised_classes_still_reviews_decisions():
    assert session_driver.apply_autonomy(
        _state(autonomy_mode="autonomous", authorized_risk_classes=[])
    ) is False
    assert pause_driver.uses_independent_review()
    assert dc.BYPASS_ENABLED is False, "自主档不许绕行高危确认"
    assert pause_driver._is_high_risk(_pause("highrisk_confirm")) is True
    assert pause_driver._is_high_risk(_pause("decision_package")) is False


def test_assisted_stops_at_every_card():
    session_driver.apply_autonomy(_state(autonomy_mode="assisted", authorized_risk_classes=[]))
    assert pause_driver.AUTO_APPROVE_ENABLED is False
    assert dc.BYPASS_ENABLED is False


def test_continuous_approves_everything():
    assert session_driver.apply_autonomy(
        _state(autonomy_mode="continuous", authorized_risk_classes=["*"])
    ) is True
    assert pause_driver.AUTO_APPROVE_ENABLED is True and dc.BYPASS_ENABLED is True


def test_without_an_explicit_declaration_the_class_list_still_tells_the_tier():
    """CLI 表的约定：空 = 协作，非空 = 自主，["*"] = 连续。"""
    assert session_driver.autonomy_mode(_state()) == "assisted"
    assert session_driver.autonomy_mode(_state(authorized_risk_classes=["shell_write"])) == "autonomous"
    assert session_driver.autonomy_mode(_state(authorized_risk_classes=["*"])) == "continuous"
    assert session_driver.autonomy_mode(_state(autonomy_mode="assisted", authorized_risk_classes=["x"])) == "assisted"


def test_the_worker_stores_the_declared_tier_and_applies_it():
    import platform_runtime

    session = platform_runtime.PlatformSession.__new__(platform_runtime.PlatformSession)
    session.state = SimpleNamespace(hook_state={}, append_transcript=lambda *a, **k: None)
    session._authorized_risk_classes = []
    session._autonomy_mode = None
    session.declare_authorization([], "autonomous")
    assert session.state.hook_state["autonomy_mode"] == "autonomous"
    assert session._autonomy_mode == "autonomous"
    assert pause_driver.AUTO_APPROVE_ENABLED is True
    session.declare_authorization([], "assisted")
    assert pause_driver.AUTO_APPROVE_ENABLED is False


def test_the_cli_declares_by_name_and_projects_the_classes():
    import chat

    state = SimpleNamespace(hook_state={})
    assert chat._set_autonomy_mode(state, "continuous") is True
    assert state.hook_state["autonomy_mode"] == "continuous"
    assert state.hook_state["authorized_risk_classes"] == ["*"]
    state.hook_state["authorized_risk_classes"].append("audit")
    assert chat._set_autonomy_mode(state, "unattended") is False
    assert pause_driver.unattended() and not dc.bypass_enabled()
    assert state.hook_state["authorized_risk_classes"] == ["audit"]
    assert chat._set_autonomy_mode(state, "autonomous") is False
    assert pause_driver.AUTO_APPROVE_ENABLED is True
    assert "独立审核" in chat._autonomy_label(state)
    assert pause_driver.uses_independent_review() and not pause_driver.unattended()
