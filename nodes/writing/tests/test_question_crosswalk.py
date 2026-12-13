"""Regression tests for #1459: question crosswalk, cross-table count drift, and review_reuse lineage."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from core import review_reuse
from core.state import State
from nodes.writing.tools.w_argument import argument_context, focus_problems
from nodes.writing.tools.w_question_crosswalk import audit_question_crosswalk


def test_cross_table_question_count_drift_flagged_even_when_totals_match():
    methods_tex = r"""
\begin{table}[t]
\caption{Study design per question}
\label{tab:methods}
\begin{tabular}{lrr}
\toprule
Question & n & Domain \\
\midrule
Q1 & 7 & A \\
Q2 & 8 & B \\
Q3 & 8 & C \\
Q4 & 8 & D \\
Q5 & 8 & E \\
\midrule
Total & 39 & All \\
\bottomrule
\end{tabular}
\end{table}
"""
    results_tex = r"""
\begin{table}[t]
\caption{Empirical outcomes per question}
\label{tab:results}
\begin{tabular}{lrr}
\toprule
Question & n & Pass \\
\midrule
Q1 & 9 & 8 \\
Q2 & 6 & 5 \\
Q3 & 8 & 7 \\
Q4 & 8 & 8 \\
Q5 & 8 & 6 \\
\midrule
Total & 39 & 34 \\
\bottomrule
\end{tabular}
\end{table}
"""
    rs = {
        "metadata": {
            "hypotheses": [
                {"id": "Q1", "count": 6},
                {"id": "Q2", "count": 9},
                {"id": "Q3", "count": 8},
                {"id": "Q4", "count": 8},
                {"id": "Q5", "count": 8},
            ]
        }
    }
    report = audit_question_crosswalk(
        SimpleNamespace(),
        brief={},
        outline={},
        tex_sources=[("sections/methods.tex", methods_tex), ("sections/results.tex", results_tex)],
        research_state=rs,
    )
    assert report["blocking"] is False
    kinds = [f["kind"] for f in report["findings"]]
    assert "cross_table_question_count_mismatch" in kinds
    assert "table_vs_research_state_count_mismatch" in kinds

    cross = next(f for f in report["findings"] if f["kind"] == "cross_table_question_count_mismatch")
    assert cross["same_total_masks_drift"] is True
    assert cross["mismatched_questions"]["Q1"] == {"table_a": 7, "table_b": 9}
    assert cross["mismatched_questions"]["Q2"] == {"table_a": 8, "table_b": 6}


def test_legal_split_merge_with_explicit_crosswalk_and_consistent_tables_passes_cleanly():
    tex = r"""
\begin{table}[t]
\caption{Methods}
\begin{tabular}{lr}
Question & n \\
Q1a & 4 \\
Q1b & 4 \\
Q2 & 12 \\
\end{tabular}
\end{table}
\begin{table}[t]
\caption{Results}
\begin{tabular}{lr}
Question & n \\
Q1a & 4 \\
Q1b & 4 \\
Q2 & 12 \\
\end{tabular}
\end{table}
"""
    outline = {
        "parts": [{"id": "methods"}, {"id": "results"}],
        "question_crosswalk": [
            {
                "paper_id": "Q1a",
                "source_ids": ["Q1"],
                "mapping": "split",
                "part": "results",
                "counting_basis": "First 4 linear regimes from upstream Q1 (n=8)",
            },
            {
                "paper_id": "Q1b",
                "source_ids": ["Q1"],
                "mapping": "split",
                "part": "results",
                "counting_basis": "Remaining 4 nonlinear regimes from upstream Q1 (n=8)",
            },
            {
                "paper_id": "Q2",
                "source_ids": ["Q2", "Q3"],
                "mapping": "merge",
                "part": "results",
                "counting_basis": "Merged upstream Q2 (n=6) and Q3 (n=6) into 12 combined runs",
            },
        ],
    }
    rs = {
        "metadata": {
            "hypotheses": [
                {"id": "Q1", "count": 8},
                {"id": "Q2", "count": 6},
                {"id": "Q3", "count": 6},
            ]
        }
    }
    assert focus_problems({"required_questions": []}, outline, set()) == []
    ctx = argument_context({}, outline)
    assert "question_crosswalk" in ctx

    report = audit_question_crosswalk(
        SimpleNamespace(),
        brief={"required_questions": [{"id": "Q1", "text": "q1"}, {"id": "Q2", "text": "q2"}, {"id": "Q3", "text": "q3"}]},
        outline=outline,
        tex_sources=[("sections/main.tex", tex)],
        research_state=rs,
    )
    assert report["findings"] == []


def test_focus_problems_flags_recycled_question_label_without_reason():
    outline = {
        "parts": [{"id": "results"}],
        "question_crosswalk": [
            {"paper_id": "Q1", "source_ids": ["Q2"], "mapping": "renumber", "part": "results"},
            {"paper_id": "Q2", "source_ids": ["Q1"], "mapping": "renumber", "part": "results"},
        ],
    }
    problems = focus_problems({}, outline, set())
    assert any("复用了其他上游问题编号" in p for p in problems)


def test_review_reuse_reopens_on_remapped_origin_question_ids(tmp_path: Path):
    spec = tmp_path / "review_spec.md"
    spec.write_text("# Analysis review spec\n", encoding="utf-8")
    proof = tmp_path / "proof.md"
    proof.write_text("Proof of Q1\n", encoding="utf-8")
    data = tmp_path / "data.csv"
    data.write_text("x\n1\n", encoding="utf-8")
    defs = tmp_path / "defs.md"
    defs.write_text("Defs\n", encoding="utf-8")
    crit = tmp_path / "criteria.md"
    crit.write_text("Criteria\n", encoding="utf-8")
    use = tmp_path / "use.md"
    use.write_text("Use\n", encoding="utf-8")

    from core.artifact_capabilities import _WRITE_CAPABILITY

    analysis_state = State(run_id="ana-1", node_type="analysis", root=tmp_path, project_worktree=tmp_path)
    rs = analysis_state.save_artifact(
        "research_state",
        "state_v1",
        "v1",
        metadata={
            "hypotheses": [
                {"id": "Q1", "statement": "Original question 1", "origin_question_ids": ["Q1"]},
                {"id": "Q2", "statement": "Original question 2", "origin_question_ids": ["Q2"]},
            ]
        },
        _write_capability=_WRITE_CAPABILITY,
    )
    state = State(run_id="rev-1", node_type="_reviewer", root=tmp_path, project_worktree=tmp_path)
    state.hook_state["_owner_review_spec_delivery"] = {
        "owner_spec_loaded": True,
        "owner_spec_path": str(spec),
        "owner_spec_sha256": hashlib.sha256(spec.read_bytes()).hexdigest(),
        "source_node_type": "analysis",
    }
    deps = [
        {"role": "proof", "path": "proof.md"},
        {"role": "data", "path": "data.csv"},
        {"role": "definitions", "path": "defs.md"},
        {"role": "criteria", "path": "criteria.md"},
        {"role": "use", "path": "use.md"},
    ]
    prior_snap = review_reuse.snapshot(state, rs["id"], "Q1", deps, "paper section 3")
    prior = {
        "question_id": "Q1",
        "previous_review": {"artifact_id": "rc-1", "version": 1},
        "status": "verified",
        "dependency_completeness": "complete",
        "finding": "Q1 verified",
        "intended_use": "paper section 3",
        "dependencies": deps,
        "snapshot": prior_snap,
    }

    # Eligible when unchanged.
    ok = review_reuse.assess(state, rs["id"], prior)
    assert ok["status"] == "eligible"

    # Now recycle Q1 to point to upstream Q2 (remapped lineage) — must reopen explicitly!
    analysis_state.save_artifact(
        "research_state",
        "state_v1",
        "v2",
        metadata={
            "hypotheses": [
                {"id": "Q1", "statement": "Original question 1", "origin_question_ids": ["Q2"]},
                {"id": "Q2", "statement": "Original question 2", "origin_question_ids": ["Q1"]},
            ]
        },
        _write_capability=_WRITE_CAPABILITY,
    )
    reopened = review_reuse.assess(state, rs["id"], prior)
    assert reopened["status"] == "reopened"
    assert "question identity remapped/renumbered" in reopened["reasons"]
