"""Freezing preserves actual quality observations without changing the evidence."""
import pytest
from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute
from shared.tools.library.artifacts_extra import FREEZE_GATES


@pytest.mark.asyncio
async def test_freeze_persists_false_unknown_and_source_bindings_without_rewriting_body(tmp_path, monkeypatch):
    bootstrap()
    state = State.new(node_type="observation", base_dir=tmp_path)
    saved = state.save_artifact("observation_log", "negative", "The actual unedited evidence.")
    observations = {"quality_observations": {"has_support": False, "coverage": None},
                    "source_bindings": [{"path": "observations/raw.csv", "sha256": "actual-hash"}]}
    monkeypatch.setitem(FREEZE_GATES, "observation_log", lambda *_: {"failures": {}, "derived": observations})
    before = state.read_artifact(saved["id"])["content"]
    result = await execute("freeze_artifact", state, artifact_id=saved["id"])
    assert result["status"] == "success", result
    after = state.read_artifact(saved["id"])
    assert after["content"] == before
    assert after["metadata"]["quality_observations"] == observations["quality_observations"]
    assert after["metadata"]["source_bindings"] == observations["source_bindings"]
    assert not after["metadata"].get("verified")


@pytest.mark.asyncio
async def test_parent_collects_existing_frozen_receipt_without_restarting_author(tmp_path, monkeypatch):
    import subprocess
    bootstrap()
    project = tmp_path / 'project';project.mkdir()
    subprocess.run(['git', 'init', '-q', str(project)], check=True)
    subprocess.run(['git', '-C', str(project), '-c', 'user.name=QA', '-c', 'user.email=qa@example.invalid',
                    'commit', '--allow-empty', '-qm', 'initial'], check=True)
    author = State.new('derivation', tmp_path/'runs', project_id='p', session_id='s', project_worktree=project)
    saved = author.save_artifact('derivation_log', 'negative', 'Actual result', metadata={})
    author.mark_frozen(saved['id'], {'frozen': True, 'frozen_at': 'original timestamp'})
    original_frozen_at = author.read_artifact(saved['id'])['metadata']['frozen_at']
    parent = State.new('_orchestrator', tmp_path/'runs', project_id='p', session_id='s', project_worktree=project)
    path = author.find_artifact_path(saved['id']);before = path.read_bytes()
    monkeypatch.setitem(FREEZE_GATES, 'derivation_log', lambda *_: pytest.fail('A prior receipt must not rerun its gate'))
    result = await execute('freeze_artifact', parent, artifact_id=saved['id'])
    assert result['status'] == 'success' and result['already_frozen']
    assert result['frozen_at'] == original_frozen_at and path.read_bytes() == before
