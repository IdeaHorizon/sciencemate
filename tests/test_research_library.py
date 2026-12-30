"""Turn-scoped evidence access through registered tools and the platform queue."""

import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import platform_runtime as runtime
from core.loader import load_harness
from core.tool_registry import execute, get_tool, list_tools_for_node
from shared.tools.research_library import research_library
from tests.test_workspace_routing import Model, configuration

FILE = "notes/protocol.md"
TEXT = "Study Q71, seed 713.\n" + "北岸一站\n" * 1700 + "end"


@pytest.fixture
def library(tmp_path):
    raw = configuration(tmp_path, "first")
    root = Path(raw["workspace_dir"])
    second = Path(configuration(tmp_path, "second")["workspace_dir"])
    doc = second / FILE
    doc.parent.mkdir()
    doc.write_bytes(TEXT.encode())
    receipt = dict(
        workspace_id="second", name=FILE, sha256=hashlib.sha256(doc.read_bytes()).hexdigest()
    )
    catalogue = dict(
        version=1,
        project_id=raw["project_id"],
        sessions={raw["session_id"]: dict(workspace_id="first")},
        workspaces={
            "first": dict(id="first", path=str(root)),
            "second": dict(id="second", path=str(second)),
        },
    )
    index = tmp_path / "workspaces.json"
    index.write_text(json.dumps(catalogue))
    for folder in (root, second):
        descriptor = folder / ".research/workspace.json"
        scope = json.loads(descriptor.read_text())
        scope["runtime_catalogue"] = str(index)
        descriptor.write_text(json.dumps(scope))
    state = SimpleNamespace(
        project_worktree=root,
        node_type="_orchestrator",
        project_id=raw["project_id"],
        session_id=raw["session_id"],
        hook_state={"_conversation_workspace": "first"},
        _turn_research_sources=(receipt,),
    )
    return SimpleNamespace(raw=raw, state=state, file=doc, receipt=receipt, index=index)


def test_research_library_is_registered_in_orchestrator(library):
    from core import coordinator_tools
    from core.tool_registry import to_openai_schema

    tool = get_tool("research_library")
    assert tool is not None
    harness = load_harness("_orchestrator")

    def names():
        tools = list_tools_for_node("_orchestrator", harness.tools, state=library.state)
        mounted = coordinator_tools.mounted([to_openai_schema(t) for t in tools], (), ())
        return {row["function"]["name"] for row in mounted}

    assert tool.name in names()
    library.state._turn_research_sources = ()
    assert tool.name not in names()
    assert tool.workspace_access == "none"
    assert not list_tools_for_node("analysis", ["research_library"])
    schema = tool.parameters_schema
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"action", "source", "query", "offset"}
    assert set(schema["properties"]["action"]["enum"]) == {"list", "search", "read"}
    assert schema["properties"]["source"]["type"] == "integer"


@pytest.mark.asyncio
async def test_labeled_grant_exposes_neither_storage_identity_nor_digest(library):
    state = library.state
    state._turn_research_sources = (dict(library.receipt, label_at_selection="Q71"),)
    view = dict(source=1, name=FILE, study="Q71")
    assert (await research_library(state))["sources"] == [view]
    result = await research_library(state, action="read", source=1)
    assert result["reference"] == view and result["text"] == TEXT[:8000]
    library.file.write_text("replaced")
    assert (await research_library(state, action="read", source=1))["status"] == "error"


@pytest.mark.asyncio
async def test_grant_can_list_search_and_page_verified_text_only(library):
    state = library.state
    before = library.file.stat()
    listing = await research_library(state, action="list")
    assert listing["sources"] == [dict(library.receipt, source=1)]
    assert str(library.file.parent) not in str(listing)
    first = await research_library(state, action="read", source=1)
    assert first["next_offset"] == 8000
    second = await research_library(state, action="read", source=1, offset=first["next_offset"])
    assert first["text"] + second["text"] == TEXT
    assert second["next_offset"] is None
    found = await research_library(state, action="search", source=1, query="study q71")
    assert found["matches"] == [{"line": 1, "text": TEXT.splitlines()[0]}]
    many = await research_library(state, action="search", source=1, query="北岸")
    assert len(many["matches"]) == 20
    assert library.file.read_bytes() == TEXT.encode()
    assert library.file.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.asyncio
@pytest.mark.parametrize("node", ["_orchestrator", "analysis"])
async def test_history_or_child_state_cannot_grant_access(library, node):
    state = library.state
    state.node_type = node
    if node == "_orchestrator":
        del state._turn_research_sources
        state.hook_state["_research_context"] = {"sources": [library.receipt]}
    for action in ("list", "read", "search"):
        result = await research_library(state, action=action, source=1, query="seed")
        assert result["status"] == "error" and "713" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        dict(action="read", source=0),
        dict(action="read", source=True),
        dict(action="read", source=2),
        dict(action="read", source="notes/protocol.md"),
        dict(action="read", source=1, offset=-1),
        dict(action="read", source=1, offset=True),
        dict(action="search", source=1, query=" "),
        dict(action="write", source=1),
    ],
)
async def test_only_receipt_numbers_and_read_operations(library, args):
    result = await research_library(library.state, **args)
    assert result["status"] == "error"
    assert library.file.read_bytes() == TEXT.encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["switch", "project", "unavailable", "missing_session"])
async def test_recheck_catalogue_before_exposing_content(library, reason):
    cat = json.loads(library.index.read_text())
    if reason == "switch":
        cat["sessions"][library.state.session_id]["workspace_id"] = "second"
    elif reason == "project":
        cat["project_id"] = "different"
    elif reason == "unavailable":
        cat["workspaces"]["second"]["unavailable"] = True
    else:
        cat["sessions"].clear()
    library.index.write_text(json.dumps(cat))
    actions = ("read", "search") if reason == "unavailable" else ("read", "search", "list")
    for action in actions:
        result = await research_library(library.state, action=action, source=1, query="seed")
        assert result["status"] == "error"
        assert "713" not in str(result) and str(library.file) not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ["changed", "unknown", "outside", "absolute", "hardlink", "redirect", "oversized", "deleted"],
)
async def test_no_unverified_content_even_with_a_receipt(library, reason):
    if reason == "changed":
        library.file.write_bytes(b"changed content")
    elif reason == "unknown":
        library.receipt["workspace_id"] = "not-in-catalogue"
    elif reason == "outside":
        local = library.state.project_worktree / "local.md"
        local.write_bytes(TEXT.encode())
        library.receipt["name"] = str(local)
    elif reason == "absolute":
        library.receipt["name"] = str(library.file)
    elif reason == "hardlink":
        library.file.with_suffix(".linked").hardlink_to(library.file)
    elif reason == "redirect":
        original = library.file.rename(library.file.with_suffix(".moved"))
        try:
            library.file.symlink_to(original)
        except OSError:
            pytest.skip("Cannot create symlinks on this platform")
    elif reason == "oversized":
        library.file.write_bytes(b"X" * 64_001)
        library.receipt["sha256"] = hashlib.sha256(library.file.read_bytes()).hexdigest()
    else:
        library.file.unlink()
    result = await research_library(library.state, action="read", source=1)
    assert result["status"] == "error"
    assert "text" not in result and "reference" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["turn", "run_unattended"])
@pytest.mark.parametrize("fail_first", [True, False])
async def test_reused_worker_does_not_inherit_previous_grant(library, monkeypatch, op, fail_first):
    # Run actual admission, binding, state creation and FIFO execution. Substitute
    # the model loop so each turn attempts exactly the same evidence operation.
    observations = []
    prior = []
    states = []
    apply = runtime._apply_request_scope

    def before_binding(session, raw):
        if raw.get("request_id") == "unrelated":
            prior.append(
                (
                    getattr(session.state, "_turn_research_sources", ()),
                    "_research_context" in session.state.hook_state,
                )
            )
        return apply(session, raw)

    async def observe(self, request_id, message, **kwargs):
        result = await execute("research_library", self.state, action="read", source=1)
        observations.append((request_id, result["status"]))
        states.append(self.state)
        if fail_first and request_id == "permitted":
            raise runtime.RequestError("invalid_message", "simulated request failure")

    monkeypatch.setattr(runtime.PlatformSession, op, observe)
    monkeypatch.setattr(runtime, "_apply_request_scope", before_binding)
    requests = [
        dict(library.raw, op="init"),
        dict(
            op=op,
            request_id="permitted",
            message="consult Q71",
            app_binding={
                "run_id": "one",
                "research_context": {
                    "version": 2,
                    "destination": "first",
                    "sources": [library.receipt],
                },
            },
        ),
        dict(
            op=op,
            request_id="unrelated",
            message="do something else",
            app_binding={"run_id": "two"},
        ),
        dict(
            op=op,
            request_id="last",
            message="consult again",
            app_binding={"run_id": "three", "research_context": {"sources": [library.receipt]}},
        ),
        dict(op="terminate", request_id="end"),
    ]
    events = []
    stream = io.StringIO("".join(json.dumps(req) + "\n" for req in requests))
    await runtime.serve_jsonl(
        stream, lambda kind, **p: events.append(dict(p, type=kind)), llm=Model()
    )
    errors = [e["request_id"] for e in events if e["type"] == "error"]
    assert errors == (["permitted"] if fail_first else [])
    assert observations == [("permitted", "success"), ("unrelated", "error"), ("last", "success")]
    assert prior == [((), False)]
    assert states[0] is states[1] is states[2]
    assert not states[-1]._turn_research_sources
    assert "_research_context" not in states[-1].hook_state


@pytest.mark.asyncio
async def test_stale_worker_binding_is_rejected_before_grant(library, monkeypatch):
    dispatched = []

    async def observe(self, *args, **kwargs):
        dispatched.append(self.state)

    monkeypatch.setattr(runtime.PlatformSession, "turn", observe)
    context = {"version": 2, "destination": "second", "sources": [library.receipt]}
    requests = [
        dict(library.raw, op="init"),
        dict(
            op="turn",
            request_id="wrong",
            message="consult Q71",
            app_binding={"run_id": "one", "research_context": context},
        ),
        dict(op="terminate", request_id="end"),
    ]
    events = []
    stream = io.StringIO("".join(json.dumps(req) + "\n" for req in requests))
    await runtime.serve_jsonl(
        stream, lambda kind, **p: events.append(dict(p, type=kind)), llm=Model()
    )
    assert not dispatched
    assert any(e["type"] == "error" and e["request_id"] == "wrong" for e in events)
