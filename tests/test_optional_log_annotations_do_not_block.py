"""Optional record annotations do not reject an otherwise readable source log."""
import copy

import pytest

from core.bootstrap import bootstrap
from core.state import State
from shared.tools.builtin import _save_artifact
from shared.tools.library.artifacts_extra import _freeze_artifact


@pytest.mark.asyncio
@pytest.mark.parametrize("node,kind,field,value", [
    ("derivation", "derivation_log", "steps", "Original proof discussion; no machine verification claimed"),
    ("derivation", "derivation_log", "closure_discharges", ["original unbound claim"]),
    ("derivation", "derivation_log", "measured_metrics", "Original measurement annotation"),
    ("observation", "observation_log", "closure_discharges", ["original observation"]),
    ("observation", "observation_log", "metric_measurements", "Original unparsed annotation"),
])
async def test_actual_save_and_freeze_preserve_full_log_and_raw_annotation_as_unverified(tmp_path, node, kind, field, value):
    bootstrap()
    state = State.new(node, tmp_path)
    body = "Complete original record, including findings and limitations."
    metadata = {field: copy.deepcopy(value)}
    result = await _save_artifact(state, kind, "original-log", content=body, metadata=metadata)
    assert result["status"] == "success", result
    record = state.read_artifact(result["id"])
    assert record["content"] == body
    raw = record["metadata"]["unparsed_optional_fields"]
    assert any(row["field"] == field and row["value"] == value and row["status"] == "unverified" for row in raw)
    assert record["metadata"].get(field) != value
    assert not record["metadata"]["quality_observations"]["passed"]
    frozen = await _freeze_artifact(state, result["id"])
    assert frozen["status"] == "success", frozen
    record = state.read_artifact(result["id"])
    assert record["content"] == body and record["metadata"]["unparsed_optional_fields"] == raw
    assert not record["metadata"]["quality_observations"]["passed"]


def test_normalization_does_not_erase_unknown_when_runtime_adds_an_empty_canonical_list():
    from shared.lib.optional_metadata import retain_unparsed
    metadata = {"steps": "Original unparsed step text"}
    assert retain_unparsed(metadata, {"steps": list})
    metadata["steps"] = []
    assert retain_unparsed(metadata, {"steps": list})
    metadata["steps"] = [{"claim": "A supplied structured statement"}]
    assert not retain_unparsed(metadata, {"steps": list})
