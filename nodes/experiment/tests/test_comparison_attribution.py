"""Regression tests for #1481: non-blocking comparison attribution and confound audit."""
from __future__ import annotations

from nodes.experiment.tools.comparison_attribution import (
    audit_comparisons,
    render_markdown_section,
)


def test_multi_factor_claimed_as_single_is_flagged_and_downgraded():
    comparisons = [
        {
            "label": "Our method vs baseline",
            "baseline_ref": "run-base",
            "candidate_ref": "run-treat",
            "measured_quantity": "val_acc (+0.06: 0.78 -> 0.84)",
            "claimed_attribution_kind": "single_factor",
            "claimed_factor": "optimizer",
            "changed_conditions": ["optimizer", "learning_rate", "batch_size"],
        }
    ]
    report = audit_comparisons(comparisons, records=[])
    assert report["blocking"] is False
    assert report["flagged_count"] == 1
    comp = report["comparisons"][0]
    assert comp["effective_attribution_kind"] == "bundled_multi_factor"
    assert comp["measured_quantity"] == "val_acc (+0.06: 0.78 -> 0.84)"
    codes = {f["code"] for f in comp["flags"]}
    assert "multi_factor_claimed_as_single" in codes
    md = "\n".join(render_markdown_section(report))
    assert "bundled_multi_factor" in md
    assert "optimizer" in md


def test_uncontrolled_confound_claimed_as_isolated_is_flagged():
    comparisons = [
        {
            "label": "Prompt A vs Prompt B",
            "baseline_ref": "r1",
            "candidate_ref": "r2",
            "claimed_attribution_kind": "single_factor",
            "claimed_factor": "prompt_template",
            "changed_conditions": ["prompt_template"],
            "uncontrolled_confounds": ["different_random_seed_and_dataset_split"],
        }
    ]
    report = audit_comparisons(comparisons, records=[])
    comp = report["comparisons"][0]
    codes = {f["code"] for f in comp["flags"]}
    assert "uncontrolled_confound_claimed_as_isolated" in codes
    assert comp["effective_attribution_kind"] == "bundled_multi_factor"


def test_ledger_execution_params_detect_undisclosed_confounding_changes():
    records = [
        {
            "run_id": "exp-001",
            "execution_params": {"lr": 1e-3, "epochs": 10, "augmentation": "none"},
        },
        {
            "run_id": "exp-002",
            "execution_params": {"lr": 3e-4, "epochs": 30, "augmentation": "randaug"},
        },
    ]
    comparisons = [
        {
            "label": "Augmentation ablation",
            "baseline_ref": "exp-001",
            "candidate_ref": "exp-002",
            "claimed_attribution_kind": "single_factor",
            "claimed_factor": "augmentation",
            "changed_conditions": ["augmentation"],
        }
    ]
    report = audit_comparisons(comparisons, records=records)
    comp = report["comparisons"][0]
    codes = {f["code"] for f in comp["flags"]}
    assert "ledger_confounding_params_changed" in codes
    diff_params = {d["parameter"] for d in comp["ledger_action_parameter_diffs"]}
    assert {"lr", "epochs", "augmentation"} <= diff_params
    assert comp["effective_attribution_kind"] == "bundled_multi_factor"


def test_controlled_single_factor_and_honest_bundled_pass_cleanly():
    records = [
        {"run_id": "base", "execution_params": {"lr": 1e-3, "seed": 42, "dropout": 0.0}},
        {"run_id": "drop", "execution_params": {"lr": 1e-3, "seed": 42, "dropout": 0.1}},
        {"run_id": "full", "execution_params": {"lr": 3e-4, "seed": 42, "dropout": 0.1}},
    ]
    comparisons = [
        {
            "label": "Dropout ablation",
            "baseline_ref": "base",
            "candidate_ref": "drop",
            "claimed_attribution_kind": "single_factor",
            "claimed_factor": "dropout",
            "changed_conditions": ["dropout"],
        },
        {
            "label": "Full recipe vs base",
            "baseline_ref": "base",
            "candidate_ref": "full",
            "claimed_attribution_kind": "bundled_multi_factor",
            "changed_conditions": ["lr", "dropout"],
        },
    ]
    report = audit_comparisons(comparisons, records=records)
    assert report["flagged_count"] == 0
    assert report["comparisons"][0]["effective_attribution_kind"] == "single_factor"
    assert report["comparisons"][1]["effective_attribution_kind"] == "bundled_multi_factor"
