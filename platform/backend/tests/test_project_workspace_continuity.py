"""Real Git: conversations share current research; branches and evidence survive."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.services.project_repository import GitProjectRepository


@pytest.fixture
def repository(tmp_path):
    repo = GitProjectRepository(tmp_path / "repositories", tmp_path / "worktrees")
    repo.initialize_project(
        project_id="p", name="Research", description=None, research_domain=None, owner_id="owner"
    )
    return repo


def attach(repo, session, workspace_id=None):
    return repo.ensure_session_workspace(
        project_id="p",
        session_id=session,
        base_commit=repo.status("p").head_commit,
        title=session,
        created_by="owner",
        workspace_id=workspace_id,
    )


def checkpoint(repo, session, content, *, expected=None, status="completed"):
    workspace = repo.session_status("p", session)
    path = Path(workspace.path) / "plan" / "plan.md"
    path.write_text(content)
    return repo.checkpoint_session_workspace(
        project_id="p",
        session_id=session,
        node_type="hypothesis",
        run_id="r-" + session,
        run_status=status,
        workspace_prefix="plan",
        paths=["plan/plan.md"],
        expected_head_commit=expected or workspace.head_commit,
    )


def test_new_chat_attaches_current_research_without_publication(repository):
    first = attach(repository, "first")
    saved = checkpoint(repository, "first", "current plan v26", status="cancelled")
    second = attach(repository, "second")
    assert first.path == second.path == str(repository.project_path("p"))
    assert second.workspace_id == first.workspace_id == "primary"
    assert second.head_commit == saved.commit_sha
    assert (Path(second.path) / "plan/plan.md").read_text() == "current plan v26"
    assert repository.session_runtime_path("p", "first") != repository.session_runtime_path(
        "p", "second"
    )
    assert not any(
        "session/" in line
        for line in repository._git(repository.project_path("p"), "branch").splitlines()
    )


def test_checkpoint_authority_follows_workspace_not_chat(repository):
    first = attach(repository, "first")
    attach(repository, "second")
    checkpoint(repository, "first", "first update")
    saved = checkpoint(repository, "second", "second update", expected=first.head_commit)
    assert saved.commit_sha
    body = repository._git(Path(first.path), "log", "-1", "--format=%B")
    assert "Workspace-ID: primary" in body and "Session-ID: second" in body


def test_isolation_is_explicit_and_multiple_chats_can_use_one_branch(repository):
    attach(repository, "first")
    checkpoint(repository, "first", "current plan")
    branch = repository.workspace_catalogue("p").create(source_id="primary", title="Alternative")
    a = attach(repository, "a", branch["id"])
    b = attach(repository, "b", branch["id"])
    checkpoint(repository, "a", "alternative plan")
    assert a.path == b.path and a.path != str(repository.project_path("p"))
    assert (Path(b.path) / "plan/plan.md").read_text() == "alternative plan"
    assert (repository.project_path("p") / "plan/plan.md").read_text() == "current plan"


def test_save_and_publish_are_independent_revisions(repository):
    workspace = attach(repository, "first")
    checkpoint(repository, "first", "draft plan")
    assert repository.changed_paths("p", "first") == ["plan/plan.md"]
    commit = repository.publish_linear(
        project_id="p",
        session_id="first",
        expected_main_commit=repository.status("p").head_commit,
        paths=["plan/plan.md"],
        message="Publish reviewed research",
        change_set_id="delivery-1",
        actor_id="owner",
    )
    assert repository.changed_paths("p", "first") == []
    assert repository.session_status("p", "first").base_commit == commit
    assert (Path(workspace.path) / "plan/plan.md").read_text() == "draft plan"


def test_session_change_read_checks_status_once_and_does_not_cache_it(repository, monkeypatch):
    from app.models.execution import SessionProjection
    from app.services import project_repository, session_changes

    workspace = attach(repository, "first")
    session = SessionProjection(session_id="first", git_branch=workspace.branch)
    monkeypatch.setattr(project_repository, "get_project_repository", lambda: repository)
    calls = []
    git = repository._git

    def count(root, command, *args, **kwargs):
        calls.append(command)
        return git(root, command, *args, **kwargs)

    monkeypatch.setattr(repository, "_git", count)
    clean = session_changes._read_session_changes("p", session)
    assert clean.worktree_clean and clean.changed_paths == ()
    assert calls.count("status") == 1 and "diff" not in calls

    saved = checkpoint(repository, "first", "draft")
    (Path(workspace.path) / "plan/plan.md").write_text("pending edits")
    calls.clear()
    updated = session_changes._read_session_changes("p", session)
    assert not updated.worktree_clean and updated.head_commit == saved.commit_sha
    assert updated.changed_paths == ("plan/plan.md",) and not updated.has_conflicts
    assert calls.count("status") == 1 and calls.count("diff") == 1


def test_session_conflict_compares_the_observed_head_even_if_the_branch_moves(repository):
    attach(repository, "first")
    branch = repository.workspace_catalogue("p").create(source_id="primary", title="Alternative")
    attach(repository, "alternate", branch["id"])
    checkpoint(repository, "first", "main")
    checkpoint(repository, "alternate", "different")
    observed = repository.session_status("p", "alternate")
    checkpoint(repository, "alternate", "main")
    current = repository.session_status("p", "alternate")
    assert repository.session_paths_and_conflicts(observed) == (["plan/plan.md"], ["plan/plan.md"])
    assert repository.session_paths_and_conflicts(current) == (["plan/plan.md"], [])


def legacy(repo, session, *, plan=None):
    root = repo.worktree_root / "p" / session
    root.parent.mkdir(parents=True, exist_ok=True)
    repo._git(
        repo.project_path("p"), "worktree", "add", "-b", "session/" + session, str(root), "main"
    )
    if plan is not None:
        (root / "plan/plan.md").write_text(plan)
    return root


def test_adoption_preserves_dirty_evidence_versions_and_conversation_runtime(repository):
    old = legacy(repository, "old", plan="unpublished plan v26")
    artifacts = old / "plan/artifacts"
    artifacts.mkdir(exist_ok=True)
    record = {
        "type": "pre_registration",
        "name": "Protocol",
        "version": 14,
        "content": "frozen protocol",
        "metadata": {"frozen": True},
        "provenance": {"produced_by_run_id": "original-experiment"},
    }
    original = json.dumps(record).encode()
    (artifacts / "pre_registration__Protocol.json").write_bytes(original)
    history = artifacts / ".versions"
    history.mkdir()
    (history / "pre_registration__Protocol@v13.json").write_text('{"version":13}')
    runtime = old / ".research/runtime/runs/orchestrator__p__session__old"
    runtime.mkdir(parents=True)
    (runtime / "conversation.json").write_text(
        '{"messages":[{"role":"user","content":"old research"}]}'
    )
    new = attach(repository, "new")
    assert (Path(new.path) / "plan/plan.md").read_text() == "unpublished plan v26"
    assert (
        Path(new.path) / "plan/artifacts/pre_registration__Protocol.json"
    ).read_bytes() == original
    assert (
        Path(new.path) / "plan/artifacts/.versions/pre_registration__Protocol@v13.json"
    ).read_text() == '{"version":13}'
    assert repository.session_runtime_path("p", "old") == old / ".research/runtime/runs"
    assert (runtime / "conversation.json").exists() and old.exists()
    data = repository.workspace_catalogue("p").read()
    source = data["migration"]["sources"][0]
    catalogue = repository.workspace_catalogue("p")
    saved = json.loads(
        (catalogue.directory / "archive/snapshots" / f"{source['snapshot']}.json").read_text()
    )
    digest = saved["files"]["plan/artifacts/pre_registration__Protocol.json"]["sha256"]
    assert digest == hashlib.sha256(original).hexdigest()
    assert (
        catalogue.directory / "archive/blobs" / digest[:2] / digest[2:]
    ).read_bytes() == original


def test_divergent_legacy_sessions_are_preserved_without_a_last_writer_winner(repository):
    a = legacy(repository, "a", plan="hypothesis A")
    b = legacy(repository, "b", plan="hypothesis B")
    attach(repository, "new")
    catalogue = repository.workspace_catalogue("p")
    conflicts = catalogue.read()["migration"]["conflicts"]
    conflict = next(c for c in conflicts if c["path"] == "plan/plan.md")
    assert {c["workspace_id"] for c in conflict["candidates"]} == {"legacy-a", "legacy-b"}
    assert not (repository.project_path("p") / "plan/plan.md").exists()
    assert (a / "plan/plan.md").read_text() == "hypothesis A"
    assert (b / "plan/plan.md").read_text() == "hypothesis B"
    catalogue.resolve_conflict("plan/plan.md", "legacy-a")
    assert (repository.project_path("p") / "plan/plan.md").read_text() == "hypothesis A"
    assert (b / "plan/plan.md").exists()


def test_branch_snapshot_contains_dirty_work_and_preserves_source_index(repository):
    workspace = attach(repository, "first")
    root = Path(workspace.path)
    (root / "plan/staged.txt").write_text("staged")
    repository._git(root, "add", "plan/staged.txt")
    (root / "plan/staged.txt").write_text("new working draft")
    head = repository._git(root, "rev-parse", "HEAD")
    index = repository._git(root, "write-tree")
    branch = repository.workspace_catalogue("p").create(
        source_id="primary", title="Dirty starting point"
    )
    assert (Path(branch["path"]) / "plan/staged.txt").read_text() == "new working draft"
    assert repository._git(root, "rev-parse", "HEAD") == head
    assert repository._git(root, "write-tree") == index
    assert (root / "plan/staged.txt").read_text() == "new working draft"


def test_partial_publication_does_not_publish_other_research_drafts(repository):
    root = Path(attach(repository, "first").path)
    checkpoint(repository, "first", "reviewed plan")
    (root / "plan/unreviewed.md").write_text("unreviewed conclusion")
    repository.checkpoint_session_workspace(
        project_id="p",
        session_id="first",
        node_type="hypothesis",
        run_id="r",
        run_status="incomplete",
        workspace_prefix="plan",
        paths=["plan/unreviewed.md"],
        expected_head_commit=repository.session_status("p", "first").head_commit,
    )
    repository.publish_linear(
        project_id="p",
        session_id="first",
        expected_main_commit=repository.status("p").head_commit,
        paths=["plan/plan.md"],
        message="Review plan only",
        change_set_id="partial",
        actor_id="owner",
    )
    assert repository.changed_paths("p", "first") == ["plan/unreviewed.md"]
    assert (root / "plan/unreviewed.md").read_text() == "unreviewed conclusion"
    checkpoint(repository, "first", "next draft")
    assert set(repository.changed_paths("p", "first")) == {
        "plan/plan.md",
        "plan/unreviewed.md",
    }


def test_legacy_layout_keeps_frozen_identity_and_revisions_when_new_chat_amends(repository):
    old = legacy(repository, "old")
    art = old / "plan/artifacts"
    art.mkdir(parents=True)
    name = "pre_registration__protocol.json"
    original = json.dumps(
        {
            "type": "pre_registration",
            "name": "protocol",
            "version": 14,
            "content": "original protocol",
            "metadata": {"frozen": True},
            "provenance": {"produced_by_run_id": "old-run"},
        }
    ).encode()
    (art / name).write_bytes(original)
    digest = hashlib.sha256(original).hexdigest()
    (art / ".frozen.jsonl").write_text(
        json.dumps({"path": "plan/artifacts/" + name, "sha256": digest}) + "\n"
    )
    current = Path(attach(repository, "new").path)
    assert (current / "plan/artifacts" / name).read_bytes() == original
    pins = repository._frozen_register(current)
    from app.services.project_repository import ledger_module

    store = ledger_module().workspace_store(current)
    head = store.head("pre_registration__protocol")
    assert head.version == 14 and head.frozen
    assert pins[head.path] == hashlib.sha256(b"original protocol").hexdigest()
    assert (old / "plan/artifacts" / name).read_bytes() == original
    # A new chat amends the native identity; the original envelope stays evidence.
    from core.state import State

    state = State.new(
        "analysis", current / ".research/runtime/check", project_id="p", project_worktree=current
    )
    saved = state.save_artifact(
        "pre_registration", "protocol", "amended draft", amendment_reason="new evidence"
    )
    assert saved["version"] == 15
    attach(repository, "another")
    assert state.read_artifact(saved["id"])["content"] == "amended draft"
    assert (current / "plan/artifacts" / name).read_bytes() == original
    assert not repository.workspace_catalogue("p").read()["migration"]["conflicts"]


def test_migration_conflict_resolution_uses_compare_and_swap(repository):
    legacy(repository, "a", plan="A")
    legacy(repository, "b", plan="B")
    root = Path(attach(repository, "new").path)
    (root / "plan/plan.md").write_text("new user work")
    with pytest.raises(ValueError, match="changed"):
        repository.workspace_catalogue("p").resolve_conflict("plan/plan.md", "legacy-a")
    assert (root / "plan/plan.md").read_text() == "new user work"


def test_project_profile_can_be_configured_before_the_first_chat(repository):
    catalogue = repository.workspace_catalogue("p")
    catalogue.update_profile({"model_backend_id": "chosen-model"})
    profile = catalogue.profile(
        {
            "model_backend_id": "personal-default",
            "research_settings": {"snapshot_id": "research-method"},
        }
    )
    assert profile == {
        "model_backend_id": "chosen-model",
        "research_settings": {"snapshot_id": "research-method"},
    }
    attach(repository, "new")
    assert catalogue.profile() == profile


def test_project_migration_preserves_user_knowledge_and_live_job_journal(
    repository, monkeypatch, tmp_path
):
    from app.config import settings

    state = tmp_path / "legacy-state"
    monkeypatch.setattr(settings, "harness_state_root", str(state))
    # data_root's supported deployment override, rather than a second home calculation.
    from app.config import data_root

    home = data_root("state") / "users/old-owner/projects/p"
    home.mkdir(parents=True)
    knowledge = '{"id":"claim-original","scope":"project","artifact_id":"prereg-14"}\n'
    journal = (
        '{"job_id":"old-slurm-job","status":"running","scheduler_job_id":"42","run_id":"old-run"}\n'
    )
    (home / "kb_claims.jsonl").write_text(knowledge)
    (home / "jobs.jsonl").write_text(journal)
    current = Path(attach(repository, "new").path)
    assert (current / ".research/knowledge/kb_claims.jsonl").read_text() == knowledge
    jobs = [
        json.loads(line)
        for line in (current / ".research/runtime/project/jobs.jsonl").read_text().splitlines()
    ]
    assert jobs[0]["scheduler_job_id"] == "42" and jobs[0]["status"] == "running"
    assert (home / "jobs.jsonl").read_text() == journal


def test_existing_project_local_root_is_adopted_instead_of_creating_empty_research(
    repository, tmp_path
):
    import shutil

    external = tmp_path / "CIMProject"
    shutil.move(str(repository.project_path("p")), external)
    old = external / ".research/worktrees/old"
    old.parent.mkdir(parents=True)
    repository._git(external, "worktree", "add", "-b", "session/old", str(old), "main")
    (old / "plan/plan.md").write_text("real unpublished research v26")
    verified = repository.adopt_project_location("p", [str(old)])
    assert str(old.resolve()) in verified
    current = attach(repository, "new")
    assert Path(current.path) == external
    assert (external / "plan/plan.md").read_text() == "real unpublished research v26"
    assert not (repository.repository_root / "p").exists()
    assert old.exists() and repository.session_status("p", "new").clean


def test_native_migration_preserves_frozen_history_and_original_runtime(repository):
    from app.services.harness_imports import ensure_harness_importable

    ensure_harness_importable()
    from core.state import State

    old = legacy(repository, "native-old")
    runtime = old / ".research/runtime/runs"
    author = State.new("analysis", runtime, project_id="p", project_worktree=old)
    saved = author.save_artifact("pre_registration", "protocol", "original frozen protocol")
    author.mark_frozen(saved["id"])
    author.save_artifact(
        "pre_registration", "protocol", "revised frozen protocol", amendment_reason="new evidence"
    )
    author.mark_frozen(saved["id"])
    ledger_path = old / repository._LEDGER_RELATIVE
    original_ledger = ledger_path.read_bytes()
    original_head = repository._git(old, "rev-parse", "HEAD")

    current = attach(repository, "new-native")
    reader = State.new(
        "analysis",
        repository.session_runtime_path("p", "new-native"),
        project_id="p",
        project_worktree=Path(current.path),
    )
    versions = reader.artifact_versions(saved["id"])
    assert [r["content"] for r in versions] == [
        "original frozen protocol",
        "revised frozen protocol",
    ]
    assert all(r["metadata"]["frozen"] for r in versions)
    assert all(r["produced_by_run_id"] == author.run_id for r in versions)
    changed = reader.save_artifact(
        "pre_registration",
        "protocol",
        "new session amendment",
        amendment_reason="continued research",
    )
    assert changed["id"] == saved["id"] and changed["version"] == 3
    assert reader.read_artifact(saved["id"])["produced_by_run_id"] == author.run_id
    assert ledger_path.read_bytes() == original_ledger
    assert author.root.is_dir() and repository.session_runtime_path("p", "native-old") == runtime
    assert (
        repository._git(
            repository.project_path("p"), "rev-parse", "refs/research/archive/native-old/head"
        )
        == original_head
    )


def test_native_identity_conflicts_continue_as_complete_preserved_workspaces(repository):
    from app.services.harness_imports import ensure_harness_importable

    ensure_harness_importable()
    from core.state import State

    from app.services.project_repository import ResearchWorkspaceConflictError

    originals = {}
    for name in ("alpha", "beta"):
        root = legacy(repository, name)
        state = State.new(
            "analysis", root / ".research/runtime/runs", project_id="p", project_worktree=root
        )
        saved = state.save_artifact("pre_registration", "protocol", "frozen evidence " + name)
        state.mark_frozen(saved["id"])
        originals[name] = (root / repository._LEDGER_RELATIVE).read_bytes()
    attach(repository, "new-with-conflict")
    catalogue = repository.workspace_catalogue("p")
    conflicts = catalogue.read()["migration"]["conflicts"]
    assert any(c["path"] == "record:" + saved["id"] for c in conflicts)
    with pytest.raises(ResearchWorkspaceConflictError):
        catalogue.resolve_conflict("record:" + saved["id"], "legacy-alpha")
    branch = catalogue.create(source_id="legacy-alpha", title="Continue alpha evidence")
    workspace = attach(repository, "continue-alpha", branch["id"])
    reader = State.new(
        "analysis",
        repository.session_runtime_path("p", "continue-alpha"),
        project_id="p",
        project_worktree=Path(workspace.path),
    )
    record = reader.read_artifact(saved["id"])
    assert record["content"] == "frozen evidence alpha" and record["metadata"]["frozen"]
    for name, before in originals.items():
        assert (
            Path(catalogue.read()["workspaces"]["legacy-" + name]["path"])
            / repository._LEDGER_RELATIVE
        ).read_bytes() == before


def test_explicit_branch_keeps_uncheckpointed_historical_versions(repository):
    from app.services.harness_imports import ensure_harness_importable

    ensure_harness_importable()
    from core.state import State

    current = attach(repository, "history-author")
    author = State.new(
        "analysis",
        repository.session_runtime_path("p", "history-author"),
        project_id="p",
        project_worktree=Path(current.path),
    )
    first = author.save_artifact("research_plan", "plan", "first unpublished version")
    author.save_artifact("research_plan", "plan", "second unpublished version")
    before_head = repository._git(Path(current.path), "rev-parse", "HEAD")
    branch = repository.workspace_catalogue("p").create(
        source_id="primary", title="Alternative with full history"
    )
    chosen = attach(repository, "history-reader", branch["id"])
    reader = State.new(
        "analysis",
        repository.session_runtime_path("p", "history-reader"),
        project_id="p",
        project_worktree=Path(chosen.path),
    )
    assert [r["content"] for r in reader.artifact_versions(first["id"])] == [
        "first unpublished version",
        "second unpublished version",
    ]
    assert repository._git(Path(current.path), "rev-parse", "HEAD") == before_head


def test_unmerged_legacy_child_lane_retains_frozen_evidence_and_runtime(repository):
    from core.paths import project_run_path
    from core.state import State

    from app.services.project_repository import ledger_module

    parent = legacy(repository, "old")
    lane = parent / ".research/worktrees/child"
    lane.parent.mkdir(parents=True, exist_ok=True)
    repository._git(
        repository.project_path("p"),
        "worktree",
        "add",
        "-b",
        "lane/old/child",
        str(lane),
        "session/old",
    )
    ledger = ledger_module()
    ledger.write_record(
        lane,
        artifact_type="pre_registration",
        name="lane-protocol",
        content="Frozen evidence in an unmerged child",
        directory="plan",
        frozen=True,
        produced_by_node_type="analysis",
        produced_by_run_id="child-run",
    )
    original_ledger = (lane / ".research/ledger/records.jsonl").read_bytes()
    original_head = repository._git(lane, "rev-parse", "HEAD")
    run = lane / ".research/runtime/runs/child-run"
    run.mkdir(parents=True)
    (run / "summary.json").write_text('{"evidence":"original child runtime"}')
    root = Path(attach(repository, "new").path)
    record = ledger.workspace_store(root).record("pre_registration__lane-protocol")
    assert record["metadata"]["frozen"] and record["produced_by_run_id"] == "child-run"
    assert record["content"] == "Frozen evidence in an unmerged child"
    assert (lane / ".research/ledger/records.jsonl").read_bytes() == original_ledger
    assert repository._git(lane, "rev-parse", "HEAD") == original_head
    state = State.new(
        "analysis",
        repository.session_runtime_path("p", "new"),
        project_id="p",
        project_worktree=root,
    )
    assert project_run_path(state, "child-run") == run.resolve()
    data = repository.workspace_catalogue("p").read()
    assert set(data["sessions"]) == {"old", "new"}
    assert any(w["branch"] == "lane/old/child" for w in data["workspaces"].values())


def test_legacy_fragmented_research_state_continues_v25_as_v26(repository):
    import asyncio

    from core.research_state_reader import read_for_state
    from core.state import State
    from nodes.analysis.tools.research_state import _update_research_state

    from app.services.project_repository import ledger_module

    old = legacy(repository, "old")
    directory = old / "hypothesis/artifacts"
    directory.mkdir(parents=True)
    original = json.dumps(
        {
            "type": "research_state",
            "name": "v25",
            "version": 1,
            "content": "## Research state v25\nUnfinished experiment with preserved evidence.",
            "metadata": json.dumps({"version": 25, "verdict": "continue", "hypotheses": []}),
            "provenance": {
                "produced_by_node_type": "hypothesis",
                "produced_by_run_id": "old-analysis",
            },
        }
    ).encode()
    envelope = directory / "research_state__v25.json"
    envelope.write_bytes(original)
    root = Path(attach(repository, "new").path)
    state = State.new(
        "analysis",
        repository.session_runtime_path("p", "new"),
        project_id="p",
        project_worktree=root,
    )
    before = read_for_state(state)
    assert before["version"] == 25 and "preserved evidence" in before["content"]
    updated = asyncio.run(
        _update_research_state(
            state,
            verdict="continue",
            hypotheses=[],
            change_reason="Continue the existing experiment",
            next_steps=["Analyze its original outputs"],
        )
    )
    assert updated["status"] == "success" and updated["version"] == 26
    assert updated["parent_version"] == 25
    store = ledger_module().workspace_store(root)
    assert store.head("research_state__research_state").version == 26
    historical = state.artifact_versions("research_state__research_state")
    assert [r["metadata"]["version"] for r in historical] == [25, 26]
    assert historical[0]["produced_by_run_id"] == "old-analysis"
    row = next(
        row
        for row in store.rows()
        if row.get("id") == "research_state__research_state" and row.get("version") == 25
    )
    assert row["migration_source_record"] == {
        "artifact_id": "research_state__v25",
        "version": 1,
        "sha256": hashlib.sha256(before["content"].encode()).hexdigest(),
    }
    assert store.record("research_state__v25")["content"] == before["content"]
    assert envelope.read_bytes() == original


def test_knowledge_migration_keeps_complete_reachable_revision_history(
    repository, monkeypatch, tmp_path
):
    from app.config import data_root, settings
    from app.services.harness_imports import harness_module

    monkeypatch.setattr(settings, "harness_state_root", str(tmp_path / "legacy-history"))
    history = harness_module("core.kb_history")
    home = data_root("state") / "users/old-owner/projects/p"
    home.mkdir(parents=True)
    head = home / "kb_claims.jsonl"
    old = {"id": "claim-1", "title": "initial"}
    new = {"id": "claim-1", "title": "corrected"}
    history.prepare(head, None, old)
    history.prepare(head, old, new)
    orphan = history.snapshot(head, {"id": "claim-orphan", "title": "interrupted"})
    head.write_text(json.dumps(new) + "\n")
    current = Path(attach(repository, "new").path) / ".research/knowledge/kb_claims.jsonl"
    assert history.read(current, json.loads(current.read_text()), 1) == old
    assert not (history.directory(current) / (orphan + ".json")).exists()
    fork = repository.workspace_catalogue("p").create(source_id="primary", title="fork")
    fork_head = Path(fork["path"]) / ".research/knowledge/kb_claims.jsonl"
    assert history.read(fork_head, json.loads(fork_head.read_text()), 1) == old


def test_tampered_legacy_revision_is_isolated_as_a_migration_conflict(
    repository, monkeypatch, tmp_path
):
    from app.config import data_root, settings
    from app.services.harness_imports import harness_module

    monkeypatch.setattr(settings, "harness_state_root", str(tmp_path / "legacy-corrupt"))
    history = harness_module("core.kb_history")
    home = data_root("state") / "users/old-owner/projects/p"
    home.mkdir(parents=True)
    head = home / "kb_claims.jsonl"
    record = {"id": "claim-original", "title": "original"}
    history.prepare(head, None, record)
    head.write_text(json.dumps(record) + "\n")
    snapshot = history.directory(head) / (record["_history_hash"] + ".json")
    snapshot.write_text("{}")
    current = Path(attach(repository, "new").path)
    assert not (current / ".research/knowledge/kb_claims.jsonl").exists()
    assert snapshot.read_text() == "{}"
    conflicts = repository.workspace_catalogue("p").read()["migration"]["conflicts"]
    assert any(c["reason"] == "incomplete legacy knowledge history" for c in conflicts)


def test_branch_does_not_inherit_pending_reviews_or_skill_approvals(repository):
    source = Path(attach(repository, "first").path)
    relative = ".research/knowledge/kb_proposals.jsonl"
    queue = source / relative
    queue.parent.mkdir(exist_ok=True, parents=True)
    rows = [
        {"proposal_type": "kb_update", "proposal_id": "1", "status": "pending"},
        {"proposal_type": "skill_candidate", "proposal_id": "2", "status": "approved"},
        {"proposal_type": "skill_candidate", "proposal_id": "3", "status": "pending"},
        {"proposal_type": "kb_update", "proposal_id": "4", "status": "rejected"},
    ]
    raw = "".join(json.dumps(row) + "\n" for row in rows)
    queue.write_text(raw)
    fork = repository.workspace_catalogue("p").create(source_id="primary", title="fork")
    assert queue.read_text() == raw
    fork_queue = Path(fork["path"]) / relative
    assert [json.loads(line) for line in fork_queue.read_text().splitlines()] == [rows[-1]]


def test_divergent_legacy_heads_keep_both_histories_out_of_shared_git(
    repository, monkeypatch, tmp_path
):
    from app.config import data_root, settings
    from app.services.harness_imports import harness_module

    monkeypatch.setattr(settings, "harness_state_root", str(tmp_path / "legacy-divergent"))
    history = harness_module("core.kb_history")
    for user in ["owner-a", "owner-b"]:
        home = data_root("state") / f"users/{user}/projects/p"
        home.mkdir(parents=True)
        head = home / "kb_claims.jsonl"
        record = {"id": "claim-original", "title": user}
        history.prepare(head, None, record)
        head.write_text(json.dumps(record) + "\n")
    current = Path(attach(repository, "new").path)
    assert not (current / ".research/knowledge/kb_claims.jsonl").exists()
    assert not (current / ".research/knowledge/.kb_history/kb_claims").exists()
    conflicts = repository.workspace_catalogue("p").read()["migration"]["conflicts"]
    assert any(c["reason"] == "divergent legacy knowledge" for c in conflicts)


def test_fork_keeps_large_ledger_outside_git_and_copies_safe_link_target(repository, monkeypatch):
    from app.config import settings

    root = Path(attach(repository, "large").path)
    ledger = root / ".research/ledger/records.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    history = b'{"event":"save"}\n' * 5000
    ledger.write_bytes(history)
    monkeypatch.setattr(settings, "project_git_max_blob_bytes", 65536)
    target = root / "experiments/config.gcc"
    target.parent.mkdir(exist_ok=True)
    target.write_text("original")
    link = target.with_name("config")
    link.symlink_to(target.name)
    fork = repository.workspace_catalogue("p").create(source_id="primary", title="copy")
    dest = Path(fork["path"])
    copy = dest / ledger.relative_to(root)
    assert copy.read_bytes() == history
    assert fork["ledger_snapshot"]["sha256"] == hashlib.sha256(history).hexdigest()
    assert not repository._git(dest, "ls-files", "--", ".research/ledger/records.jsonl")
    copy.write_text("branch")
    assert ledger.read_bytes() == history
    copied_link = dest / link.relative_to(root)
    assert not copied_link.is_symlink() and copied_link.read_text() == "original"
    copied_link.write_text("new")
    assert link.is_symlink() and target.read_text() == "original"


def test_fork_lists_restrictions_without_exposing_targets(repository, tmp_path, monkeypatch):
    from app.config import settings
    from app.services.research_workspaces import SnapshotBlockedError

    root = Path(attach(repository, "restricted").path)
    monkeypatch.setattr(settings, "project_git_max_blob_bytes", 65536)
    for name in ("big.bin", "bigger.bin"):
        (root / name).write_bytes(b"x" * 65537)
    outside = tmp_path / "private.txt"
    outside.write_text("outside")
    (root / "absolute").symlink_to(outside)
    (root / "escape").symlink_to("../../private.txt")
    (root / "ignored.tmp").write_text("not in Git")
    (root / "ignored-link").symlink_to("ignored.tmp")
    (root / "key").write_text("-----BEGIN PRIVATE KEY-----")
    catalogue = repository.workspace_catalogue("p")
    before = repository._git(root, "branch", "--list")
    with pytest.raises(SnapshotBlockedError) as caught:
        catalogue.create(source_id="primary", title="blocked")
    message = caught.value.said_in("en")
    assert "2 files exceed" in message and "3 unsafe links" in message and "credentials" in message
    assert "big.bin" in message and "absolute" in message and "sources/" in message
    assert str(tmp_path) not in message and "private.txt" not in message
    assert "写入" not in caught.value.said_in("zh")
    assert repository._git(root, "branch", "--list") == before


def test_fork_busy_gate_is_distinct_and_post_checkout_failure_cleans_up(repository, monkeypatch):
    from app.services.harness_imports import harness_module
    from app.services.project_repository import _the_file_lock
    from app.services.research_workspaces import SnapshotBusyError

    root = Path(attach(repository, "busy").path)
    catalogue = repository.workspace_catalogue("p")
    before = repository._git(root, "worktree", "list", "--porcelain")
    branches = repository._git(root, "branch", "--list")
    locks = harness_module("core.workspace_runtime").locks_for(root)
    locks.mkdir(exist_ok=True, parents=True)
    filelock = _the_file_lock()
    with (locks / ".workspace-gate").open("a+") as gate:
        filelock.acquire(gate, blocking=False)
        try:
            with pytest.raises(SnapshotBusyError, match="写入"):
                catalogue.create(source_id="primary", title="busy")
        finally:
            filelock.release(gate)

    def fail(*args):
        raise OSError("failed after checkout")

    monkeypatch.setattr(catalogue, "_isolate_review_queue", fail)
    with pytest.raises(OSError, match="after checkout"):
        catalogue.create(source_id="primary", title="broken")
    assert repository._git(root, "worktree", "list", "--porcelain") == before
    assert repository._git(root, "branch", "--list") == branches


def test_legacy_cache_reparse_points_are_recorded_without_open_or_descent(repository, monkeypatch):
    from types import SimpleNamespace

    old = legacy(repository, "wsl", plan="preserve research")
    cache = old / "experiments/build"
    cache.mkdir(parents=True)
    entry = cache / "xelatex"
    entry.write_bytes(b"original")
    junction = cache / "directory"
    junction.mkdir()
    (junction / "outside").write_bytes(b"must not enter the archive")
    original = Path.lstat

    def lstat(path):
        info = original(path)
        if path in (entry, junction):
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x420,
                                   st_reparse_tag=0xA000001D)
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    current = attach(repository, "new")
    assert (Path(current.path) / "plan/plan.md").read_text() == "preserve research"
    catalogue = repository.workspace_catalogue("p")
    source = catalogue.read()["migration"]["sources"][0]
    snapshot = catalogue.directory / "archive/snapshots" / f"{source['snapshot']}.json"
    files = json.loads(snapshot.read_text())["files"]
    for name in ("xelatex", "directory"):
        assert files["experiments/build/" + name] == {
            "source_only": "excluded reparse point", "reparse_tag": 0xA000001D,
        }
    assert "experiments/build/directory/outside" not in files
    assert entry.read_bytes() == b"original"


def test_required_legacy_file_failure_is_actionable_and_retryable(repository, monkeypatch):
    from app.services.research_workspaces import SnapshotBlockedError

    old = legacy(repository, "unreadable", plan="recover me")
    catalogue = repository.workspace_catalogue("p")
    original = catalogue._archive_file

    def archive(path):
        if path == old / "plan/plan.md":
            raise PermissionError("test")
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(catalogue, "_archive_file", archive)
        with pytest.raises(SnapshotBlockedError, match="plan/plan.md"):
            catalogue.ensure()
    assert not catalogue.read()
    current = attach(repository, "new")
    assert (Path(current.path) / "plan/plan.md").read_text() == "recover me"
    assert len(catalogue.read()["migration"]["sources"]) == 1
