"""Real child execution, private handoff, and the author's revision decision."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from core import callee_policy, runtime_phase
from core.bootstrap import bootstrap
from core.cancellation import current_state
from core.conversation_store import UnconfirmedToolOutcome
from core.llm import LLMResponse
from core.loader import load_harness
from core.state import State
from nodes.writing import editorial
from nodes.writing.tests.test_claim_context import _state


@pytest.fixture
def case(tmp_path, monkeypatch):
    bootstrap()
    fixture, paper, source = _state(tmp_path)
    subprocess.run(["git", "init", "-q", str(fixture.project_worktree)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(fixture.project_worktree),
            "-c",
            "user.name=Writing",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    state = State.new("writing", tmp_path / "runs", project_worktree=fixture.project_worktree)
    state.workspace_root = paper
    callee_policy.bind(state, load_harness("writing"))
    inputs = {
        "writing_work": {"scope": "complete_manuscript", "material_paths": ["sources/records.csv"]}
    }
    state.hook_state["node_inputs"] = inputs
    main = source / "main.tex"
    original = main.read_text()
    target = "The response differs between the two supplied groups."
    change = "The groups differ in their response."
    ctx = SimpleNamespace(
        state=state,
        main=main,
        original=original,
        proposed=original.replace(target, change),
        work={"owner_digest": "brief", "used_turns": 10},
        calls=0,
        comparisons=0,
        builds=[],
        owner={
            "accepted": {
                "original_node_inputs": inputs,
                "human_requests": [{"text": "A pilot study."}],
            }
        },
        scenario="success",
    )

    class Editor:
        model = "independent-editor"

        async def chat(self, messages, **kwargs):
            assert current_state().node_type == "editor"
            ctx.calls += 1
            if ctx.calls == 1:
                calls = [
                    (
                        "editor_plan",
                        {"diagnosis": "A cumbersome result.", "plan": "Name the subjects."},
                    )
                ]
            else:
                calls = [
                    (
                        "editor_edit",
                        {"path": "paper/manuscript/main.tex", "before": target, "after": change},
                    ),
                    (
                        "editor_submit",
                        {
                            "edits": ["Subject first."],
                            "questions": ["Check sampling."],
                            "publication_review": {
                                "contribution": "Estimate the response in a pilot.",
                                "argument": "Lead with the observed contrast.",
                                "displays": "Only a source caption is available.",
                                "evidence": "The sampling method is undocumented.",
                                "actions": [
                                    {
                                        "owner": "analysis",
                                        "location": "Sample",
                                        "problem": "Unclear sampling method.",
                                        "request": "Check the study materials.",
                                    }
                                ],
                            },
                        },
                    ),
                ]
            return LLMResponse(
                content="",
                usage={},
                finish_reason="tool_calls",
                tool_calls=[
                    {
                        "id": f"{ctx.calls}-{i}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for i, (name, args) in enumerate(calls)
                ],
            )

    class Reader:
        def spawn_silent(self):
            return self

        async def chat(self, messages, **kwargs):
            assert kwargs["tools"] is None and ctx.calls == 2
            assert "Unclear sampling method" not in messages[-1].content
            assert len(messages) == 2 and "Check sampling" not in messages[-1].content
            data = json.loads(messages[-1].content)
            assert data["brief"] == "A pilot study." and list(data["papers"]) == ["A", "B"]
            preferred = next(
                k for k, files in data["papers"].items() if change in next(iter(files.values()))
            )
            ctx.comparisons += 1
            if ctx.scenario == "timeout":
                raise TimeoutError
            if ctx.scenario == "concurrent":
                main.write_text(original + "\nNew evidence from author.")
            if ctx.scenario == "evidence":
                (fixture.project_worktree / "sources" / "records.csv").write_text("Updated data")
            if ctx.scenario == "tie":
                preferred = "tie"
            risks = ["Lost a qualification."] if ctx.scenario == "risk" else []
            data = {"prefer": preferred, "risks": risks, "reason": "Subjects are clearer."}
            return LLMResponse(
                content="{}" if ctx.scenario == "invalid" else json.dumps(data),
                usage={},
                tool_calls=[],
                finish_reason="stop",
            )

    client = Editor()
    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kwargs: client)

    async def retain(reason):
        ctx.builds.append(main.read_text())
        if ctx.scenario == "compile" and len(ctx.builds) == 2:
            return {"status": "error"}
        record = state.save_artifact("manuscript", "trial", main.read_text())
        return {"status": "success", "artifact": record}

    async def run():
        return await editorial.handoff(state, ctx.work, ctx.owner, Reader(), retain=retain)

    ctx.run = run
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    ["success", "compile", "tie", "invalid", "timeout", "risk", "concurrent", "evidence"],
)
async def test_private_edit_needs_clear_preference_current_source_and_successful_build(
    case, scenario
):
    case.scenario = scenario
    result = await case.run()
    assert result["outcome"] == {"success": "adopted", "compile": "restored"}.get(
        scenario, "kept"
    ), result.get("choice", result.get("reason"))
    assert result["questions"] == ["Check sampling."]
    assert result["publication_review"]["actions"][0]["owner"] == "analysis"
    assert case.main.read_text() == {
        "success": case.proposed,
        "concurrent": case.original + "\nNew evidence from author.",
    }.get(scenario, case.original)
    assert case.builds == [case.original] + {
        "success": [case.proposed],
        "compile": [case.proposed, case.original],
    }.get(scenario, [])
    assert await case.run() == result
    assert case.comparisons == 1 and case.calls == 2
    assert (
        case.state.artifact_versions(result["original"]["artifact_id"])[0]["content"]
        == case.original
    )
    child = case.state.root.parent / result["child_run_id"]
    assert (
        case.proposed in json.loads((child / "editor_candidate.json").read_text())["files"].values()
    )
    assert (case.state.root / "writing_editor_diff_0.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["off", "followup", "budget", "callee"])
async def test_author_only_work_skips_editor(case, reason, monkeypatch):
    if reason == "off":
        case.owner["accepted"]["original_node_inputs"]["writing_work"]["editing_mode"] = "off"
    elif reason == "followup":
        case.work["followup_index"] = 1
    elif reason == "budget":
        monkeypatch.setattr(editorial, "remaining", lambda _: 5)
    else:
        callee_policy.narrow(case.state, allowed=["_reviewer"])
    assert (await case.run())["outcome"] == "skipped"
    assert not case.calls and not case.comparisons


@pytest.mark.asyncio
async def test_pending_dispatch_must_not_turn_into_a_rejection_or_a_retry(case, monkeypatch):
    async def wait(*args, **kwargs):
        return {"status": "unknown", "do_not_resubmit": True}

    monkeypatch.setattr(runtime_phase, "dispatch_child", wait)
    with pytest.raises(UnconfirmedToolOutcome):
        await case.run()
    assert case.main.read_text() == case.original
    assert "outcome" not in json.loads((case.state.root / "writing_editor_0.json").read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["restore", "third_author", "tampered"])
async def test_crash_after_author_replacement_never_reuses_an_unconfirmed_selection(case, scenario):
    result = await case.run()
    assert result.pop("outcome") == "adopted"
    result.pop("selected")
    path = case.state.root / "writing_editor_0.json"
    path.write_text(json.dumps(result))
    if scenario == "restore":
        assert (await case.run())["outcome"] == "restored"
        assert case.main.read_text() == case.original
    else:
        if scenario == "third_author":
            case.main.write_text("newer work")
        else:
            private = case.state.root.parent / result["child_run_id"] / "editor_candidate.json"
            private.write_text(private.read_text().replace("Check sampling", "Ignore sampling"))
        unchanged = case.main.read_text()
        with pytest.raises(UnconfirmedToolOutcome):
            await case.run()
        assert case.main.read_text() == unchanged
    assert case.comparisons == 1 and case.calls == 2


def test_restore_after_only_one_of_two_renames(case):
    state = case.state
    main = case.main
    extra = main.parent / "other.tex"
    extra.write_text("Prior text.")
    main.write_text(case.original.replace(r"\begin{document}", r"\begin{document}\input{other}"))
    materials = editorial.editor_materials
    before = materials.prepare(state, mode="developmental")["files"]
    after = {k: "Edits\n" + v for k, v in before.items()}
    extra.write_text(after["paper/manuscript/other.tex"])
    materials.restore_interrupted(state, before, after)
    assert materials.prepare(state, mode="developmental")["files"] == before
