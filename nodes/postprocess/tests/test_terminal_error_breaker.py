"""The node no longer contains a parallel error-string termination policy."""
from pathlib import Path
import yaml
from core.loop_hooks import get_loop_hook
from core.bootstrap import bootstrap


def test_postprocess_uses_runtime_completion_instead_of_error_string_circuit():
    bootstrap()
    harness = yaml.safe_load((Path(__file__).parents[1] / "harness.yaml").read_text())
    assert "postprocess_terminal_error_breaker" not in harness["loop_hooks"]
    assert get_loop_hook("postprocess_terminal_error_breaker") is None
