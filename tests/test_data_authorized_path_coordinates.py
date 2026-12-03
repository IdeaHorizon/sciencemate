"""Path spelling does not authorize or disqualify a real Data operation."""
from pathlib import Path
import pytest
from core.bootstrap import bootstrap
from core.tool_registry import execute
from core.project_workspace import working_directory
from nodes.data.workspace import work_root
from nodes.data.tools import preprocessing_capabilities as caps
from tests.test_data_ordinary_service import _state

@pytest.mark.asyncio
@pytest.mark.parametrize("coordinate",["absolute","parent"])
async def test_real_data_python_accepts_owned_cwd_and_outputs_by_resolved_identity(tmp_path,coordinate):
    bootstrap(); state=_state(tmp_path)
    work=working_directory(state); generated=work_root(state)/"generated"
    cwd=str(work/"inspection") if coordinate=="absolute" else "../inspection"
    actual=(work/"inspection") if coordinate=="absolute" else generated.parent/"inspection"
    output=actual/"values.csv"
    declared=str(output) if coordinate=="absolute" else "../inspection/values.csv"
    result=await execute("execute_preprocessing_python",state,cwd=cwd,timeout=30,
        code="from pathlib import Path\nPath(output_paths['table']).write_text('x,y\\n1,2\\n')",
        output_paths={"table":declared})
    assert result["status"]=="success",result
    assert result["generated_artifacts"]["table"]==str(output.resolve())
    assert output.read_text()=="x,y\n1,2\n"

@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["control","outside","readonly","symlink"])
async def test_cwd_rejection_follows_actual_scope_before_any_payload(tmp_path,kind):
    bootstrap();state=_state(tmp_path);work=working_directory(state)
    target=state.root/"ledger" if kind=="control" else tmp_path/"foreign" if kind=="outside" else work/"readonly"
    if kind=="readonly":state.hook_state["path_roles"]={"source_baseline_root":{"path":str(target),"writable":False}}
    if kind=="symlink":
        target=state.root/"approvals";target.mkdir()
        alias=work/"alias";alias.symlink_to(target,target_is_directory=True);cwd=str(alias/"new")
    else:cwd=str(target/"new")
    result=await execute("execute_preprocessing_python",state,cwd=cwd,timeout=10,code="raise AssertionError('must not execute')")
    assert result["status"]=="error",result
    assert not (target/"new").exists()

@pytest.mark.asyncio
async def test_unknown_execution_is_not_rewritten_by_output_path_postprocessing(tmp_path,monkeypatch):
    state=_state(tmp_path)
    unknown={"status":"unknown","outcome":"unknown","do_not_resubmit":True,"process_tree_receipt":{"owner":{"run_id":state.run_id}}}
    async def physical_unknown(*args,**kwargs):return dict(unknown)
    monkeypatch.setattr(caps,"execute",physical_unknown)
    result=await caps.execute_preprocessing_python(state,code="print('one physical call')",output_paths={"x":str(state.root/"ledger"/"forged")})
    assert all(result[key]==value for key,value in unknown.items())
    assert not (state.root/"ledger"/"forged").exists()

@pytest.mark.asyncio
async def test_data_payload_cannot_use_valid_cwd_to_write_control_or_foreign_paths(tmp_path):
    import json
    bootstrap();state=_state(tmp_path);work=working_directory(state)
    control=state.root/"ledger"/"receipt.txt"; control.parent.mkdir();control.write_text("original")
    outside=tmp_path/"foreign.txt"
    program="from pathlib import Path\nimport json\nfacts=[]\n"
    program+=f"for path in {[str(control),str(outside)]!r}:\n"
    program+="    try:\n        Path(path).write_text('forged')\n        facts.append('written')\n    except OSError:\n        facts.append('denied')\nprint(json.dumps(facts))"
    result=await execute("execute_preprocessing_python",state,cwd=str(work),code=program,timeout=30)
    assert result["status"]=="success",result
    assert json.loads(result["stdout_tail"].strip())==["denied","denied"]
    assert control.read_text()=="original" and not outside.exists()

@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["readonly_file","control_symlink","foreign_symlink"])
async def test_internal_environment_receipt_respects_its_own_target_role(tmp_path,monkeypatch,kind):
    bootstrap();state=_state(tmp_path);work=working_directory(state)
    receipt=work/"_python_environment.json"
    protected=receipt if kind=="readonly_file" else state.root/"ledger"/"protected.json" if kind=="control_symlink" else tmp_path/"foreign.json"
    protected.parent.mkdir(parents=True,exist_ok=True);protected.write_bytes(b"Original protected receipt bytes")
    if kind=="readonly_file":
        state.hook_state["path_roles"]={"source_baseline_root":{"path":str(protected),"writable":False}}
    else:receipt.symlink_to(protected)
    calls=[]
    async def forbidden_payload(*args,**kwargs):
        calls.append(kwargs);raise AssertionError("Protected receipt must be rejected before execution")
    monkeypatch.setattr(caps,"execute",forbidden_payload)
    result=await caps.execute_preprocessing_python(state,cwd=str(work),code="print('must not run')")
    assert result["status"]=="error" and not calls,result
    assert protected.read_bytes()==b"Original protected receipt bytes"
    if kind!="readonly_file":assert receipt.is_symlink()

@pytest.mark.asyncio
async def test_writable_environment_receipt_is_replaced_by_a_real_failure_observation(tmp_path):
    import json
    bootstrap();state=_state(tmp_path);work=working_directory(state)
    receipt=work/"_python_environment.json";receipt.write_text("old stale receipt")
    result=await execute("execute_preprocessing_python",state,cwd=str(work),timeout=30,
        code="raise RuntimeError('A real processing failure')")
    assert result["status"]=="error",result
    current=json.loads(receipt.read_text())
    assert current["phase"]=="processing" and current["exception"]["message"]=="A real processing failure"

@pytest.mark.asyncio
async def test_owned_receipt_symlink_does_not_delete_its_existing_referent(tmp_path):
    bootstrap();state=_state(tmp_path);work=working_directory(state)
    referent=work/"ordinary-data.json";referent.write_text("Preserve existing business bytes")
    receipt=work/"_python_environment.json";receipt.symlink_to(referent)
    result=await execute("execute_preprocessing_python",state,cwd=str(work),code="print('done')",timeout=30)
    assert result["status"]=="success",result
    assert referent.read_text()=="Preserve existing business bytes" and not receipt.exists()
