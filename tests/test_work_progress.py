import asyncio
import json

import pytest

from core import job_wait, remote_resources, work_progress
from core.state import State


def line(seq, **extra):
    return json.dumps({"research_progress": dict(
        seq=seq, unit=f"group {seq}", outcome="checked") | extra}, ensure_ascii=False) + "\n"


@pytest.fixture
def state(tmp_path):
    return State.new("analysis", tmp_path / "runs", project_id="project", session_id="session")


def test_incremental_unicode_and_missing_units_survive_restart(tmp_path, state):
    file = tmp_path / "stdout"
    first = line(1, evidence="反例甲")
    partial = line(3, issue="前提改变").encode()
    file.write_bytes(first.encode() + partial[:-5])
    read = work_progress.observe_file
    data = read(state, "source", file, terminal=False)
    assert data["seq"] == 1 and data["latest"]["evidence"] == "反例甲"
    assert data["offset"] == len(first.encode())
    with file.open("ab") as stream:
        stream.write(partial[-5:])
        stream.write(line(4).encode())
    updated = read(state, "source", file, terminal=False)
    assert updated["missing"] == 1 and updated["latest"]["seq"] == 4
    assert updated["issue"]["seq"] == 3
    assert read(state, "source", file, terminal=True) == updated
    assert state.transcript_path.read_text().count('"event": "work_progress"') == 2


def test_opaque_or_malformed_output_is_not_interpreted_as_a_finding(tmp_path, state):
    log = tmp_path / "stdout"
    raw = [b'FAILED k=14', b'{', b'{"research_progress":true}',
           b'x'*500000 + line(1).encode(), line(True).encode(), line(2, unit=[]).encode()]
    log.write_bytes(b'\n'.join(raw))
    data = work_progress.observe_file(state, "job", log, terminal=True)
    assert not work_progress.report(data)
    assert data["offset"] == log.stat().st_size


def test_repeated_remote_tails_cannot_add_coverage_or_cross_a_session(state):
    result = work_progress.ingest(state, "r1", [line(1), line(1, issue="duplicated")])
    assert not result["issue"]
    assert work_progress.ingest(state, "r1", [line(1)]) == result
    assert work_progress.ingest(state, "r2", [line(1, outcome="new job")])["missing"] == 0
    state.session_id = "other"
    assert not work_progress.latest(state)


@pytest.mark.asyncio
async def test_remote_wait_checks_identity_before_accepting_progress(state, monkeypatch):
    async def observed(*args, **kwargs):
        return dict(status="success", state="succeeded", project_id="project", job_id="job",
                    resource_id="resource", request_digest="digest", stdout=line(1, issue="no data"))
    monkeypatch.setattr(remote_resources, "call", observed)
    bad = await remote_resources.wait(state, resource_id="resource", job_id="wrong")
    assert bad["wait_outcome"] == "identity_mismatch" and not work_progress.latest(state)
    done = await remote_resources.wait(state, resource_id="resource", job_id="job")
    assert done["work_progress"]["issue"]["issue"] == "no data"
    assert done["state"] == "succeeded"


@pytest.mark.asyncio
async def test_increment_before_exit_is_visible_and_does_not_rewrite_exit_status(state, monkeypatch):
    from core import isolation
    from shared.tools.builtin import _run_bash
    native = isolation.native_backend_name()
    if not native or isolation.Invariant.WRITE_BOUNDARY not in isolation.select_backend(native).capabilities():
        pytest.skip("requires OS write boundary")
    monkeypatch.setattr(job_wait, "_POLL_BACKOFF", (0.025,))
    work = state.root / "outputs" / "analysis"
    work.mkdir(parents=True, exist_ok=True)
    command = ("echo '" + line(1, outcome="unresolved", issue="control failed").strip()
               + "'; while [ ! -f release ]; do sleep 0.1; done; echo '" + line(2).strip() + "'")
    task = asyncio.create_task(_run_bash(state, command, managed=True, cwd=str(work), timeout=30))
    try:
        async with asyncio.timeout(10):
            while not work_progress.latest(state).get("latest"):
                assert not task.done(), task.result()
                await asyncio.sleep(0.02)
            assert work_progress.latest(state)["issue"]["seq"] == 1
            assert not task.done()
    finally:
        (work / "release").touch()
    result = await task
    assert result["status"] == "success"
    assert result["work_progress"]["latest"]["seq"] == 2
    assert result["work_progress"]["issue"]["seq"] == 1
