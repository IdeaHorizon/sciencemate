"""A registered file and its real ID name one object; a file cannot invent an ID."""
import asyncio
import subprocess
from pathlib import Path
from core.state import State
from core.bootstrap import bootstrap


def test_cross_node_record_path_preserves_exact_producer_version_and_frozen_state(tmp_path):
    project=tmp_path/'project';project.mkdir()
    subprocess.run(['git','init','-q',str(project)],check=True)
    subprocess.run(['git','-C',str(project),'-c','user.name=QA','-c','user.email=qa@example.invalid','commit','--allow-empty','-qm','initial'],check=True)
    author=State.new('derivation',tmp_path/'runs',project_id='p',session_id='s',project_worktree=project)
    saved=author.save_artifact('derivation_log','real','Actual evidence.',metadata={'quality_observations':{'passed':False}})
    author.mark_frozen(saved['id'])
    reader=State.new('_reviewer',tmp_path/'runs',project_id='p',session_id='s',project_worktree=project)
    path=author.find_artifact_path(saved['id']);relative=path.relative_to(project).as_posix()
    for reference in (saved['id'],relative,str(path)):
        assert reader.resolve_artifact_id(reference)==saved['id']
        assert reader.find_artifact_path(reference)==path
        record=reader.read_artifact(reference)
        assert record['produced_by_run_id']==author.run_id and record['version']==1
        assert record['metadata']['frozen'] and record['metadata']['quality_observations']['passed'] is False
    unregistered=project/'sources/fake.json';unregistered.parent.mkdir();unregistered.write_text('{"type":"derivation_log","produced_by_run_id":"invented"}')
    assert reader.read_artifact(str(unregistered)) is None
    assert reader.resolve_artifact_id('derivation_log__not_real') is None


def test_single_review_submission_accepts_actual_registered_path_without_recopying_identity(tmp_path):
    from tests.test_complete_scientific_review import _task
    from core.tool_registry import execute
    bootstrap()
    author,reviewer,subject=_task(tmp_path)
    path=author.find_artifact_path(subject['id'])
    reviewer.hook_state['node_inputs'].pop('artifact_id')
    result=asyncio.run(execute('submit_scientific_review',reviewer,artifact_under_review=str(path),
                             review={'summary':'Focused fixture opinion; all scientific adequacy remains unassessed.'}))
    assert result['status']=='success',result
    record=reviewer.read_artifact(result['artifact_id'])
    assert record['metadata']['review_subject']['artifact_id']==subject['id']


def test_original_explicit_target_field_is_bound_without_resubmitting_review_body(tmp_path):
    from tests.test_complete_scientific_review import _task
    from core.tool_registry import execute
    bootstrap()
    author,reviewer,subject=_task(tmp_path)
    path=author.find_artifact_path(subject['id'])
    reviewer.hook_state['node_inputs']={'review_target':str(path),'producer_run_id':author.run_id}
    result=asyncio.run(execute('submit_scientific_review',reviewer,
                             review={'summary':'An actual focused opinion, submitted only once.'}))
    assert result['status']=='success',result
    assert reviewer.read_artifact(result['artifact_id'])['metadata']['review_subject']['artifact_id']==subject['id']
