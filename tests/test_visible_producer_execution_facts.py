"""Read real Git-linked producer facts across Sessions without exposing messages."""
import json
import subprocess
from pathlib import Path

import pytest
from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute


def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],text=True).strip()


def case(tmp_path,*,visible=True):
    bootstrap()
    repo=tmp_path/'project';repo.mkdir();git(repo,'init','-q','-b','main')
    git(repo,'config','user.name','QA');git(repo,'config','user.email','qa@example.invalid')
    (repo/'.gitignore').write_text('.research/runtime/\n')
    git(repo,'add','.gitignore');git(repo,'commit','-qm','initial')
    before=git(repo,'rev-parse','HEAD')
    source=tmp_path/'author';git(repo,'worktree','add','-q','-b','author',str(source),'main')
    author=State.new('derivation',source/'.research/runtime/runs',project_id='p',session_id='author',project_worktree=source)
    saved=author.save_artifact('derivation_log','real','Actual native result')
    author.append_transcript('run_start',node_type='derivation')
    author.append_transcript('tool_call',name='check_step',args={'private_input':'unpublished input marker'})
    author.append_transcript('tool_result',name='check_step',content=json.dumps({'status':'success','private_output':'unpublished output marker'}))
    author.append_transcript('llm_response',reasoning='unpublished reasoning marker',content='private original conversation')
    author.append_transcript('run_end',status='completed')
    git(source,'add','.research/ledger/records.jsonl','derivation');git(source,'commit','-qm','Actual native output')
    reader=tmp_path/'reviewer';git(repo,'worktree','add','-q','-b','reviewer',str(reader),git(source,'rev-parse','HEAD') if visible else before)
    state=State.new('_reviewer',reader/'.research/runtime/runs',project_id='p',session_id='reviewer',project_worktree=reader)
    return state,author,saved


@pytest.mark.asyncio
async def test_visible_published_producer_is_found_in_its_original_session(tmp_path):
    state,author,saved=case(tmp_path)
    assert state.read_artifact(saved['id'])['produced_by_run_id']==author.run_id
    result=await execute('read_producer_transcript',state,producer_run_id=author.run_id)
    assert result['status']=='success',result
    assert result['scope']=='public_execution_facts' and result['scientific_approval_implied'] is False
    assert any(e.get('name')=='check_step' for e in result['events'])
    assert not any(e.get('event')=='llm_response' for e in result['events'])
    assert 'unpublished' not in json.dumps(result) and 'private original conversation' not in json.dumps(result)


@pytest.mark.asyncio
async def test_a_retained_but_unpublished_producer_is_not_granted_by_guessing_its_id(tmp_path):
    state,author,_=case(tmp_path,visible=False)
    result=await execute('read_producer_transcript',state,producer_run_id=author.run_id)
    assert result['status']=='unavailable'
    assert 'unpublished' not in json.dumps(result) and 'events' not in result


@pytest.mark.asyncio
async def test_a_sibling_symlink_cannot_relabel_a_different_runtime(tmp_path):
    state,author,_=case(tmp_path,visible=False)
    (state.root.parent/'alias').symlink_to(author.root,target_is_directory=True)
    result=await execute('read_producer_transcript',state,producer_run_id='alias')
    assert result['status']=='unavailable' and 'events' not in result


@pytest.mark.asyncio
@pytest.mark.parametrize('reference',['../author','/tmp','..','a\\b'])
async def test_producer_reference_cannot_escape_native_identity(tmp_path,reference):
    state,_,_=case(tmp_path)
    result=await execute('read_producer_transcript',state,producer_run_id=reference)
    assert result['status']=='error' and 'events' not in result
