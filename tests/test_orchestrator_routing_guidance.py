"""The shipped coordinator exposes scientific judgment, source access and actual tool bounds."""
from core.loader import load_harness
from core.context_engine import build_messages
from core.state import State


def test_existing_sources_are_usable_without_recreating_research():
    prompt = load_harness("_orchestrator").system_prompt
    assert "原始文件可直接读取" in prompt and "现有结果已经足够时直接使用" in prompt
    assert "ready_candidate" not in prompt


def test_dispatch_tracks_evidence_and_the_current_assignment():
    prompt = load_harness("_orchestrator").system_prompt
    for principle in ("本轮交付", "证据仍不足", "竞争解释", "独立挑战", "task_constraints"):
        assert principle in prompt


def test_prompt_describes_the_working_shell_capability(tmp_path):
    harness = load_harness("_orchestrator")
    state = State.new("_orchestrator", tmp_path / "runs")
    prompt = "\n".join(m.content or "" for m in build_messages(harness, state, {}))
    assert "run_bash" in prompt
    assert "实际授权范围" in prompt
    assert harness.shell_probe_only
