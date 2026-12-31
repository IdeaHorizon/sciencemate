"""Regression tests for #1476 across all 4 architectural layers:
A. WSL/LaTeX execution target contract & environment failure ownership
B. defusedxml lazy import + payload vendoring + self_update node import health probe
C. Writing figure provenance, full-path staging, .svg visual copy & scientific source roots
D. Orchestrator->Experiment refusal for manuscript/paper deliverables
"""
from __future__ import annotations

import asyncio
import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.isolation import IsolationContractError
from core.isolation.wsl import WslBackend
from core.state import State
from nodes.postprocess import svg_audit, text_metrics
from nodes.postprocess.contracts import VisualContractError
from nodes.writing.tools import w_dossier, w_figures
from scripts.package import payload_release
from shared.tools import builtin as builtin_tools
from shared.tools import run_node
from shared.tools.library import latex as latex_mod


def test_wsl_linux_argv_rejects_windows_host_executables():
    backend = WslBackend("Ubuntu")
    backend._mount_prefix = "/mnt/"
    with pytest.raises(IsolationContractError):
        backend._linux_argv(("C:\\miktex\\pdflatex.exe", "main.tex"))
    with pytest.raises(IsolationContractError):
        backend._linux_argv(("bibtex.exe", "main"))
    with pytest.raises(IsolationContractError):
        backend._linux_argv(("tool.bat",))
    assert backend._linux_argv(("/usr/bin/xelatex", "main.tex")) == ["/usr/bin/xelatex", "main.tex"]


def test_latex_launch_failure_includes_environment_blocker_and_recovery():
    fake_run = SimpleNamespace(
        status="spawn_failed",
        compiler="xelatex",
        binary="/usr/bin/xelatex",
        argv0="xelatex",
        commands=[["xelatex", "main.tex"]],
        returncode=127,
        stdout=b"",
        stderr=b"xelatex: not found",
        execution_target="wsl:Ubuntu",
        toolchain_missing=True,
        missing_compilers=("xelatex", "pdflatex"),
        spawn_error="FileNotFoundError: xelatex",
    )
    res = latex_mod._launch_failure(fake_run, "xelatex: not found", {"engine": "xelatex"})
    assert res["status"] == "error"
    assert res["blocker_owner"] == "environment"
    assert res["recovery"]
    assert res["execution_target"] == "wsl:Ubuntu"


def test_text_metrics_memo_keys_on_execution_target_spec(monkeypatch):
    text_metrics._MEMO.clear()
    seen_targets = []

    class _FakeTarget:
        def __init__(self, kind, spec_val):
            self.kind = kind
            self.spec = spec_val

    target_holder = [_FakeTarget("local", "local")]
    monkeypatch.setattr("core.execution_target.current", lambda: target_holder[0])
    monkeypatch.setattr(latex_mod, "no_tex_engine", lambda: False)
    monkeypatch.setattr(latex_mod, "_resolve_compiler", lambda: ("xelatex", "/usr/bin/xelatex"))

    def _fake_compile(work, timeout):
        seen_targets.append(target_holder[0].spec)
        log = b"AFSMW 0 42.0pt\nAFSMW 1 40.0pt\n"
        return SimpleNamespace(status="ok", returncode=0, stdout=log, stderr=b"")

    monkeypatch.setattr(text_metrics, "_compile_blocking", _fake_compile)
    res1, src1 = text_metrics.measure_with_tex([("Hello", 10.0)], "", escape=lambda s: s)
    assert res1 is not None and "cached" not in src1
    res1_cached, src1_cached = text_metrics.measure_with_tex([("Hello", 10.0)], "", escape=lambda s: s)
    assert res1_cached == res1 and "cached" in src1_cached
    target_holder[0] = _FakeTarget("wsl", "wsl:Ubuntu")
    res2, src2 = text_metrics.measure_with_tex([("Hello", 10.0)], "", escape=lambda s: s)
    assert res2 is not None and "cached" not in src2
    assert seen_targets == ["local", "wsl:Ubuntu"]
    text_metrics._MEMO.clear()


def test_svg_audit_lazy_imports_defusedxml_and_never_falls_back_to_unsafe_stdlib(monkeypatch):
    svg_text = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'
    real_import = builtins.__import__

    def _block_defusedxml(name, *args, **kwargs):
        if name == "defusedxml" or name.startswith("defusedxml."):
            raise ModuleNotFoundError("No module named 'defusedxml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "defusedxml", raising=False)
    monkeypatch.delitem(sys.modules, "defusedxml.ElementTree", raising=False)
    monkeypatch.setattr(builtins, "__import__", _block_defusedxml)

    with pytest.raises(VisualContractError, match="defusedxml"):
        svg_audit.parse_svg(svg_text)


def test_payload_release_vendors_defusedxml(tmp_path: Path):
    assert "defusedxml" in payload_release.HARNESS_VENDORED
    staged_harness = tmp_path / "harness"
    staged_harness.mkdir()
    vendored = payload_release.vendor_pure_python_deps(staged_harness)
    assert "defusedxml" in vendored
    assert (staged_harness / "_vendor" / "defusedxml").is_dir()


def test_w_dossier_classifies_figure_provenance(tmp_path: Path):
    wt = tmp_path / "wt"
    (wt / "figures").mkdir(parents=True)
    (wt / "sources").mkdir(parents=True)
    (wt / "experiments").mkdir(parents=True)
    (wt / "paper" / "manuscript" / "figures").mkdir(parents=True)

    for p in (
        wt / "figures" / "fig1.png",
        wt / "sources" / "raw.png",
        wt / "experiments" / "diag.png",
        wt / "paper" / "manuscript" / "figures" / "local.png",
    ):
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    state = State(run_id="w-1", node_type="writing", root=tmp_path / "run", project_worktree=wt)
    # Diagnostic figures in experiments/ become dossier candidates when opened/cited as evidence.
    state.hook_state["writing_evidence_paths"] = ["experiments/diag.png"]
    dossier = w_dossier.build_dossier(state, force=True)
    by_path = {f["path"]: f for f in dossier.get("figures", [])}
    assert by_path["sources/raw.png"]["provenance_kind"] == "source_upload"
    assert by_path["experiments/diag.png"]["provenance_kind"] == "experiment_diagnostic"
    assert by_path["paper/manuscript/figures/local.png"]["provenance_kind"] == "author_local"
    assert by_path["figures/fig1.png"]["provenance_kind"] == "postprocess_unverified"


def test_w_figures_allows_scientific_roots_and_rejects_paper_and_traversal(tmp_path: Path):
    wt = tmp_path / "wt"
    (wt / "experiments").mkdir(parents=True)
    (wt / "paper").mkdir(parents=True)
    (wt / "experiments" / "results.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (wt / "paper" / "dossier.json").write_text("{}", encoding="utf-8")

    state = SimpleNamespace(root=tmp_path, project_worktree=wt, hook_state={})
    sources, context = w_figures._figure_sources(state, ["experiments/results.csv"], dossier={"docs": []})
    assert sources == []
    assert len(context) == 1
    assert context[0]["source_path"] == "experiments/results.csv"

    with pytest.raises(ValueError):
        w_figures._figure_sources(state, ["paper/dossier.json"], dossier={"docs": []})
    with pytest.raises(ValueError):
        w_figures._figure_sources(state, ["../escape.csv"], dossier={"docs": []})


def test_builtin_read_media_text_gives_visual_guidance_for_images(tmp_path: Path):
    state = State(run_id="w-1", node_type="writing", root=tmp_path)
    img = tmp_path / "plot.png"
    raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
    img.write_bytes(raw)
    res = builtin_tools._read_media_text(state, img, raw, offset=0, limit=100, max_chars=4000)
    assert res["status"] == "error"
    assert "inspect_visual_source" in res.get("note", "")


def test_run_node_rejects_experiment_manuscript_deliverable(tmp_path: Path):
    from core import callee_policy

    state = State(run_id="orch-1", node_type="_orchestrator", root=tmp_path)
    callee_policy.bind(
        state,
        SimpleNamespace(node_type="_orchestrator", version="1.0", callable_nodes=["experiment", "writing"]),
    )

    res_type = asyncio.run(
        run_node._run_node_tool(
            state,
            node_type="experiment",
            node_inputs={"research_question": "Compile the final paper PDF"},
            deliverable={"artifact_type": "manuscript", "path": "paper/manuscript.pdf"},
        )
    )
    assert res_type["status"] == "error"
    assert res_type.get("error_code") == "experiment_cannot_own_manuscript_deliverable", res_type

    res_path = asyncio.run(
        run_node._run_node_tool(
            state,
            node_type="experiment",
            node_inputs={"research_question": "Build paper pdf"},
            deliverable={"artifact_type": "report", "path": "paper/manuscript/main.pdf"},
        )
    )
    assert res_path["status"] == "error"
    assert res_path.get("error_code") == "experiment_cannot_own_manuscript_deliverable", res_path

    for inputs in ({"complete_manuscript": True}, {"writing_work": {
            "scope": "complete_manuscript", "requested_outputs": ["pdf"]}}):
        result = asyncio.run(run_node._run_node_tool(
            state, node_type="experiment", node_inputs=inputs))
        assert result["suggested_owner"] == "writing" and result["child_started"] is False
