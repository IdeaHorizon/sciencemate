"""Frozen SSH outputs use declared project coordinates and close local files.

Job identity is verified by the Core owner through submit/lookup (covered by
test_managed_project_ssh and the Core agent tests), not display-text matching."""

import base64
import hashlib
import json
from copy import deepcopy
from dataclasses import replace

import pytest

from core import remote_resources, tool_registry
from core.state import State
from nodes.experiment.tools import ledger
from shared.lib import dangerous_commands


RESOURCE = "866a93ab-376c-4cca-bac6-0c054373e8c4"
DIGEST = "c" * 64
JOB = "b" * 32


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    state = State.new(node_type="experiment", base_dir=tmp_path / "runs",
                      project_id="project", session_id="session")
    ledger.open_ledger(state, write=True, bootstrap=True)
    ledger.mark_bootstrap_ready(state)
    facts = {"record": None, "calls": [], "physical_starts": 0,
             "redact": True, "get_fault": None,
             "output_bytes": None, "last_get_path": None}

    async def bridge(current, action, params):
        facts["calls"].append(action)
        if action == "list":
            if facts.get("disabled") and params.get("cleanup_resource_id") != RESOURCE:
                return {"status": "success", "resources": []}
            return {"status": "success", "resources": [{"id": RESOURCE, "endpoint": facts.get("endpoint"),
                    "provider": "ssh", "resource_type": "compute", "is_enabled": not facts.get("disabled")}]}
        if action == "probe":
            return {"status": "success", "isolation": {"process_group": True, "walltime": True}}
        assert params["resource_id"] == RESOURCE
        if action == "exec":
            cwd = "/home/<redacted>/project/" + params["cwd"]
            content = facts["output_bytes"]
            identity = ({"kind": "file", "size": len(content), "size_bytes": len(content),
                         "sha256": hashlib.sha256(content).hexdigest(), "inode": 1, "mtime_ns": 1}
                        if facts["record"] else {"kind": "missing"})
            path = cwd + "/logs/result.txt"
            return {"status": "success", "exit_code": 0,
                    "stdout": json.dumps({"cwd": cwd, "entries": {path: identity},
                    "root_coverage": [{"root": path, "status": "complete"}], "truncated": False})}
        if action == "get":
            facts["last_get_path"] = params["path"]
            # Model the actual Core coordinate contract: relative to this
            # project's workspace, not an absolute redacted display string.
            expected = facts["record"]["cwd"].removeprefix("/remote/project/") + "/logs/result.txt"
            if params["path"] != expected:
                raise OSError("redacted absolute path is not a remote file")
            data = facts["output_bytes"]
            if facts["get_fault"] == "offline":
                raise OSError("transfer disconnected")
            if facts["get_fault"] == "bytes":
                data = b"tampered output"
            return {"status": "success", "content_base64": base64.b64encode(data).decode(),
                    "sha256": "0" * 64 if facts["get_fault"] == "digest" else hashlib.sha256(data).hexdigest()}
        if action == "submit":
            if facts["record"] is None:
                facts["physical_starts"] += 1
                facts["record"] = {
                    "status": "success", "project_id": current.project_id,
                    "resource_id": RESOURCE, "job_id": JOB, "request_digest": DIGEST,
                    "command": params["command"], "cwd": "/remote/project/" + params["cwd"],
                    "input_manifest_sha256": params["input_manifest_sha256"],
                    "state": "running", "pid": 123,
                }
        record = deepcopy(facts["record"])
        if action == "lookup" and facts.get("rebind_on_lookup"):
            facts["endpoint"] = "second.invalid"
        if facts["redact"]:
            record["command"] = record["command"].replace("fixture-user", "<redacted>")
            record["cwd"] = record["cwd"].replace("remote", "<redacted>")
        assert action in {"submit", "lookup"}
        return record

    monkeypatch.setattr(remote_resources, "_handler", bridge)
    monkeypatch.setattr(dangerous_commands, "bypass_enabled", lambda: True)
    return state, facts


async def submit(state, **kwargs):
    return await tool_registry.execute("submit_job", state, scheduler="ssh",
            resource_id=RESOURCE, command="printf '%s\\n' '/home/fixture-user/work'",
            dry_run=False, walltime_minutes=1, **kwargs)


async def status(state, job=JOB):
    return await tool_registry.execute("job_status", state, scheduler="ssh", job_id=job)


def finish(facts):
    facts["record"].update(state="succeeded", exit_code=0, finished_at=1234,
                           stdout="probe completed", stderr="")


@pytest.mark.asyncio
async def test_output_transport_uses_declared_project_relative_coordinate(scenario):
    from pathlib import Path
    state, facts = scenario
    facts['output_bytes'] = b'new remote result\n'
    assert (await submit(state, output_paths=['logs/result.txt']))['state'] == 'running'
    finish(facts)
    result = await status(replace(state, hook_state={}))
    assert result['state'] == 'succeeded'
    assert result['output_collection']['status'] == 'complete', result['output_collection']
    returned = result['output_collection']['files']
    assert len(returned) == 1 and Path(returned[0]['path']).read_bytes() == facts['output_bytes']
    assert list(Path(returned[0]['path']).parent.iterdir()) == [Path(returned[0]['path'])]
    assert facts['last_get_path'].startswith('experiment-jobs/')
    assert facts['last_get_path'].endswith('/logs/result.txt')
    assert '<redacted>' not in facts['last_get_path']
    again = await status(state)
    assert again['output_collection']['status'] == 'complete'
    assert facts['calls'].count('get') == 1 and facts['physical_starts'] == 1


@pytest.mark.parametrize('path', ['/home/other/experiment-jobs/other/nested/result.txt',
    '/home/account/experiment-jobs/known/other.txt',
    '/home/account/experiment-jobs/known/../known/nested/result.txt', 'nested/result.txt'])
def test_output_coordinate_does_not_fetch_another_job_or_undeclared_file(path):
    from nodes.experiment.tools.managed_ssh import _project_output_path
    request={'cwd':'experiment-jobs/known','output_paths':['nested/result.txt']}
    with pytest.raises(ValueError):
        _project_output_path(request,path)


@pytest.mark.parametrize('name', ['logs/结果 空格.txt', 'résultat.csv', 'logs/result.txt'])
def test_output_coordinate_preserves_the_exact_declared_name(name):
    from nodes.experiment.tools.managed_ssh import _project_output_path
    request = {'cwd': 'experiment-jobs/known', 'output_paths': [name]}
    assert _project_output_path(request, '/home/<redacted>/' + request['cwd'] + '/' + name) == request['cwd'] + '/' + name


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['offline', 'bytes', 'digest'])
async def test_failed_collection_retries_the_frozen_job_without_resubmission(scenario, fault):
    state, facts = scenario
    facts['output_bytes'] = b'original frozen result\n'
    assert (await submit(state, output_paths=['logs/result.txt']))['state'] == 'running'
    finish(facts)
    facts['get_fault'] = fault
    failed = await status(state)
    assert failed['state'] == 'succeeded'
    assert failed['output_collection']['status'] == 'partial'
    assert not failed['output_collection']['files']
    assert len(failed['output_collection']['unavailable']) == 1
    before = ledger.open_ledger(state).records()
    original_terminal = next(row for row in before if row['kind'] == 'job_terminal')
    assert not any(row['kind'] == 'job_output_collected' for row in before)
    facts['get_fault'] = None
    recovered = await status(replace(state, hook_state={}))
    assert recovered['output_collection']['status'] == 'complete'
    after = ledger.open_ledger(state).records()
    assert [row for row in after if row['kind'] == 'job_terminal'] == [original_terminal]
    assert len([row for row in after if row['kind'] == 'job_output_collected']) == 1
    assert facts['calls'].count('submit') == facts['physical_starts'] == 1


@pytest.mark.asyncio
async def test_reconnect_during_lookup_does_not_freeze_another_hosts_outputs(scenario):
    state, facts = scenario
    facts.update(output_bytes=b"original frozen result\n", endpoint="first.invalid")
    assert (await submit(state, output_paths=["logs/result.txt"]))["state"] == "running"
    finish(facts)
    facts.update(rebind_on_lookup=True)
    facts["calls"].clear()
    blocked = await status(state)
    assert blocked["reason"] == "ssh_resource_binding_changed" and blocked["do_not_resubmit"]
    assert not set(facts["calls"]).intersection({"exec", "get"})
    assert not any(r["kind"] == "job_terminal" for r in ledger.open_ledger(state).records())
    facts.update(endpoint="first.invalid", rebind_on_lookup=False)
    recovered = await status(state)
    assert recovered["state"] == "succeeded" and recovered["output_collection"]["status"] == "complete"
    assert facts["physical_starts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("already_local", [True, False])
async def test_frozen_job_uses_local_mirror_but_never_downloads_from_rebound_host(scenario, already_local):
    state, facts = scenario
    facts.update(output_bytes=b"original frozen result\n", endpoint="first.invalid")
    assert (await submit(state, output_paths=["logs/result.txt"]))["state"] == "running"
    finish(facts)
    facts["get_fault"] = None if already_local else "offline"
    first = await status(state)
    assert first["output_collection"]["status"] == ("complete" if already_local else "partial")
    facts.update(endpoint="second.invalid", get_fault=None)
    facts["calls"].clear()
    resumed = await status(state)
    assert resumed["terminal_settlement"] == first["terminal_settlement"]
    assert not set(facts["calls"]).intersection({"get", "exec", "lookup", "submit"})
    if already_local:
        assert resumed["output_collection"]["files"] == first["output_collection"]["files"]
        assert not facts["calls"]
    else:
        assert resumed["output_collection"]["status"] == "partial"
        assert "ssh_resource_binding_changed" in resumed["output_collection"]["unavailable"][0]["reason"]
    facts["endpoint"] = "first.invalid"
    assert (await status(state))["output_collection"]["status"] == "complete"
    assert facts["physical_starts"] == 1


@pytest.mark.asyncio
async def test_existing_modified_local_mirror_is_reported_without_overwrite(scenario):
    from pathlib import Path
    state, facts = scenario
    facts['output_bytes'] = b'original result\n'
    assert (await submit(state, output_paths=['logs/result.txt']))['state'] == 'running'
    finish(facts)
    first = await status(state)
    local = Path(first['output_collection']['files'][0]['path'])
    local.write_bytes(b'user changed this mirror')
    repeated = await status(state)
    assert repeated['output_collection']['status'] == 'partial'
    assert not repeated['output_collection']['files']
    assert local.read_bytes() == b'user changed this mirror'
    assert facts['calls'].count('get') == facts['physical_starts'] == 1


@pytest.mark.asyncio
async def test_terminal_observation_survives_disable_until_outputs_can_be_collected(scenario):
    state, facts = scenario
    facts["output_bytes"] = b"result"
    assert (await submit(state, output_paths=["logs/result.txt"]))["state"] == "running"
    finish(facts)
    facts["disabled"] = True
    facts["calls"].clear()
    pending = await status(state)
    assert pending["state"] == "succeeded" and pending["do_not_resubmit"]
    assert not pending["terminal_settlement"]["settled"]
    assert not set(facts["calls"]).intersection({"exec", "get"})
    assert not any(r["kind"] == "job_terminal" for r in ledger.open_ledger(state).records())
    facts["disabled"] = False
    recovered = await status(state)
    assert recovered["terminal_settlement"]["settled"]
    assert recovered["output_collection"]["status"] == "complete"
    assert facts["physical_starts"] == 1
