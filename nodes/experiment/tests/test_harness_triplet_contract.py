"""Optional scientific report types remain discoverable without a mandatory bundle."""
from __future__ import annotations

from pathlib import Path

import yaml

_HARNESS = Path(__file__).resolve().parents[1] / "harness.yaml"


def _raw() -> dict:
    return yaml.safe_load(_HARNESS.read_text(encoding="utf-8"))


def test_professional_report_types_are_offered_without_a_required_bundle():
    raw = _raw()
    assert raw["required_output_artifact_types"] == []
    assert {"raw_results", "clean_results", "experiment_log"} <= set(raw["expected_outputs"])


def test_no_artifact_is_advertised_as_the_only_frozen_deliverable():
    outputs = _raw().get("expected_outputs") or {}
    assert "唯一冻结交付" not in str(outputs.get("experiment_log") or "")
    assert outputs.get("raw_results") and outputs.get("clean_results")


def test_no_empty_config_blocks_left_behind():
    assert not [key for key, value in _raw().items() if value is None]


def test_loader_preserves_optional_output_catalog_and_required_alias():
    from core.loader import load_harness

    harness = load_harness("experiment")
    assert harness.required_output_artifact_types == []
    assert harness.required_outputs == harness.required_output_artifact_types
    assert {"raw_results", "clean_results", "experiment_log"} <= set(harness.expected_outputs)
