"""A consumed leaf permission cannot become a new question in an ancestor.

Run real run_node / referee_review / approval / native critique lifecycles. The
scripted models only choose tool calls and do not establish prose quality.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from core import tool_registry
from core.agent_loop import load_messages_checkpoint, run_loop
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.pause import clear_all, get_paused_run, list_paused
from core.pause_driver import drive_pause_chain
from core.state import State
from nodes.writing.tests.test_author_delivery import _rendered
from nodes.writing.tests.test_review_pause_continuation import _events, _response
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_deliver
from nodes.writing.tools.w_common import paper_dir, read_json
from shared.lib import dangerous_commands as danger


@pytest.fixture(autouse=True)
def _registry():
    bootstrap()
    clear_all()
    yield
    clear_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_ancestor", [False, True])
@pytest.mark.parametrize("restored", [False, True])
@pytest.mark.parametrize("author_permission", [False, True])
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_native_review_permission_cascades_to_every_ancestor(
    tmp_path, monkeypatch, extra_ancestor, restored, author_permission, decision,
):
    import core.executor as executor
    import core.loader as loader

    project = _state(tmp_path).project_worktree
    for args in (("init", "-b", "main"), ("config", "user.name", "Cascade test"),
                 ("config", "user.email", "cascade@example.test"),
                 ("add", "."), ("commit", "-m", "Initial manuscript")):
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)
    states, effects, ancestor_receipts = {}, [], {}
    tool_name = "nested_permission_lifecycle_fixture"

    async def bounded_check(*, state):
        boundary = "Confirm this original lifecycle check"
        if not danger.is_confirmed(state, boundary):
            return danger.build_pause_payload(state, tool=tool_name, text=boundary,
                category="test-owned lifecycle", preview="Record one bounded test-owned check")
        effects.append(state.run_id)
        return {"status": "success", "executed": True, "run_id": state.run_id}

    monkeypatch.setitem(tool_registry._REGISTRY.tools, tool_name, tool_registry.ToolDefinition(
        name=tool_name, description="Bounded lifecycle fixture", parameters_schema={"type": "object"}))
    monkeypatch.setitem(tool_registry._REGISTRY.executors, tool_name, bounded_check)
    monkeypatch.setattr(danger, "BYPASS_ENABLED", False)
    monkeypatch.setattr(danger, "PREAUTHORIZED_CATEGORIES", set())
    harnesses = {
        "writing": NodeHarness(node_type="writing", system_prompt="author lifecycle",
            tools=["referee_review", "submit_manuscript", tool_name], callable_nodes=["_reviewer"],
            max_turns=8,
            post_run_flow="none", kb_query="_disable"),
        "_reviewer": NodeHarness(node_type="_reviewer", system_prompt="native review lifecycle",
            tools=[tool_name, "compose_review_critique"], max_turns=12,
            post_run_flow="none", kb_query="_disable"),
    }
    ancestors = [("_orchestrator", "analysis" if extra_ancestor else "writing")]
    if extra_ancestor:
        ancestors.append(("analysis", "writing"))
    for node, target in ancestors:
        harnesses[node] = NodeHarness(node_type=node, system_prompt="ancestor lifecycle",
            tools=["run_node"], callable_nodes=[target], max_turns=5,
            post_run_flow="none", kb_query="_disable")

    class Ancestor:
        def __init__(self, node, target):
            self.node, self.target, self.turns = node, target, 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            if self.turns == 1:
                return _response("run_node", {"node_type": self.target,
                    "user_note": "Run the original bounded child lifecycle"}, self.node + "-dispatch")
            receipt = next(json.loads(m.content) for m in reversed(messages)
                           if m.role == "tool" and m.tool_call_id == self.node + "-dispatch")
            child = states[self.target]
            summary = json.loads(child.summary_path.read_text())
            assert receipt["child_run_id"] == child.run_id
            assert receipt["child_status"] == summary["status"]
            if self.target == "writing":
                assert summary["status"] == "completed"
                assert receipt["status"] == "success"
                assert read_json(paper_dir(child) / "delivery_report.json")["quality_status"] == "draft"
            ancestor_receipts[self.node] = receipt
            return _response()

    class Author:
        turns = 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            if self.turns == 1:
                return _response("referee_review", {"focus": "Original native review"}, "author-review")
            author = states["writing"]
            report = read_json(paper_dir(author) / "referee_report.json")
            receipt = next(json.loads(m.content) for m in reversed(messages)
                           if m.role == "tool" and m.tool_call_id == "author-review")
            assert receipt["status"] == report["status"] == "success"
            assert receipt["reviewer_run_id"] == states["_reviewer"].run_id
            assert len(_events(author, "writing_referee")) == 1
            if self.turns == 2 and author_permission:
                return _response(tool_name, call_id="author-new-permission")
            if self.turns == 2 + int(author_permission):
                return _response("submit_manuscript", {"quality_status": "draft",
                    "reason": "This lifecycle fixture intentionally remains a draft"}, "author-draft")
            return _response()

    class Reviewer:
        turns = 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            actions = [
                (tool_name, {}),
                ("compose_review_critique", {"action": "set_verdict", "verdict": "approve",
                    "confidence": 0.9, "summary": "Native lifecycle fixture"}),
                ("compose_review_critique", {"action": "set_scores",
                    "scores": {key: 4 for key in w_deliver.SCORE_DIMENSIONS}}),
                ("compose_review_critique", {"action": "set_recommended_action", "recommended_action": "proceed"}),
                ("compose_review_critique", {"action": "finalize", "name": "nested_native_review",
                    "source_node_type": "writing", "artifact_under_review":
                        (states["writing"].hook_state.get("writing_active_review") or {}).get("subject_artifact_id")}),
            ]
            if self.turns > len(actions):
                return _response()
            return _response(*actions[self.turns - 1], call_id="reviewer-action-" + str(self.turns))

    models = {"writing": Author(), "_reviewer": Reviewer(),
              "_orchestrator": Ancestor("_orchestrator", "analysis" if extra_ancestor else "writing")}
    if extra_ancestor:
        models["analysis"] = Ancestor("analysis", "writing")
    original_loader = loader.load_harness
    load = lambda name: harnesses.get(name) or original_loader(name)
    monkeypatch.setattr(loader, "load_harness", load)
    monkeypatch.setattr(executor, "load_harness", load)
    client_order = (["analysis"] if extra_ancestor else []) + ["writing", "_reviewer"]
    clients = iter(client_order * (2 if restored else 1))
    monkeypatch.setattr("core.llm.LLMClient", lambda: models[next(clients)])

    async def instrumented_loop(harness, state, messages, _llm, **options):
        if state.node_type == "writing" and "writing" not in states:
            _rendered(state)
        states[state.node_type] = state
        return await run_loop(harness, state, messages, models[state.node_type], **options)

    monkeypatch.setattr(executor, "run_loop", instrumented_loop)
    monkeypatch.setattr("nodes.writing.agent_loop.author_loop", instrumented_loop)
    root = State.new("_orchestrator", tmp_path / "runs", session_id="nested-session",
                     project_worktree=project)
    states[root.node_type] = root
    messages = [LLMMessage(role="user", content="Complete the original nested review")]
    assert (await run_loop(harnesses[root.node_type], root, messages, models[root.node_type])).status == "paused"
    assert effects == []
    reviewer_id = states["_reviewer"].run_id
    if restored:
        clear_all()
        root = State.reopen(root.node_type, root.root.parent, root.run_id,
                            session_id="nested-session", project_worktree=project)
        states[root.node_type] = root
        messages, _ = load_messages_checkpoint(root)
        assert (await run_loop(harnesses[root.node_type], root, messages, models[root.node_type])).status == "paused"
        assert effects == []
    answered = []

    async def answer(event):
        owner = reviewer_id if not answered else states["writing"].run_id
        assert event.asking_run_id == owner, "A consumed ancestor relay was presented as a new permission"
        assert owner not in effects, "No new operation can execute before its explicit approval"
        answered.append(event.asking_run_id)
        return {"offer_id": event.offer_id, "choice_id": decision}

    assert await drive_pause_chain(ask_fn=answer, finalize_fn=executor.finalize_run) == "done"
    assert answered == [reviewer_id, *([states["writing"].run_id] if author_permission else [])]
    assert effects == (answered if decision == "approve" else [])
    assert len(ancestor_receipts) == 1 + int(extra_ancestor)
    assert not list_paused()
    for state in states.values():
        assert get_paused_run(state.run_id) is None
        assert not (state.root / "pause_pending.json").exists()
        operations = list((state.root / "approvals").glob("*.json"))
        assert len(operations) == int(state.run_id in answered)
        for path in operations:
            operation = json.loads(path.read_text())
            assert operation["phase"] == ("completed" if decision == "approve" else "denied")
            assert operation["operation"]["run_id"] == state.run_id
        if state.node_type not in {"writing", "_reviewer"}:
            assert models[state.node_type].turns == 2
            assert len(_events(state, "subagent_call_start")) == 1
            assert len(_events(state, "subagent_call_end")) == 1
            assert len(_events(state, "loop_resume")) == 1 + int(author_permission)
    assert len(_events(states["writing"], "writing_referee")) == 1
