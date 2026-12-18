"""Worker account identity and legacy proposal privacy on the platform bridge."""

from __future__ import annotations

import json
import subprocess

import pytest

import platform_runtime as pr
from core.memory_preferences import Inbox
from core.state import State
from shared.tools.library.profile_tools import _propose_profile_update


def worker(tmp_path, monkeypatch):
    home = tmp_path / "users" / "alice"
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(home))
    monkeypatch.setattr("core.platform_services.bind_worker", lambda **kw: None)
    work = tmp_path / "branch"
    (work / ".research").mkdir(parents=True)
    (work / ".research/workspace.json").write_text(
        json.dumps({"workspace_id": "branch", "project_id": "p"})
    )
    git = ["git", "-C", str(work), "-c", "user.email=test@example.org", "-c", "user.name=Test"]
    for args in (["init", "-qb", "main"], ["add", ".research"], ["commit", "-qm", "test"]):
        subprocess.run([*git, *args], check=True)
    session = pr.PlatformSession(
        dict(request_id="init", project_id="p", session_id="s", tenant_id="t", home_dir=home),
        lambda *a, **kw: None,
    )
    session.state = State.new(
        "_orchestrator",
        tmp_path / "runs",
        project_id="p",
        session_id="s",
        tenant_id="t",
        project_worktree=work,
    )
    session.state.hook_state["_user_utterances"] = ["Please remember this across all projects."]
    return session


def turn(actor, run="r"):
    return {"op": "turn", "app_binding": {"run_id": run, "session_id": "s", "user_id": actor}}


async def propose(state):
    return await _propose_profile_update(
        state,
        scope="user",
        section="## Reporting",
        new_content="Always give sample size.",
        reasoning="Explicit personal preference",
    )


@pytest.mark.asyncio
async def test_managed_turn_to_owner_inbox_and_sync(tmp_path, monkeypatch):
    session = worker(tmp_path, monkeypatch)
    pr._apply_request_scope(session, turn("alice"))
    pr._apply_request_scope(session, {"op": "sync"})
    assert session.state.actor_id == session.state.hook_state["approval_principal"] == "alice"
    result = await propose(session.state)
    assert result["status"] == "success" and not result["effective"]
    profile = session.home_dir / "user/PROFILE.md"
    assert Inbox(profile, "alice").pending()[0]["id"] == result["proposal_id"]
    assert not Inbox(profile, "bob").pending()
    assert not profile.exists()
    assert not list(session.state.project_worktree.rglob("kb_proposals.jsonl"))
    with pytest.raises(pr.RequestError):
        pr._apply_request_scope(session, {**turn("bob"), "op": "sync"})
    assert session.state.actor_id == "alice"


@pytest.mark.parametrize(
    "bad",
    [
        turn("bob", "r2"),
        turn(""),
        turn(None),
        turn(3),
        {"op": "turn"},
        {"op": "answer", "app_binding": {"user_id": "alice", "session_id": "s2"}},
    ],
)
@pytest.mark.asyncio
async def test_unbound_or_switched_turn_cannot_inherit_private_authority(
    tmp_path, monkeypatch, bad
):
    session = worker(tmp_path, monkeypatch)
    pr._apply_request_scope(session, turn("alice"))
    with pytest.raises(pr.RequestError):
        pr._apply_request_scope(session, bad)
    assert not session.state.actor_id
    assert not session.state.hook_state.get("approval_principal")
    assert (await propose(session.state))["error"] == "personal_identity_required"
    assert not (session.home_dir / "user/personal-drafts").exists()
    pr._apply_request_scope(session, turn("alice", "r3"))
    assert session.state.actor_id == "alice"


def test_worker_wont_accept_wrong_first_principal(tmp_path, monkeypatch):
    s = worker(tmp_path, monkeypatch)
    with pytest.raises(pr.RequestError):
        pr._apply_request_scope(s, turn("bob"))
    assert not s.state.actor_id and not s._app_binding


def test_legacy_profile_drafts_are_hidden_before_pagination(tmp_path):
    project = tmp_path / "projects" / "p"
    project.mkdir(parents=True)
    queue = project / "kb_proposals.jsonl"
    rows = [
        dict(id="private", proposal_type="profile_update", status="pending", reasoning="private"),
        dict(id="visible", proposal_type="project_update", status="pending"),
    ]
    queue.write_text("".join(json.dumps(row) + "\n" for row in rows))
    original = queue.read_bytes()
    response = pr.run_kb_query(
        dict(home_dir=str(tmp_path), project_id="p", entity="proposals", limit=1)
    )
    assert [r["id"] for r in response["records"]] == ["visible"]
    assert "private" not in json.dumps(response)
    assert original == queue.read_bytes()


@pytest.mark.asyncio
async def test_legacy_worker_without_binding_cannot_author_personal_memory(tmp_path, monkeypatch):
    session = worker(tmp_path, monkeypatch)
    pr._apply_request_scope(session, {"op": "turn"})
    assert not session.state.actor_id
    assert not session.state.hook_state.get("approval_principal")
    assert (await propose(session.state))["error"] == "personal_identity_required"
