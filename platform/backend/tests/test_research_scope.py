"""Project-wide study identity, references and fail-closed routing."""

from types import SimpleNamespace

import pytest

from app.services import research_routing as routing
from app.services.project_repository import get_project_repository
from tests.test_research_routing import decisions, project_chat, runtime_client  # noqa: F401


async def test_shared_objective_reference_and_nonmutating_lookup(project_chat, monkeypatch):  # noqa: F811
    _, _, _, pid, create, send = project_chat
    repo = get_project_repository()
    a, b = [(await create())["id"] for _ in range(2)]
    first = decisions(monkeypatch, dict(action="create", title="Load", objective="peak timing"))
    await send(a, "Estimate peak timing", "first")
    primary = repo.session_path(pid, a)
    assert first[0]["current"] is None
    (primary / "notes/protocol.md").write_text("seed=42")
    ref = {"workspace_id": "primary", "name": "notes/protocol.md"}
    seen = decisions(
        monkeypatch,
        dict(action="read", references=[ref]),
        dict(action="create", title="Load", objective="daily mean"),
        dict(action="read", references=[ref]),
    )
    looked_up = []

    async def lookup(backend, brief):
        assert brief["excerpts"][0]["content"] == "seed=42"
        looked_up.append(brief)
        return routing.Choice(action="reply", text="seed 42"), 12

    monkeypatch.setattr(routing, "_infer", lookup)
    for tag in ("unbound", "bound"):
        if tag == "bound":
            await send(b, "start clean", "new")
            other = repo.session_path(pid, b)
            assert other != primary
        answer = await send(b, "check protocol", tag)
        assert "seed 42" in answer.text
        records = repo.workspace_catalogue(pid).read()
        if tag == "unbound":
            assert b not in records["sessions"]
        else:
            assert repo.session_path(pid, b) == other
            assert not (other / "notes/protocol.md").exists()
    assert len(looked_up) == 2
    assert seen[0]["candidates"][0]["objective"] == "peak timing"
    assert "seed=42" not in str(seen[0])
    assert (primary / "notes/protocol.md").read_text() == "seed=42"


async def test_reference_has_no_arbitrary_path_or_tool_access(project_chat, monkeypatch):  # noqa: F811
    _, _, _, pid, create, send = project_chat
    sid = (await create(researchWorkspaceId="primary"))["id"]
    repo = get_project_repository()
    root = repo.session_path(pid, sid)
    (root / "notes/config.md").write_text("api_key = example")
    (root / "notes/large.md").write_text("x" * 70000)
    bad = ["notes/config.md", "notes/large.md", "../test", ".git/config"]
    seen = decisions(
        monkeypatch,
        *(
            dict(
                action="create",
                title="must not create",
                references=[dict(name=name, workspace_id="primary")],
            )
            for name in bad
        ),
    )

    async def reject(*args):
        pytest.fail("unsafe reference bytes reached the model")

    monkeypatch.setattr(routing, "_infer", reject)
    for i in range(len(bad)):
        await send(sid, "read file", f"rejected{i}")
    assert not any(row["pending_request"] for row in seen)
    assert repo.session_path(pid, sid) == root
    assert len(repo.workspace_catalogue(pid).read()["workspaces"]) == 1


async def test_stable_followup_and_alias_validation(monkeypatch):
    brief = dict(
        current="primary",
        candidates=[dict(id="primary", uploads=["raw.csv"])],
        message="继续。",
        attachments=[],
        pending_request=None,
    )
    choice, cost = await routing.choose(None, brief)
    assert (choice.action, choice.workspace_id, cost) == ("use", "primary", 0)
    backend = SimpleNamespace(provider="test")

    async def infer(_, request):
        assert request["current"] == "w1"
        assert request["candidates"][0]["uploads"] == []
        return routing.Choice(
            action="create", materials=[routing.Material(name="raw.csv", workspace_id="w1")]
        ), 50

    monkeypatch.setattr(routing, "_infer", infer)
    with pytest.raises(ValueError, match="Unrequested transfer"):
        await routing.choose(backend, {**brief, "message": "start over"})


async def test_unknown_alias_never_rebinds(monkeypatch):
    async def infer(_, request):
        return routing.Choice(action="use", workspace_id="primary"), 50

    monkeypatch.setattr(routing, "_infer", infer)
    with pytest.raises(KeyError):
        await routing.choose(
            SimpleNamespace(provider="test"),
            dict(current=None, candidates=[dict(id="primary")], message="test", attachments=[]),
        )


@pytest.mark.parametrize("requested", [True, False])
async def test_requested_inputs_are_never_silently_omitted(monkeypatch, requested):
    brief = dict(
        current="primary",
        candidates=[dict(id="primary", uploads=["raw.csv", "w.csv"])],
        message="reuse raw.csv" if requested else "don't copy raw.csv",
        attachments=[],
        pending_request=None,
    )

    async def infer(_, request):
        assert request["named_uploads"] == ["raw.csv"]
        return routing.Choice(
            action="create", excluded_uploads=[] if requested else ["raw.csv"]
        ), 50

    monkeypatch.setattr(routing, "_infer", infer)
    provider = SimpleNamespace(provider="test")
    if requested:
        with pytest.raises(ValueError, match="Unresolved input selection"):
            await routing.choose(provider, brief)
    else:
        choice, _ = await routing.choose(provider, brief)
        assert not choice.materials


async def test_borrowing_evidence_preserves_write_target_and_human_input(
    project_chat,  # noqa: F811
    runtime_client,  # noqa: F811
    monkeypatch,
):
    from sqlalchemy import select

    from app.models.execution import Command

    _, _, _, pid, create, send = project_chat
    repo = get_project_repository()
    a = (await create(researchWorkspaceId="primary"))["id"]
    source = repo.session_path(pid, a) / "notes/protocol.md"
    source.write_text("seed=37")
    b = (await create())["id"]
    decisions(monkeypatch, dict(action="create", title="parallel"))
    await send(b, "new task", "first")
    dest = repo.session_path(pid, b)
    key = repo.workspace_catalogue(pid).read()["sessions"][b]["workspace_id"]
    decisions(
        monkeypatch,
        dict(
            action="use",
            workspace_id=key,
            references=[dict(workspace_id="primary", name="notes/protocol.md")],
        ),
    )

    async def lookup(backend, brief):
        return routing.Choice(action="reply", text="found 37"), 18

    monkeypatch.setattr(routing, "_infer", lookup)
    message = "compare primary protocol and update this research"
    await send(b, message, "borrow")
    async with runtime_client[1]() as db:
        cmd = await db.scalar(select(Command).where(Command.idempotency_key == f"input:{b}:borrow"))
        assert cmd.payload["message"] == message
        assert cmd.payload["researchContext"]["reference"] == "found 37"
        assert cmd.payload["routeTokens"] == 35
    assert repo.session_path(pid, b) == dest
    assert source.read_text() == "seed=37"
    assert not (dest / "notes/protocol.md").exists()


@pytest.mark.parametrize("named", [True, False])
async def test_new_study_cannot_read_other_files_just_for_matching_metrics(monkeypatch, named):
    async def infer(_, request):
        return routing.Choice(
            action="create",
            references=[routing.Material(workspace_id="w1", name="notes/protocol.md")],
        ), 12

    monkeypatch.setattr(routing, "_infer", infer)
    provider = SimpleNamespace(provider="test")
    brief = dict(
        current="primary",
        candidates=[dict(id="primary", files=["notes/protocol.md"])],
        message="New study using the same metric." + (" Consult protocol.md." if named else ""),
        attachments=[],
    )
    if named:
        choice, _ = await routing.choose(provider, brief)
        assert choice.references[0].workspace_id == "primary"
    else:
        with pytest.raises(ValueError, match="Unrequested study reference"):
            await routing.choose(provider, brief)


async def test_new_attachment_shadows_old_upload_and_output_is_not_a_reference(monkeypatch):
    async def infer(_, request):
        assert request["candidates"][0]["uploads"] == []
        assert "named_uploads" not in request
        assert "named_references" not in request
        return routing.Choice(action="create"), 12

    monkeypatch.setattr(routing, "_infer", infer)
    brief = dict(
        current=None,
        candidates=[dict(id="primary", uploads=["raw.csv"], files=["notes/plan.md"])],
        message="Use the new raw.csv. Write project/notes/plan.md in a fresh study.",
        attachments=["raw.csv"],
    )
    choice, _ = await routing.choose(SimpleNamespace(provider="test"), brief)
    assert not choice.materials and not choice.references


async def test_new_study_requires_explicit_reference_resolution(monkeypatch):
    async def infer(_, request):
        assert request["named_references"] == ["notes/protocol.md"]
        return routing.Choice(action="create"), 12

    monkeypatch.setattr(routing, "_infer", infer)
    brief = dict(
        current=None,
        candidates=[dict(id="primary", files=["notes/protocol.md"])],
        message="New study. Only refer to notes/protocol.md, without copying it.",
        attachments=[],
    )
    with pytest.raises(ValueError, match="Unresolved study reference"):
        await routing.choose(SimpleNamespace(provider="test"), brief)
