"""Exercise the real catalogue, branches, upload vault and failure boundaries."""

from io import BytesIO
from pathlib import Path

import pytest

from app.services import research_workspaces as ws
from app.services.harness_contract import materials_module
from app.services.project_repository import GitProjectRepository, ResearchWorkspaceConflictError

NAME = "station.csv"


@pytest.fixture
def catalogue(tmp_path):
    repo = GitProjectRepository(tmp_path / "repositories", tmp_path / "worktrees")
    repo.initialize_project(
        project_id="p", name="Research", description=None, research_domain=None, owner_id="owner"
    )
    cat = repo.workspace_catalogue("p")
    cat.register_automatic("chat")
    return cat


def original(cat):
    cat.bind("old", "primary")
    item, _ = cat.repository.add_session_material(
        "p", "old", filename=NAME, stream=BytesIO(b"old"), uploaded_by="owner"
    )
    return item.sha256


def stage(cat, name=NAME, content=b"new"):
    _, upload_id = cat.repository.stage_material(
        "p", "chat", filename=name, stream=BytesIO(content), uploaded_by="owner",
        note="", max_bytes=None,
    )
    return upload_id


def choose(*ids, reused=(), **extras):
    return {
        "uploads": list(ids),
        "reused": list(reused),
        "current": None,
        "actor_id": "owner",
        "command_id": "msg",
        "objective": "independent analysis",
        **extras,
    }


def create(cat, selection, *, fork=False):
    kwargs = dict(title="Study", request_id="msg", session_id="chat", selection=selection)
    if fork:
        return cat.create(**kwargs, source_id="primary")
    return cat.create_empty(**kwargs, owner_id="owner", lang="en")


def branches(cat):
    return cat.repository._git(cat.root, "branch", "--list", "workspace/*")


def test_fork_preflights_names_before_snapshot(catalogue, monkeypatch):
    cat = catalogue
    original(cat)
    uploaded = stage(cat)
    before = cat.read()
    monkeypatch.setattr(cat, "_assert_snapshot_safe", lambda *_: pytest.fail("unexpected snapshot"))
    with pytest.raises(materials_module().MaterialNameConflictError):
        create(cat, choose(uploaded), fork=True)
    assert cat.read() == before
    assert not branches(cat)
    assert (cat.root / "sources" / NAME).read_bytes() == b"old"


@pytest.mark.parametrize("fork", [True, False])
def test_explicit_versions_survive_retry(catalogue, fork):
    cat = catalogue
    digest = original(cat)
    uploaded = stage(cat)
    selection = choose(
        uploaded,
        upload_aliases={uploaded: "new.csv"},
        reused=[] if fork else [[NAME, "primary", digest, "control.csv"]],
    )
    study = create(cat, selection, fork=fork)
    assert create(cat, selection, fork=fork)["id"] == study["id"]
    data = cat.read()
    assert len(data["workspaces"]) == 2
    assert data["sessions"]["chat"]["workspace_id"] == study["id"] != "primary"
    assert not data["automatic"]["chat"]["uploads"]
    files = Path(study["path"]) / "sources"
    assert (files / "new.csv").read_bytes() == b"new"
    assert (files / (NAME if fork else "control.csv")).read_bytes() == b"old"
    assert (files / NAME).exists() == fork
    assert not (cat.root / "sources/new.csv").exists()
    assert (cat.root / "sources" / NAME).read_bytes() == b"old"


def test_collision_in_new_batch_never_creates_or_consumes(catalogue):
    cat = catalogue
    digest = original(cat)
    uploaded = stage(cat)
    before = cat.read()
    with pytest.raises(materials_module().MaterialNameConflictError):
        create(cat, choose(uploaded, reused=[[NAME, "primary", digest]]))
    assert cat.read() == before
    assert not branches(cat)


def test_reuse_verifies_actual_source_not_just_shared_pool(catalogue):
    cat = catalogue
    digest = original(cat)
    before = cat.read()
    source = cat.root / "sources" / NAME
    source.chmod(0o600)
    source.write_bytes(b"modified")
    with pytest.raises(materials_module().MaterialError):
        create(cat, choose(reused=[[NAME, "primary", digest, "control.csv"]]))
    assert cat.read() == before
    assert not branches(cat)
    assert source.read_bytes() == b"modified"


@pytest.mark.parametrize("alias", ["../bad.csv", "nested/path", ".secret", "pointer.ref", ""])
def test_invalid_alias_cannot_claim_primary(catalogue, alias):
    cat = catalogue
    uploaded = stage(cat)
    before = cat.read()
    with pytest.raises(materials_module().MaterialError):
        create(cat, choose(uploaded, upload_aliases={uploaded: alias}))
    assert cat.read() == before
    assert not (cat.root / "sources" / NAME).exists()


def test_failure_after_first_place_preserves_unrelated_files(catalogue, monkeypatch):
    cat = catalogue
    original(cat)
    uploads = [stage(cat, "a.csv"), stage(cat, "b.csv")]
    before = cat.read()
    materials = materials_module()
    place = materials.place

    def interrupt(root, name, *args, **kwargs):
        if name == "b.csv":
            raise OSError("disk full")
        return place(root, name, *args, **kwargs)

    monkeypatch.setattr(materials, "place", interrupt)
    with pytest.raises(OSError, match="disk full"):
        cat.bind("chat", "primary", selection=choose(*uploads))
    assert cat.read() == before
    assert (cat.root / "sources" / NAME).read_bytes() == b"old"
    assert not list((cat.root / "sources").glob("[ab].csv*"))


@pytest.mark.parametrize("mode", ["primary", "fork", "use"])
def test_failed_catalogue_publish_does_not_leave_research(catalogue, monkeypatch, mode):
    cat = catalogue
    if mode != "primary":
        original(cat)
    uploaded = stage(cat, "new.csv")
    before = cat.read()
    git = cat.repository._git
    revision = git(cat.root, "rev-parse", "HEAD")
    if mode == "use":
        unrelated = cat.root / "notes/keep.md"
        unrelated.write_text("pending user changes")
        git(cat.root, "add", "notes/keep.md")
    old = ws._atomic_json

    def fail_catalogue(path, value):
        if path == cat.path and "chat" in value["sessions"]:
            raise OSError("failed catalogue publication")
        old(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(ws, "_atomic_json", fail_catalogue)
        with pytest.raises(OSError, match="failed catalogue publication"):
            if mode == "use":
                cat.bind("chat", "primary", selection=choose(uploaded))
            else:
                create(cat, choose(uploaded), fork=mode == "fork")
    assert cat.read() == before
    assert not branches(cat)
    assert git(cat.root, "rev-parse", "HEAD") == revision
    assert not list((cat.root / "sources").glob("new.csv*"))
    assert git(cat.root, "status", "--porcelain", "--", "sources") == ""
    if mode == "primary":
        assert create(cat, choose(uploaded))["id"] == "primary"
    if mode == "use":
        assert git(cat.root, "diff", "--cached", "--name-only") == "notes/keep.md"
        assert unrelated.read_text() == "pending user changes"


def test_stale_binding_cannot_publish_fork(catalogue):
    cat = catalogue
    original(cat)
    cat.bind("chat", "primary")
    before = cat.read()
    with pytest.raises(ResearchWorkspaceConflictError):
        create(cat, choose(), fork=True)
    assert cat.read() == before
    assert not branches(cat)


def test_only_selected_upload_id_is_consumed(catalogue):
    cat = catalogue
    first = stage(cat, content=b"ignored")
    second = stage(cat, content=b"selected")
    assert first != second
    study = create(cat, choose(second))
    pending = cat.read()["automatic"]["chat"]["uploads"]
    assert {v["id"] for v in pending.values()} == {first}
    assert (Path(study["path"]) / "sources" / NAME).read_bytes() == b"selected"


def test_binding_rechecks_upload_owner(catalogue):
    cat = catalogue
    selected = stage(cat)
    before = cat.read()
    with pytest.raises(materials_module().MaterialError):
        create(cat, choose(selected, actor_id="unrelated"))
    assert cat.read() == before
    assert not (cat.root / "sources" / NAME).exists()


def test_legacy_name_keyed_upload_can_be_applied(catalogue):
    cat = catalogue
    selected = stage(cat)
    data = cat.read()
    receipt = data["automatic"]["chat"]["uploads"][selected]
    receipt.pop("name")
    data["automatic"]["chat"]["uploads"] = {NAME: receipt}
    ws._atomic_json(cat.path, data)
    study = create(cat, choose(selected))
    assert (Path(study["path"]) / "sources" / NAME).read_bytes() == b"new"
    assert not cat.read()["automatic"]["chat"]["uploads"]
