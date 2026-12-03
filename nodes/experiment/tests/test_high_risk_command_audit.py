"""The loaded Experiment contract cannot reintroduce lexical post-hoc accusations."""
from core.bootstrap import bootstrap
from core.loader import load_harness
from core.loop_hooks import list_hooks


def test_normal_experiment_hooks_do_not_infer_unauthorized_execution_from_code_text():
    bootstrap()
    harness = load_harness("experiment")
    hooks = list_hooks(harness.loop_hooks)
    assert all(hook.name != "high_risk_command_audit" for hook in hooks)
    assert "命令词语另行审批" in " ".join(harness.rules)
