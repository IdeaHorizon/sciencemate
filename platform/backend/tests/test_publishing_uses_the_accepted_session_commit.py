"""Publishing reads immutable Session Git objects, never an editor's live bytes."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models.execution import SessionProjection
from app.services.project_repository import (
    GitProjectRepository,
    ProjectRepositoryError,
    get_project_repository,
    run_in_repository_thread,
)
from .test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401
from .test_the_catalog_endpoint_shows_the_paper import _worktree


async def _open_session(client, token):
    projects = await client.get("/api/v1/projects/", headers=_headers(token))
    assert projects.status_code == 200, projects.text
    project_id = projects.json()[0]["id"]
    branch = await client.post(f"/api/v1/projects/{project_id}/workspaces",
        headers=_headers(token), json={"title": "Explicit publishing alternative"})
    assert branch.status_code == 201, branch.text
    session = await client.post(f"/api/v1/projects/{project_id}/sessions",
        headers=_headers(token), json={"title": "Publish accepted research", "researchWorkspaceId": branch.json()["id"]})
    assert session.status_code == 201, session.text
    return project_id, session.json()["id"]


def _accepted_session(tmp_path):
    repo = GitProjectRepository(tmp_path / "repos", tmp_path / "worktrees")
    project = repo.initialize_project(
        project_id="accepted", name="Accepted bytes", description=None,
        research_domain=None, owner_id="owner",
    )
    branch = repo.workspace_catalogue("accepted").create(source_id="primary", title="Writing alternative")
    session = repo.ensure_session_workspace(
        project_id="accepted", session_id="session", base_commit=project.head_commit,
        title="Writing", created_by="owner", workspace_id=branch["id"],
    )
    root = Path(session.path)
    name = "paper/结果 [1].tex"
    (root / name).write_bytes(b"accepted A\n")
    accepted = repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="accepted-A", run_status="completed", workspace_prefix="paper",
        paths=[name], expected_head_commit=session.head_commit,
    ).commit_sha
    assert accepted
    return repo, project, root, name, accepted


def _publish(repo, project, name, **extra):
    return repo.publish_linear(
        project_id="accepted", session_id="session",
        expected_main_commit=project.head_commit, paths=[name],
        message="Publish accepted bytes", change_set_id="accepted-A", actor_id="owner",
        **extra,
    )


@pytest.mark.parametrize("live_edit", ["modified", "deleted", "external_symlink", "staged"])
def test_dirty_live_bytes_are_preserved_and_never_published(tmp_path, live_edit):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    path = root / name
    outside = tmp_path / "outside-secret.txt"
    outside.write_bytes(b"external bytes never accepted\n")
    if live_edit == "deleted":
        path.unlink()
    elif live_edit == "external_symlink":
        path.unlink()
        path.symlink_to(outside)
    else:
        path.write_bytes(b"uncheckpointed B\n")
        if live_edit == "staged":
            repo._git(root, "add", "--", name)
    before_status = repo._git(root, "status", "--porcelain")
    before_index = repo._git(root, "write-tree")

    published = _publish(repo, project, name)

    assert (Path(project.path) / name).read_bytes() == b"accepted A\n"
    assert repo._git(Path(project.path), "show", f"{published}:{name}") == "accepted A"
    assert repo.session_status("accepted", "session").head_commit == accepted
    assert repo._git(root, "status", "--porcelain") == before_status
    assert repo._git(root, "write-tree") == before_index
    if live_edit == "deleted":
        assert not path.exists()
    elif live_edit == "external_symlink":
        assert path.is_symlink() and path.resolve() == outside
    else:
        assert path.read_bytes() == b"uncheckpointed B\n"
    assert outside.read_bytes() == b"external bytes never accepted\n"
    # The same accepted operation is idempotent despite the still-dirty editor.
    assert _publish(repo, project, name) == published


def test_publication_preserves_the_explicit_workspace_head(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    _publish(repo, project, name)
    assert repo.session_status("accepted", "session").head_commit == accepted
    assert repo.session_status("accepted", "session").clean
    assert repo._git(Path(project.path), "rev-parse", f"refs/audit/sessions/session/{accepted}") == accepted


def test_pending_edit_uses_the_next_existing_checkpoint_without_implicit_commit(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    (root / name).write_bytes(b"uncheckpointed B\n")
    _publish(repo, project, name)
    assert repo.session_status("accepted", "session").head_commit == accepted
    checkpoint = repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="accepted-B", run_status="partial", workspace_prefix="paper",
        paths=[name], expected_head_commit=accepted,
    )
    assert checkpoint.commit_sha and checkpoint.commit_sha != accepted
    assert repo._git(root, "show", f"{checkpoint.commit_sha}:{name}") == "uncheckpointed B"
    assert (Path(project.path) / name).read_bytes() == b"accepted A\n"




def test_a_committed_deletion_is_published_without_touching_its_live_recreation(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    first = _publish(repo, project, name)
    (root / name).unlink()
    deleted = repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="accepted-delete", run_status="completed", workspace_prefix="paper",
        paths=[name], expected_head_commit=accepted,
    ).commit_sha
    (root / name).write_bytes(b"live recreated B\n")
    second = repo.publish_linear(
        project_id="accepted", session_id="session", expected_main_commit=first,
        expected_session_commit=deleted, paths=[name], message="Publish deletion",
        change_set_id="accepted-delete", actor_id="owner",
    )
    assert not (Path(project.path) / name).exists()
    assert repo._git(Path(project.path), "ls-tree", second, "--", name) == ""
    assert (root / name).read_bytes() == b"live recreated B\n"
    assert repo.session_status("accepted", "session").head_commit == deleted


def test_expected_session_commit_cannot_adopt_a_later_checkpoint(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    (root / name).write_bytes(b"checkpoint B\n")
    later = repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="accepted-B", run_status="completed", workspace_prefix="paper",
        paths=[name], expected_head_commit=accepted,
    ).commit_sha
    with pytest.raises(ProjectRepositoryError, match="Session Git head changed"):
        _publish(repo, project, name, expected_session_commit=accepted)
    assert repo.status("accepted").head_commit == project.head_commit
    assert repo.session_status("accepted", "session").head_commit == later
    assert not (Path(project.path) / name).exists()


def test_main_compare_and_swap_still_refuses_a_changed_project(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    canonical = Path(project.path)
    (canonical / "MEMORY.md").write_text("main advanced\n")
    repo._git(canonical, "add", "MEMORY.md")
    repo._git(canonical, "commit", "-m", "Independent project update")
    main = repo.status("accepted").head_commit
    with pytest.raises(ProjectRepositoryError, match="Project Git head changed"):
        _publish(repo, project, name)
    assert repo.status("accepted").head_commit == main
    assert repo.session_status("accepted", "session").head_commit == accepted


@pytest.mark.parametrize("kind", ["executable", "symlink"])
def test_published_git_mode_and_blob_are_from_the_accepted_tree(tmp_path, kind):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    target = root / name
    if kind == "executable":
        target.chmod(0o755)
    else:
        target.unlink()
        target.symlink_to("accepted-source.tex")
    # Git-native accepted source commits can include modes that a node's
    # checkpoint API does not itself create (notably symlinks).
    repo._git(root, "add", "--", name)
    repo._git(root, "commit", "-m", "Accepted mode")
    accepted = repo._git(root, "rev-parse", "HEAD")
    if kind == "executable":
        target.chmod(0o644)
    else:
        target.unlink()
        target.write_bytes(b"different live regular file\n")
    _publish(repo, project, name)
    canonical = Path(project.path) / name
    if kind == "executable":
        assert canonical.stat().st_mode & 0o111
        assert canonical.read_bytes() == b"accepted A\n"
    else:
        assert canonical.is_symlink()
        assert os.readlink(canonical) == "accepted-source.tex"
    assert repo._git(Path(project.path), "ls-tree", "HEAD", "--", name) == repo._git(root, "ls-tree", accepted, "--", name)


async def _checkpoint_http(repo, project_id, session_id, root, value, *, expected_head=None):
    name = "paper/main.tex"
    (root / name).write_text(value)
    status = await run_in_repository_thread(repo.session_status, project_id, session_id)
    checkpoint = await run_in_repository_thread(
        repo.checkpoint_session_workspace, project_id=project_id, session_id=session_id,
        node_type="writing", run_id="accepted-A", run_status="completed",
        workspace_prefix="paper", paths=[name], expected_head_commit=expected_head or status.head_commit,
    )
    return name, checkpoint.commit_sha


@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.asyncio
async def test_normal_publish_api_reports_the_actual_session_head(runtime_client, dirty):
    client, factory = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)
    repo = get_project_repository()
    root = await _worktree(project_id, session_id)
    name, accepted = await _checkpoint_http(repo, project_id, session_id, root, "accepted A\n")
    if dirty:
        (root / name).write_text("uncheckpointed B\n")
    response = await client.post(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/publish",
        headers=_headers(token), json={"message": "Publish checkpoint A"},
    )
    assert response.status_code == 200, response.text
    response.json()["commitSha"]
    assert (repo.project_path(project_id) / name).read_text() == "accepted A\n"
    actual = await run_in_repository_thread(repo.session_status, project_id, session_id)
    assert actual.head_commit == accepted
    assert (root / name).read_text() == ("uncheckpointed B\n" if dirty else "accepted A\n")
    async with factory() as db:
        projection = (await db.execute(select(SessionProjection).where(
            SessionProjection.session_id == session_id,
        ))).scalar_one()
        assert projection.git_head_commit_sha == actual.head_commit


@pytest.mark.asyncio
async def test_publish_api_keeps_acl_and_real_conflict_checks(runtime_client):
    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)
    repo = get_project_repository()
    root = await _worktree(project_id, session_id)
    name, accepted = await _checkpoint_http(repo, project_id, session_id, root, "session A\n")
    initial_main = (await run_in_repository_thread(repo.status, project_id)).head_commit
    outsider = await _token(client, "outsider@other.local")
    denied = await client.post(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/publish",
        headers=_headers(outsider), json={"message": "Not authorized"},
    )
    assert denied.status_code in {403, 404}, denied.text
    assert (await run_in_repository_thread(repo.status, project_id)).head_commit == initial_main
    canonical = repo.project_path(project_id)
    (canonical / name).write_text("independent main B\n")
    await run_in_repository_thread(repo._git, canonical, "add", "--", name)
    await run_in_repository_thread(repo._git, canonical, "commit", "-m", "Independent main B")
    main = (await run_in_repository_thread(repo.status, project_id)).head_commit
    conflict = await client.post(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/publish",
        headers=_headers(token), json={"message": "Conflicting publish"},
    )
    assert conflict.status_code == 409, conflict.text
    assert (await run_in_repository_thread(repo.status, project_id)).head_commit == main
    assert (canonical / name).read_text() == "independent main B\n"
    assert (await run_in_repository_thread(repo.session_status, project_id, session_id)).head_commit == accepted


@pytest.mark.asyncio
async def test_publish_api_binds_the_session_head_from_its_original_change_view(runtime_client, monkeypatch):
    from app.services import session_changes

    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)
    repo = get_project_repository()
    root = await _worktree(project_id, session_id)
    name, accepted = await _checkpoint_http(repo, project_id, session_id, root, "accepted A\n")
    main = (await run_in_repository_thread(repo.status, project_id)).head_commit
    original_read = session_changes.read_session_changes

    async def change_head_after_read(pid, projection):
        view = await original_read(pid, projection)
        assert view.head_commit == accepted
        await _checkpoint_http(repo, project_id, session_id, root, "new accepted B\n")
        return view

    monkeypatch.setattr(session_changes, "read_session_changes", change_head_after_read)
    response = await client.post(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/publish",
        headers=_headers(token), json={"message": "Original A selection"},
    )
    assert response.status_code == 409, response.text
    assert (await run_in_repository_thread(repo.status, project_id)).head_commit == main
    assert not (repo.project_path(project_id) / name).exists()
    assert (root / name).read_text() == "new accepted B\n"


@pytest.mark.parametrize("other_main_edit", [False, True])
@pytest.mark.asyncio
async def test_checkpoint_after_dirty_publish_can_publish_again_except_for_real_main_conflict(
    runtime_client, other_main_edit,
):
    client, factory = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)
    repo = get_project_repository()
    root = await _worktree(project_id, session_id)
    name, accepted = await _checkpoint_http(repo, project_id, session_id, root, "accepted A\n")
    async with factory() as db:
        before = (await db.execute(select(SessionProjection).where(
            SessionProjection.session_id == session_id,
        ))).scalar_one()
        original_base = before.git_base_commit_sha
    (root / name).write_text("uncheckpointed B\n")
    endpoint = f"/api/v1/projects/{project_id}/sessions/{session_id}/publish"
    first = await client.post(endpoint, headers=_headers(token), json={"message": "Publish A"})
    assert first.status_code == 200, first.text
    assert (await run_in_repository_thread(repo.session_status, project_id, session_id)).head_commit == accepted
    canonical = repo.project_path(project_id)
    assert (canonical / name).read_text() == "accepted A\n"
    if other_main_edit:
        (canonical / name).write_text("another author's C\n")
        await run_in_repository_thread(repo._git, canonical, "add", "--", name)
        await run_in_repository_thread(repo._git, canonical, "commit", "-m", "Other author")
    async with factory() as db:
        projection = (await db.execute(select(SessionProjection).where(
            SessionProjection.session_id == session_id,
        ))).scalar_one()
        assert projection.git_base_commit_sha == original_base
        assert projection.git_head_commit_sha == accepted
        # Same DB expectation and original checkpoint boundary as
        # local_execution's workspace_checkpoint_requested handler.
        _, checkpoint_b = await _checkpoint_http(
            repo, project_id, session_id, root, "uncheckpointed B\n",
            expected_head=projection.git_head_commit_sha,
        )
        projection.git_head_commit_sha = checkpoint_b
        await db.commit()
    second = await client.post(endpoint, headers=_headers(token), json={"message": "Publish B"})
    assert second.status_code == (409 if other_main_edit else 200), second.text
    assert (canonical / name).read_text() == ("another author's C\n" if other_main_edit else "uncheckpointed B\n")
    assert checkpoint_b and checkpoint_b != accepted
    async with factory() as db:
        projection = (await db.execute(select(SessionProjection).where(
            SessionProjection.session_id == session_id,
        ))).scalar_one()
        assert projection.git_base_commit_sha == original_base
        actual = await run_in_repository_thread(repo.session_status, project_id, session_id)
        assert projection.git_head_commit_sha == actual.head_commit


def _conflicts(repo):
    return (set(repo.changed_paths("accepted", "session"))
            & set(repo.paths_changed_on_main_since("accepted", "session"))
            & set(repo.paths_differing_from_main("accepted", "session")))


@pytest.mark.parametrize("bad_mapping", ["missing", "invalid", "nonancestor", "other_session", "duplicate", "not_on_main", "body_only"])
def test_unbound_publication_labels_never_clear_real_conflicts(tmp_path, bad_mapping):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    canonical = Path(project.path)
    (canonical / name).write_bytes(b"accepted A\n")
    source = accepted
    sid = "session"
    if bad_mapping == "missing":
        source = "f" * 40
    elif bad_mapping == "invalid":
        source = "HEAD"
    elif bad_mapping == "nonancestor":
        source = repo._git(canonical, "commit-tree", f"{accepted}^{{tree}}", "-m", "Unrelated root")
    elif bad_mapping == "other_session":
        sid = "another-session"
    trailers = f"Change-Set-ID: map\nSession-ID: {sid}\nSession-Source-Commit: {source}"
    if bad_mapping == "duplicate":
        trailers += f"\nSession-Source-Commit: {source}"
    repo._git(canonical, "add", "--", name)
    if bad_mapping == "not_on_main":
        tree = repo._git(canonical, "write-tree")
        orphaned_publication = repo._git(
            canonical, "commit-tree", tree, "-p", "HEAD", "-m", "Detached publication", "-m", trailers,
        )
        assert orphaned_publication
        repo._git(canonical, "commit", "-m", "Main has A without a publication mapping")
    elif bad_mapping == "body_only":
        repo._git(canonical, "commit", "-m", f"Body labels\n\n{trailers}\n\nUnrelated final paragraph.")
    else:
        repo._git(canonical, "commit", "-m", "Unbound mapping", "-m", trailers)
    (root / name).write_bytes(b"accepted B\n")
    repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="accepted-B", run_status="completed", workspace_prefix="paper",
        paths=[name], expected_head_commit=accepted,
    )
    assert _conflicts(repo) == {name}


def test_partial_publication_does_not_hide_other_accepted_files(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    unselected = "paper/not-yet-published.tex"
    (root / unselected).write_bytes(b"accepted X\n")
    accepted = repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="accepted-X", run_status="completed", workspace_prefix="paper",
        paths=[unselected], expected_head_commit=accepted,
    ).commit_sha
    (root / name).write_bytes(b"uncheckpointed B\n")
    published = _publish(repo, project, name)
    assert repo.changed_paths("accepted", "session") == [unselected]
    repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="accepted-B", run_status="completed", workspace_prefix="paper",
        paths=[name], expected_head_commit=accepted,
    )
    assert set(repo.changed_paths("accepted", "session")) == {name, unselected}
    assert _conflicts(repo) == set()
    repo.publish_linear(
        project_id="accepted", session_id="session", expected_main_commit=published,
        paths=repo.changed_paths("accepted", "session"), message="Publish B and remaining X",
        change_set_id="B-X", actor_id="owner",
    )
    assert (Path(project.path) / name).read_bytes() == b"uncheckpointed B\n"
    assert (Path(project.path) / unselected).read_bytes() == b"accepted X\n"


def test_reverting_a_previously_published_file_is_still_a_new_session_change(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    (root / name).unlink()
    published = _publish(repo, project, name)
    deleted = repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="revert-published-A", run_status="completed", workspace_prefix="paper",
        paths=[name], expected_head_commit=accepted,
    ).commit_sha
    # HEAD's tree now matches the original branch point for this file. The
    # accepted publication source, rather than that old merge-base, reveals it.
    assert repo.changed_paths("accepted", "session") == [name]
    assert _conflicts(repo) == set()
    repo.publish_linear(
        project_id="accepted", session_id="session", expected_main_commit=published,
        expected_session_commit=deleted, paths=[name], message="Publish intentional revert",
        change_set_id="intentional-revert", actor_id="owner",
    )
    assert not (Path(project.path) / name).exists()


def test_renaming_a_previously_published_file_includes_its_original_deletion(tmp_path):
    repo, project, root, name, accepted = _accepted_session(tmp_path)
    renamed = "paper/renamed.tex"
    (root / name).rename(root / renamed)
    published = _publish(repo, project, name)
    checkpoint = repo.checkpoint_session_workspace(
        project_id="accepted", session_id="session", node_type="writing",
        run_id="rename-published-A", run_status="completed", workspace_prefix="paper",
        paths=[name, renamed], expected_head_commit=accepted,
    ).commit_sha
    assert set(repo.changed_paths("accepted", "session")) == {name, renamed}
    assert _conflicts(repo) == set()
    repo.publish_linear(
        project_id="accepted", session_id="session", expected_main_commit=published,
        expected_session_commit=checkpoint, paths=repo.changed_paths("accepted", "session"),
        message="Publish rename", change_set_id="rename-A", actor_id="owner",
    )
    assert not (Path(project.path) / name).exists()
    assert (Path(project.path) / renamed).read_bytes() == b"accepted A\n"


@pytest.mark.asyncio
async def test_main_update_after_conflict_observation_is_not_silently_adopted(runtime_client, monkeypatch):
    from app.services import session_changes

    client, _ = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)
    repo = get_project_repository()
    root = await _worktree(project_id, session_id)
    name, accepted = await _checkpoint_http(repo, project_id, session_id, root, "accepted A\n")
    canonical = repo.project_path(project_id)
    original_read = session_changes.read_session_changes

    async def change_main_after_read(pid, projection):
        view = await original_read(pid, projection)
        assert not view.has_conflicts
        (canonical / name).write_text("concurrent other author's B\n")
        await run_in_repository_thread(repo._git, canonical, "add", "--", name)
        await run_in_repository_thread(repo._git, canonical, "commit", "-m", "Concurrent other author")
        return view

    monkeypatch.setattr(session_changes, "read_session_changes", change_main_after_read)
    response = await client.post(
        f"/api/v1/projects/{project_id}/sessions/{session_id}/publish",
        headers=_headers(token), json={"message": "Publish original selection"},
    )
    assert response.status_code == 409, response.text
    assert (canonical / name).read_text() == "concurrent other author's B\n"
    assert (await run_in_repository_thread(repo.session_status, project_id, session_id)).head_commit == accepted
