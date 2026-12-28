"""Project storage ownership survives restarts without following a replaced address."""

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from app.config import settings
from app.models.project import Project
from app.services import project_deletion
from app.services.project_repository import (
    ProjectRepositoryError,
    WorkspaceCatalogueError,
    get_project_repository,
)
from tests.test_local_runtime_api import runtime_client  # noqa: F401
from tests.test_project_deletion_lifecycle import create


def _project(project_id="alpha", chosen=None):
    repo = get_project_repository()
    repo.initialize_project(
        project_id=project_id, name="Study", description=None,
        research_domain=None, owner_id="owner",
        root_folder=str(chosen) if chosen else None,
    )
    return repo, repo.project_path(project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra", ["personal.csv", "build/ignored.csv", "experiments/own.csv", "PROJECT.md"]
)
async def test_selected_directory_with_user_data_survives_delete_and_restart(
    runtime_client, tmp_path, monkeypatch, extra,  # noqa: F811
):
    monkeypatch.setattr(settings, "profile", "personal")
    client, factory = runtime_client
    chosen = tmp_path / "originally empty"
    chosen.mkdir()
    headers, pid = await create(client, "Personal", folder=chosen)
    file = chosen / extra
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("user-owned")
    response = await client.delete(f"/api/v1/projects/{pid}", headers=headers)
    assert response.status_code == 409, response.text
    assert file.read_text() == "user-owned"
    assert await project_deletion.resume_pending_deletions(factory) == []
    async with factory() as db:
        assert (await db.get(Project, pid)).deletion_requested_at is None
    assert file.read_text() == "user-owned"


@pytest.mark.asyncio
async def test_replaced_folder_blocks_restore_and_delete_until_the_original_returns(
    runtime_client, tmp_path, monkeypatch,  # noqa: F811
):
    monkeypatch.setattr(settings, "profile", "personal")
    client, _ = runtime_client
    chosen = tmp_path / "study"
    headers, pid = await create(client, "Study", folder=chosen)
    url = f"/api/v1/projects/{pid}"
    assert (await client.post(url + "/archive", headers=headers)).status_code == 200
    original = chosen.rename(tmp_path / "disconnected")
    # Even a byte-identical copy has a different filesystem identity.
    await asyncio.to_thread(shutil.copytree, original, chosen)
    before = (chosen / "project.yaml").read_bytes()
    assert (await client.post(url + "/restore", headers=headers)).status_code == 409
    with pytest.raises(project_deletion.ProtectedProjectFilesError):
        await asyncio.to_thread(project_deletion.remove_project_files, pid, [])
    assert (chosen / "project.yaml").read_bytes() == before
    replacement = chosen.rename(tmp_path / "copy")
    original.rename(chosen)
    assert (await client.post(url + "/restore", headers=headers)).status_code == 200
    assert (replacement / "project.yaml").read_bytes() == before


def test_missing_identity_does_not_license_recursive_residue_cleanup():
    _, root = _project()
    (root / "project.yaml").unlink()
    keep = root / "personal.csv"
    keep.write_text("keep")
    with pytest.raises(project_deletion.ProtectedProjectFilesError):
        project_deletion.remove_project_files("alpha", [])
    assert keep.read_text() == "keep"


@pytest.mark.parametrize("redirect", ["worktree_root", "workspace", "runtime", "other_session"])
def test_catalogue_cannot_redirect_ownership_or_share_runtime(redirect):
    repo, root = _project()
    _, other = _project("other")
    catalogue = repo.workspace_catalogue("alpha")
    first = catalogue.bind("first")
    second = catalogue.bind("second")
    assert first["workspace_id"] == second["workspace_id"] == "primary"
    assert first["runtime_path"] != second["runtime_path"]
    history = Path(second["runtime_path"]) / "history"
    history.write_bytes(b"second")
    data = catalogue.read()
    if redirect == "worktree_root":
        data["worktree_root"] = str(other)
    elif redirect == "workspace":
        data["workspaces"]["primary"]["path"] = str(other)
    else:
        data["sessions"]["first"]["runtime_path"] = (
            second["runtime_path"] if redirect == "other_session" else str(other)
        )
    catalogue.path.write_text(json.dumps(data))
    with pytest.raises((ProjectRepositoryError, WorkspaceCatalogueError)):
        catalogue.bind("first")
    with pytest.raises(project_deletion.ProtectedProjectFilesError):
        project_deletion.remove_project_files("alpha", [])
    assert history.read_bytes() == b"second"
    assert root.is_dir() and other.is_dir()
    assert not (other / ".research/workspace.json").exists()


def test_symlinked_runtime_parent_does_not_create_a_session_on_an_external_drive(tmp_path):
    repo, _ = _project()
    catalogue = repo.workspace_catalogue("alpha")
    catalogue.ensure()
    directory = repo.owned_worktrees("alpha")
    directory.mkdir(parents=True, exist_ok=True)
    external = tmp_path / "other-drive"
    external.mkdir()
    (directory / "runtime").symlink_to(external, target_is_directory=True)
    with pytest.raises(WorkspaceCatalogueError):
        catalogue.bind("first")
    assert not list(external.iterdir())


def test_chosen_root_deletion_checks_separate_branch_files(tmp_path):
    repo, root = _project(chosen=tmp_path / "chosen")
    catalogue = repo.workspace_catalogue("alpha")
    branch = catalogue.create(source_id="primary", title="branch")
    file = Path(branch["path"]) / "user-added.txt"
    file.write_text("personal note")
    with pytest.raises(project_deletion.ProtectedProjectFilesError):
        project_deletion.remove_project_files("alpha", [])
    assert file.read_text() == "personal note" and root.is_dir()


def test_recovering_an_address_does_not_grant_recursive_deletion(tmp_path):
    repo, original = _project()
    moved = original.rename(tmp_path / "recovered")
    checkout = moved / ".research/worktrees/old"
    checkout.parent.mkdir(parents=True)
    repo._git(moved, "worktree", "add", "-b", "session/old", str(checkout), "main")
    repo.adopt_project_location("alpha", [str(checkout)])
    assert repo.project_path("alpha") == moved
    with pytest.raises(project_deletion.ProtectedProjectFilesError):
        project_deletion.remove_project_files("alpha", [])
    assert moved.is_dir() and checkout.is_dir()


def test_external_git_checkout_is_not_an_implicit_session_workspace(tmp_path):
    repo, root = _project()
    other = tmp_path / "personal-checkout"
    repo._git(root, "worktree", "add", "-b", "session/outside", str(other), "main")
    personal = other / "personal.csv"
    personal.write_text("retain")
    catalogue = repo.workspace_catalogue("alpha")
    with pytest.raises(WorkspaceCatalogueError):
        catalogue.workspace("outside")
    with pytest.raises(WorkspaceCatalogueError):
        catalogue.ensure()
    assert personal.read_text() == "retain"
    assert not (other / ".research/workspace.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["clean", "personal", "copy", "pool", "pointer", "redirect"])
async def test_delete_verifies_uploaded_materials_in_a_chosen_folder(
    runtime_client, tmp_path, monkeypatch, variant,  # noqa: F811
):
    from app.services.harness_contract import materials_module

    monkeypatch.setattr(settings, "profile", "personal")
    client, _ = runtime_client
    root = tmp_path / "study"
    headers, pid = await create(client, "Study", folder=root)
    url = f"/api/v1/projects/{pid}"
    session = await client.post(url + "/sessions", headers=headers, json={"title": "Materials"})
    assert session.status_code == 201, session.text
    original = tmp_path / "samples.csv"
    original.write_bytes(b"sample,42\n")
    upload = await client.post(
        f"{url}/sessions/{session.json()['id']}/files", headers=headers,
        files={"file": (original.name, original.read_bytes(), "text/csv")},
    )
    assert upload.status_code == 201, upload.text
    record = upload.json()
    assert record["committed"]
    copy = root / record["path"]
    assert copy.read_bytes() == original.read_bytes()
    materials = materials_module()
    if variant == "personal":
        changed = copy.with_name("other.csv")
        changed.write_bytes(original.read_bytes())
    elif variant == "pointer":
        changed = copy.with_suffix(".csv.ref")
        changed.write_text("{}")
    elif variant in {"copy", "pool"}:
        digest = record["sha256"]
        changed = copy if variant == "copy" else (
            root / ".git" / materials.POOL_DIRNAME / digest[:2] / digest
        )
        changed.chmod(0o600)
        changed.write_bytes(b"sample,99\n")
    elif variant == "redirect":
        copy.unlink()
        copy.symlink_to(original)
        changed = copy
    before = changed.read_bytes() if variant != "clean" else None
    result = await client.delete(url, headers=headers)
    assert original.read_bytes() == b"sample,42\n"
    if variant == "clean":
        assert result.status_code == 204, result.text
        assert not root.exists()
    else:
        assert result.status_code == 409, result.text
        assert changed.read_bytes() == before


def test_preconfigured_worktree_junction_is_pinned_but_never_recursively_removed(tmp_path):
    repo = get_project_repository()
    allocation = repo._project_worktrees("alpha")
    allocation.parent.mkdir(parents=True, exist_ok=True)
    drive = tmp_path / "external"
    drive.mkdir()
    allocation.symlink_to(drive, target_is_directory=True)
    _, root = _project()
    catalogue = repo.workspace_catalogue("alpha")
    first = catalogue.bind("first")
    history = Path(first["runtime_path"]) / "history"
    history.write_text("keep")
    assert history.is_relative_to(drive)
    with pytest.raises(project_deletion.ProtectedProjectFilesError):
        project_deletion.remove_project_files("alpha", [])
    assert root.is_dir() and history.read_text() == "keep"
    original = drive.rename(tmp_path / "disconnected")
    drive.mkdir()
    with pytest.raises(ProjectRepositoryError):
        catalogue.bind("second")
    assert not list(drive.iterdir())
    assert (original / history.relative_to(drive)).read_text() == "keep"
