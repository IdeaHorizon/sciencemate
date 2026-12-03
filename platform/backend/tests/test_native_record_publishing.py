"""Publishing actual native bodies must preserve identity in the next Session."""
from pathlib import Path
from types import SimpleNamespace
import pytest
from app.services.project_repository import GitProjectRepository
from app.services.harness_contract import ledger_module


def project(tmp_path):
    repo=GitProjectRepository(tmp_path/'repositories',tmp_path/'worktrees')
    main=repo.initialize_project(project_id='records',name='Native records',description=None,research_domain=None,owner_id='owner')
    return repo,main


def session(repo,main,name):
    branch = repo.workspace_catalogue('records').create(source_id='primary', title=name)
    return repo.ensure_session_workspace(project_id='records',session_id=name,base_commit=main.head_commit,title=name,created_by='owner',workspace_id=branch['id'])


def create(repo,ws,name,*,frozen=True):
    root=Path(ws.path);ledger=ledger_module()
    record=ledger.write_record(root,artifact_type='derivation_log',name=name,content='Actual native result '+name,
        directory='derivation',produced_by_node_type='derivation',produced_by_run_id='original-'+name,
        metadata={'quality_observations':{'passed':False,'workflow_blocking':False}},frozen=frozen)
    checkpoint=repo.checkpoint_session_workspace(project_id='records',session_id=ws.session_id,
        node_type='derivation',run_id='original-'+name,run_status='completed',workspace_prefix='derivation',
        paths=['derivation'],expected_head_commit=ws.head_commit)
    return record,checkpoint


def publish(repo,ws,paths,key):
    return repo.publish_linear(project_id='records',session_id=ws.session_id,
        expected_main_commit=repo.status('records').head_commit,
        paths=repo.changed_paths('records',ws.session_id) if repo._LEDGER_RELATIVE in paths else list(paths),
        message='Publish real result',change_set_id=key,actor_id='owner')


def test_next_session_receives_original_record_without_reconstruction(tmp_path,harness_domain_registry):
    repo,main=project(tmp_path);ws=session(repo,main,'author');record,checkpoint=create(repo,ws,'one')
    assert repo._LEDGER_RELATIVE in checkpoint.paths
    publish(repo,ws,checkpoint.paths,'first')
    reader=session(repo,repo.status('records'),'reader')
    head=ledger_module().workspace_store(reader.path).head(record['id'])
    assert head and head.frozen and head.version==1 and head.produced_by_run_id=='original-one'
    assert head.metadata['quality_observations']['passed'] is False
    assert ledger_module().workspace_store(reader.path).record(record['id'])['content']=='Actual native result one'


def test_independent_native_records_merge_without_shared_log_conflict(tmp_path,harness_domain_registry,monkeypatch):
    repo,main=project(tmp_path);a=session(repo,main,'a');b=session(repo,main,'b')
    ar,ac=create(repo,a,'a');br,bc=create(repo,b,'b');publish(repo,a,ac.paths,'a')
    from app.services import session_changes
    monkeypatch.setattr('app.services.project_repository.get_project_repository',lambda:repo)
    changes=session_changes._read_session_changes('records',SimpleNamespace(session_id='b',git_branch=b.branch,git_base_commit_sha=main.head_commit))
    assert not changes.has_conflicts
    publish(repo,b,bc.paths,'b')
    store=ledger_module().workspace_store(repo.project_path('records'))
    assert store.head(ar['id']).produced_by_run_id=='original-a'
    assert store.head(br['id']).produced_by_run_id=='original-b'


def test_partial_publication_does_not_promote_unselected_native_records(tmp_path,harness_domain_registry):
    repo,main=project(tmp_path);ws=session(repo,main,'author');ar,_=create(repo,ws,'a')
    ws=repo.session_status('records','author');br,_=create(repo,ws,'b')
    source=ledger_module().workspace_store(ws.path);path=source.head(ar['id']).path
    publish(repo,ws,[path],'only-a')
    store=ledger_module().workspace_store(repo.project_path('records'))
    assert store.head(ar['id']) and store.head(br['id']) is None


def test_later_live_ledger_and_bytes_do_not_replace_accepted_record(tmp_path,harness_domain_registry):
    repo,main=project(tmp_path);ws=session(repo,main,'author');record,checkpoint=create(repo,ws,'accepted')
    ledger=ledger_module();root=Path(ws.path);head=ledger.workspace_store(root).head(record['id'])
    (root/head.path).write_text('Later live editor bytes')
    extra=ledger.write_record(root,artifact_type='derivation_log',name='not_accepted',content='Uncheckpointed',directory='derivation',produced_by_node_type='derivation',produced_by_run_id='not_accepted')
    publish(repo,ws,checkpoint.paths,'accepted-only')
    target=ledger.workspace_store(repo.project_path('records'))
    assert target.record(record['id'])['content']=='Actual native result accepted'
    assert target.head(extra['id']) is None
    assert (root/head.path).read_text()=='Later live editor bytes'


def test_freeze_only_change_carries_metadata_without_rewriting_research(tmp_path,harness_domain_registry):
    repo,main=project(tmp_path);ws=session(repo,main,'author');record,checkpoint=create(repo,ws,'draft',frozen=False)
    publish(repo,ws,checkpoint.paths,'draft');ws=repo.session_status('records','author')
    ledger=ledger_module();root=Path(ws.path);store=ledger.workspace_store(root)
    before=store.record(record['id'])['content']
    store.freeze(record['id'],metadata_patch={'assessment':'unverified'},by_node='derivation',by_run='original-draft')
    checkpoint=repo.checkpoint_session_workspace(project_id='records',session_id='author',node_type='derivation',run_id='original-draft',run_status='completed',workspace_prefix='derivation',paths=['derivation'],expected_head_commit=ws.head_commit)
    assert checkpoint.commit_sha
    publish(repo,ws,checkpoint.paths,'freeze-only')
    target=ledger.workspace_store(repo.project_path('records'));head=target.head(record['id'])
    assert head.frozen and head.version==1 and head.produced_by_run_id=='original-draft'
    assert head.metadata['assessment']=='unverified' and target.record(record['id'])['content']==before


def test_two_plan_versions_survive_publication_before_the_first_git_commit(tmp_path, harness_domain_registry):
    repo, main = project(tmp_path)
    author = session(repo, main, "plans")
    ledger = ledger_module()
    for body in ["Original analysis rule", "Amended analysis rule"]:
        record = ledger.write_record(Path(author.path), artifact_type="research_plan", name="analysis",
                                     content=body, directory="plan", produced_by_node_type="analysis",
                                     produced_by_run_id="author")
    checkpoint = repo.checkpoint_session_workspace(project_id="records", session_id="plans",
        node_type="analysis", run_id="author", run_status="completed", workspace_prefix="plan",
        paths=["plan"], expected_head_commit=author.head_commit)
    publish(repo, author, checkpoint.paths, "plans")
    reader = session(repo, repo.status("records"), "later")
    versions = ledger.workspace_store(reader.path).versions(record["id"])
    assert [v["content"] for v in versions] == ["Original analysis rule", "Amended analysis rule"]
