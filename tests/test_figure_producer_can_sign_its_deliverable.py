"""Producer-owned freezing remains optional; ordinary file delivery needs no signature.

Retention keeps figure history. It does not make freeze a Session output or task
completion license. Explicit Artifact API publishing policies are independent.
"""
from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]


def _policy_entry(artifact_type: str) -> dict:
    import sys
    sys.path.insert(0, str(REPO))
    from shared.lib.artifact_policy import POLICY  # type: ignore
    return POLICY.get(artifact_type) or {}


def test_figure_history_retains_its_permanent_policy() -> None:
    """前提自检：前提变了这套测试就该删，而不是空转。"""
    entry = _policy_entry("figure")
    assert entry.get("retention") == "permanent", (
        f"figure 的 retention 变成 {entry.get('retention')!r} —— "
        "本测试的前提失效，请连同理由一起处理这条闸")


def test_the_producing_node_holds_the_pen() -> None:
    spec = yaml.safe_load(
        (REPO / "nodes" / "postprocess" / "harness.yaml").read_text(encoding="utf-8"))
    tools = [t if isinstance(t, str) else str(t) for t in (spec.get("tools") or [])]
    assert "render_figure" in tools, "postprocess 不再产出 figure？前提变了"
    assert "freeze_artifact" in tools, (
        "postprocess 产出 frozen-gated 的 figure 交付物，却没有 freeze_artifact ——\n"
        "orchestrator 代签会被 owner 闸正确拒绝，于是没有任何人能冻结它：\n"
        "交付物页面永远缺图（2026-09-01 实测死锁）。")


def test_ordinary_plot_delivery_does_not_require_a_figure_record_or_freeze(tmp_path):
    import asyncio
    from core.agent_loop import LoopResult
    from core.executor import finalize_run
    from core.loader import load_harness
    from core.project_workspace import working_directory
    from core.state import State
    state = State.new("postprocess", tmp_path / "runs")
    work = working_directory(state)
    (work / "plot.py").write_text("print('an authored plot script')\n")
    harness = load_harness("postprocess")
    assert harness.required_outputs_for({}) == []
    summary = asyncio.run(finalize_run(state, harness,
        LoopResult(final_text="The actual script is ready.", turns=1, tool_calls=[], messages=[]), llm=None))
    assert summary["status"] == "completed"
    assert summary["missing_required_outputs"] == []
    assert state.list_artifacts("figure", own_only=True) == []
