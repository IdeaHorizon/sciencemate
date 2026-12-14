"""Legacy tool names resolve identically and stay off the current model surface."""
from core.loader import load_harness
from core.tool_registry import _REGISTRY
import nodes.experiment.tools.contract_audit  # noqa: F401  registers legacy tools


def test_legacy_closure_names_remain_compatible_but_hidden():
    canonical, legacy = "supersede_closure_draft", "supersede_experiment_log"
    assert not {canonical, legacy}.intersection(load_harness("experiment").tools)
    assert _REGISTRY.executors[canonical] is _REGISTRY.executors[legacy]
    current, old = _REGISTRY.tools[canonical], _REGISTRY.tools[legacy]
    assert current.parameters_schema == old.parameters_schema
    assert current.risk_level == old.risk_level
    assert current.allowed_node_types == old.allowed_node_types
