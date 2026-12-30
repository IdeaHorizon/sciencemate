"""Job budgets travel from project configuration to the existing worker ledger."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine

from app.models.project import Project
from app.services.harness_sessions import _ProjectHarnessSession
from app.services.local_execution import project_autonomy_policy
from tests import test_local_runtime_api as runtime

runtime_client = runtime.runtime_client


def test_existing_projects_have_no_budget_on_upgrade():
    path = Path(__file__).parents[1] / "alembic/versions/065_project_job_budget.py"
    migration = run_path(str(path))
    with create_engine("sqlite://").begin() as db:
        db.exec_driver_sql("CREATE TABLE project_configs (id TEXT PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO project_configs VALUES ('old')")
        with Operations.context(MigrationContext.configure(db)):
            migration["upgrade"]()
            assert db.exec_driver_sql("SELECT id, resource_budget FROM project_configs").one() == ("old", None)
            migration["downgrade"]()
            assert db.exec_driver_sql("SELECT * FROM project_configs").one() == ("old",)


@pytest.mark.asyncio
async def test_project_job_budget_roundtrip_and_worker_request(runtime_client):
    client, factory = runtime_client
    headers = runtime._headers(await runtime._token(client, "researcher@atrium.local"))
    project = (await client.get("/api/v1/projects/", headers=headers)).json()[0]["id"]
    url = f"/api/v1/projects/{project}"
    budget = {"concurrent_jobs": 2, "core_hours": 17.5, "disk_bytes": 45*1024**3}

    async def patch(value):
        return await client.patch(url + "/config", headers=headers, json={"resource_budget": value})

    for bad in [{"core_hours": 0}, {"disk_bytes": -1}, {"concurrent_jobs": True},
                {"concurrent_jobs": 1.5}, {"gpu_grant": True}]:
        assert (await patch(bad)).status_code == 422
    saved = await patch(budget)
    assert saved.status_code == 200, saved.text
    assert (await client.get(url, headers=headers)).json()["config"]["resource_budget"] == budget

    async with factory() as db:
        policy = await project_autonomy_policy(db, await db.get(Project, project))
    assert policy.resource_budget == budget

    @asynccontextmanager
    async def waiting(*args, **kwargs):
        yield None

    send = AsyncMock()
    session = SimpleNamespace(
        alive=True, channel=SimpleNamespace(usable=True, send_line=send),
        _awaiting=waiting, _await_terminal=AsyncMock(return_value={}), binding=None,
        science_goal=None, legacy_approval_worker=False, legacy_research_worker=False,
    )
    _ProjectHarnessSession._authorize(session, policy)
    for op in ("turn", "answer", "run_unattended"):
        await _ProjectHarnessSession._rpc_locked(
            session, {"op": op, "request_id": op}, terminal_types=set(),
            on_progress=None, on_protocol_event=None, timeout_seconds=None)
        assert json.loads(send.await_args.args[0])["resource_budget"] == budget
    assert (await patch(None)).status_code == 200
    assert (await client.get(url, headers=headers)).json()["config"]["resource_budget"] is None
