"""Real versioned Analysis records, real commissioning and scripted scientific opinions."""

import pytest

from core import continuous_research, manuscript_evidence
from core import research_target as target
from core.conversation_store import restore_snapshot, state_snapshot
from core.research_intake import record_human_input
from core.research_state_reader import HEAD_STEM
from nodes.analysis.tools.research_state import _update_research_state
from shared.tools.library.runtime_control import _runtime_control
from tests import test_continuous_question_case as case
from tests.test_manuscript_evidence import PAPER
from tests.test_study_feedback import _run

owner = case.owner
project = case.project
A = dict(id="A", proposition="A beats the strong baseline.", status="active")
B = dict(id="B", proposition="B beats the strong baseline.", status="active")
LOG = dict(id="log", proposition="Timing logs were written.", status="active")
OBJECTIVE = "Improve the method under matched compute and quality constraints."


def start(owner):
    owner.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True)
    owner.hook_state["_callable_nodes"].append("writing")
    analyst = _run(owner, "analysis")
    analyst.hook_state["continuous_research_context"] = True
    return analyst


async def save(analyst, *rows, **extra):
    result = await _update_research_state(
        analyst,
        verdict="continue",
        hypotheses=list(rows),
        change_reason="Record the actual controlled test.",
        **extra,
    )
    assert result["status"] == "success", result


def request(owner, keys, **overrides):
    version = owner.read_artifact(HEAD_STEM)
    source = {k: version[k] for k in ("version", "content_hash")}
    return dict(
        objective=OBJECTIVE,
        source=dict(source, artifact_id=HEAD_STEM),
        required_all=keys,
        **overrides,
    )


async def select(owner, plan):
    return await _runtime_control(
        state=owner,
        action="bind_research_target",
        target=plan,
        reasoning="The old explanation fails. Test an intervention on held-out samples.",
    )


def judgment(row, filename, status="supported"):
    return dict(row, status=status, evidence=[filename])


def article(row):
    return dict(
        case.CASE,
        claim=row["proposition"],
        supported_question_ids=[row["id"]],
        unresolved_impact="A failed. This result stands independently.",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unbound", "incidental", "joint", "success", "replacement"])
async def test_real_review_cannot_promote_an_incidental_success(owner, monkeypatch, mode):
    analyst = start(owner)
    owner.hook_state[target.REQUIRED] = True
    await save(analyst, A, B, LOG)
    if mode != "unbound":
        keys = ["A", "B"] if mode == "joint" else ["A"]
        selection = request(owner, keys)
        outcome = await select(owner, selection)
        assert outcome["status"] == "success", outcome
        assert await select(owner, selection) == outcome
        assert target.binding(owner) == outcome["binding"]
    (owner.project_worktree / "logs.txt").write_text("A tied. Timing logs exist.")
    failed = judgment(A, "logs.txt", "refuted")
    logged = judgment(LOG, "logs.txt")
    if mode == "replacement":
        await save(analyst, failed, B, logged)
        assert (await select(owner, request(owner, ["B"])))["status"] == "error"
        prior = target.binding(owner)
        outcome = await select(owner, request(owner, ["B"], previous_binding=prior))
        assert outcome["status"] == "success", outcome
        assert outcome["binding"] != prior
    source = "heldout.txt"
    (owner.project_worktree / source).write_text("Same compute. Held-out accuracy 67 vs 60.")
    winner = judgment(B if mode == "replacement" else A, source)
    if mode in ("unbound", "incidental"):
        await save(analyst, failed, B, logged)
        winner, source = logged, "logs.txt"
    elif mode == "replacement":
        await save(analyst, failed, winner, logged)
    else:
        await save(analyst, winner, B, logged)
    await case.review(owner, monkeypatch, article(winner), source)
    paper = dict(PAPER)
    blocked = manuscript_evidence.before_manuscript(owner, paper)
    if mode not in {"success", "replacement"}:
        assert blocked and blocked["child_started"] is False
        assert manuscript_evidence._REVIEW not in owner.hook_state
        assert owner.hook_state["_research_last_opinion"]["hold"]
        assert (
            manuscript_evidence.before_manuscript(
                owner, {"writing_work": {"scope": "focused_edit"}}
            )
            is None
        )
        return
    assert blocked is None, blocked
    assert paper["scientific_assessment_refs"]
    proof = owner.hook_state[manuscript_evidence._REVIEW]["research_target"]
    assert proof["binding"] == target.binding(owner)
    permit = owner.hook_state[manuscript_evidence._REVIEW]["report"]
    assert target.checked_claims(proof, permit, []) == [winner["id"]]
    writer, reviewer = _run(owner, "writing"), _run(owner, "_reviewer")
    target.attach_review_target(owner, writer, paper)
    job = target.attach_review_target(writer, reviewer, {"source_node_type": "writing"})
    assert f"[{winner['id']}]" in job["rubric_hint"]
    sha = proof["confirmed"][winner["id"]][0]
    ref = {"sha256": "sha256:" + sha, "location": f"[{winner['id']}] row 1"}
    checks = [
        {
            "status": "supported",
            "target_id": "claim1",
            "references": [ref],
            **target.review_stamp(reviewer),
        }
    ]
    assert not target.checked_claims(proof, permit, checks)
    assert target.checked_claims(proof, dict(permit, version=19), checks)
    target.attach_review_target(owner, writer, {"task": "A standalone edit"})
    assert not target.review_stamp(writer)
    (owner.project_worktree / source).write_text("changed after verification")
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))


@pytest.mark.asyncio
async def test_versioned_goal_survives_recovery_but_not_a_changed_mandate(owner):
    analyst = start(owner)
    await save(analyst, A, B)
    plan = request(owner, ["A", "B"])
    assert (await select(analyst, plan))["status"] == "error"
    malformed = dict(plan, source=dict(plan["source"], content_hash="fake"))
    assert (await select(owner, malformed))["status"] == "error"
    assert (await select(owner, request(owner, ["unknown"])))["status"] == "error"
    bound = await select(owner, plan)
    assert bound["status"] == "success", bound
    snapshot = state_snapshot(owner)
    owner.hook_state.pop(target.KEY)
    assert target.coverage(owner)[1]
    restore_snapshot(owner, snapshot)
    assert target.binding(owner) == bound["binding"]
    weaker = request(owner, ["B"], previous_binding=bound["binding"])
    assert (await select(owner, weaker))["status"] == "error"
    record_human_input(owner, "Switch to evaluating a different phenomenon.")
    assert not target.current(owner)
    assert target.coverage(owner)[1]


@pytest.mark.asyncio
async def test_renamed_discovery_bytes_are_not_new_confirmation(owner):
    analyst = start(owner)
    for path in ["discovery.txt", "renamed.txt"]:
        (owner.project_worktree / path).write_text("Identical exploratory data")
    old = judgment(LOG, "discovery.txt")
    await save(analyst, A, old)
    assert (await select(owner, request(owner, ["log"])))["status"] == "error"
    assert (await select(owner, request(owner, ["A"])))["status"] == "success"
    await save(analyst, judgment(A, "renamed.txt"), old)
    assert "独立" in target.coverage(owner)[1]


@pytest.mark.asyncio
async def test_new_target_sees_results_returned_between_bindings(owner, monkeypatch):
    analyst = start(owner)
    await save(analyst, A, B)
    earlier = await select(owner, request(owner, ["A"]))
    source = owner.project_worktree / "result.txt"
    source.write_text("Result observed while A was active.")
    import hashlib

    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(
        "core.study_feedback.study_status",
        lambda state: [{"returned_artifacts": [{"content_hash": sha}]}],
    )
    later = await select(owner, request(owner, ["B"], previous_binding=earlier["binding"]))
    assert later["status"] == "success", later
    assert sha in target.current(owner)["known"]["B"]
    await save(analyst, A, judgment(B, "result.txt"))
    assert "独立" in target.coverage(owner)[1]


@pytest.mark.asyncio
async def test_required_issues_and_changed_question_cannot_be_waived(owner):
    analyst = start(owner)
    issue = dict(
        id="base",
        claim=A["proposition"],
        question="Does it beat distillation?",
        role="critical",
        question_id="A",
    )
    await save(analyst, A, issue_updates=[issue])
    bound = await select(owner, request(owner, ["A"], required_issues=["base"]))
    assert bound["status"] == "success"
    (owner.project_worktree / "ab.txt").write_text("Aligned evaluation by sample")
    await save(analyst, judgment(A, "ab.txt"))
    assert "base" in target.coverage(owner)[1]
    assert (await select(owner, request(owner, ["A"], previous_binding=bound["binding"])))[
        "status"
    ] == "error"
    await save(analyst, dict(judgment(A, "ab.txt"), proposition="Logging works."))
    assert "原命题" in target.coverage(owner)[1]


def test_shared_file_is_not_a_crosswalk_for_an_omitted_claim():
    permit = {"artifact_id": "opinion", "version": 1}
    proof = {"binding": "first", "confirmed": {"A": ["same"], "B": ["same"]}}
    a = {"path": "test.csv", "sha256": "same", "location": "[A] column one"}
    b = dict(a, location="[B] column two")
    review = {
        "target_id": "conclusion",
        "status": "supported",
        "references": [a],
        "research_target_review": target.digest([permit, proof]),
    }
    assert target.checked_claims(proof, permit, [review]) == ["B"]
    review["references"].append(b)
    assert not target.checked_claims(proof, permit, [review])
    assert target.checked_claims(proof, dict(permit, version=2), [review]) == ["A", "B"]
    assert target.checked_claims(proof, permit, [dict(review, status="unverified")]) == ["A", "B"]


def test_bad_target_checkpoint_cannot_fall_back_to_ordinary_writing(owner):
    owner.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True)
    owner.hook_state[target.KEY] = ["damaged"]
    assert target.current(owner) is None and target.coverage(owner)[1]
    assert manuscript_evidence.before_manuscript(owner, dict(PAPER))["child_started"] is False


@pytest.mark.parametrize("omit", [False, True])
def test_real_snapshot_review_needs_question_specific_references(tmp_path, monkeypatch, omit):
    """Exercise the real claim builder, evidence manifest and final delivery checks."""
    import hashlib

    from core import review_revision
    from core.science_evidence import collect_science_evidence
    from core.state import State
    from nodes.writing.tests.test_project_native_review import _bound_author
    from tests.test_science_evidence import _write

    author = _bound_author(tmp_path)
    author.session_id = "research"
    parent = State.new(
        "_orchestrator",
        tmp_path / "runs",
        project_id=author.project_id,
        project_worktree=author.project_worktree,
        session_id=author.session_id,
    )
    table = author.project_worktree / "paper" / "analysis" / "results.csv"
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_text("sample,quality,cost\nnew,0.78,0.6\n")
    value = hashlib.sha256(table.read_bytes()).hexdigest()
    proof = {"binding": "prospective", "confirmed": {"A": [value], "B": [value]}}
    permit = {"artifact_id": "pinned-opinion", "version": 1}
    parent.hook_state[target.REQUIRED] = True
    parent.hook_state[manuscript_evidence._REVIEW] = {"research_target": proof, "report": permit}
    monkeypatch.setattr(target, "binding", lambda state: "prospective")
    monkeypatch.setattr(manuscript_evidence, "_current_review", lambda *args: permit)
    target.attach_review_target(parent, author, {"scientific_assessment_refs": [permit]})
    original = review_revision.claim_check

    def dispatch(reviewer, subject_id, check):
        target.attach_review_target(author, reviewer, {"source_node_type": "writing"})
        references = [{"path": str(table), "location": "[A] column two"}]
        if not omit:
            references.append({"path": str(table), "location": "[B] column three"})
        return original(reviewer, subject_id, dict(check, references=references))

    monkeypatch.setattr(review_revision, "claim_check", dispatch)
    paper, _ = _write(author, monkeypatch, data=False)
    facts = collect_science_evidence(parent, manuscript_id=paper)
    assert facts["ready"] is not omit, facts["gaps"]
    if omit:
        assert any("确认材料引用 B" in gap for gap in facts["gaps"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keys", "issues"),
    [([A["proposition"]], []), (["A"], ["A"]), ([A["proposition"]], ["A"])],
    ids=["prose-instead-of-id", "hypothesis-as-issue", "both-fields-confused"],
)
async def test_misplaced_question_ids_leave_the_target_retryable(owner, keys, issues):
    """Observed coordinator mistakes must not silently bind the wrong target."""
    analyst = start(owner)
    owner.hook_state[target.REQUIRED] = True
    await save(analyst, A, LOG)
    failed = await select(owner, request(owner, keys, required_issues=issues))
    assert failed["error_code"] == "invalid_research_target"
    assert target.KEY not in owner.hook_state
    corrected = await select(owner, request(owner, ["A"]))
    assert corrected["status"] == "success"
    assert target.current(owner)["required_all"] == ["A"]
    assert target.current(owner)["required_issues"] == []


@pytest.mark.asyncio
async def test_real_request_projects_current_ids_and_allows_in_place_correction(owner):
    """Use the production loop and registry. Only the provider is scripted."""
    import json

    from core.agent_loop import run_loop
    from core.llm import LLMMessage
    from core.loader import load_harness
    from nodes.writing.tests.test_complete_work_owner_loop import response

    analyst = start(owner)
    owner.hook_state[target.REQUIRED] = True
    (owner.project_worktree / "logs.txt").write_text("A timing log exists.")
    auxiliary = judgment(LOG, "logs.txt")
    await save(analyst, auxiliary, A)
    first = request(owner, ["A"])
    seen = []

    class Coordinator:
        async def chat(self, messages, **kwargs):
            tools = {t["function"]["name"]: t["function"] for t in kwargs["tools"]}
            fields = tools["runtime_control"]["parameters"]["properties"]
            selected = fields["target"]["properties"]
            seen.append(selected)
            if len(seen) == 1:
                assert selected["required_all"]["items"]["enum"] == ["A"]
                assert selected["required_issues"]["maxItems"] == 0
                assert "enum" not in selected["required_issues"]["items"]
                assert "bind_research_target" in fields["reasoning"]["description"]
                assert A["proposition"] not in json.dumps(tools)
                # Analysis writes a new version while this request is in flight.
                issue = dict(
                    id="gap", claim=B["proposition"], question="Equal compute?",
                    role="critical", question_id="B",
                )
                await save(analyst, auxiliary, A, B, issue_updates=[issue, dict(issue, id="minor", role="open")])
                return response("runtime_control", dict(
                    action="bind_research_target", target=first, reasoning="Matched comparison."
                ), call_id="stale")
            if len(seen) == 2:
                result = json.loads(next(m.content for m in messages if m.role == "tool"))
                assert result["error_code"] == "invalid_research_target"
                retry = result["retry"]
                assert [h["id"] for h in retry["hypotheses"]] == ["A", "B"]
                assert retry["hypotheses"][1]["proposition"] == B["proposition"]
                assert retry["critical_issues"] == [
                    {"id": "gap", "question": "Equal compute?", "question_id": "B"}
                ]
                assert selected["required_all"]["items"]["enum"] == ["A", "B"]
                assert selected["required_issues"]["items"]["enum"] == ["gap"]
                source = {k: spec["enum"][0] for k, spec in selected["source"]["properties"].items()}
                assert source == retry["source"] == request(owner, ["B"])["source"]
                assert source != first["source"]
                corrected = dict(source=source, objective=OBJECTIVE, required_all=["B"], required_issues=["gap"])
                return response("runtime_control", dict(
                    action="bind_research_target", target=corrected, reasoning="Matched compute for B."
                ), call_id="corrected")
            assert selected["previous_binding"]["enum"] == [target.binding(owner)]
            return response(text="Bound.")

    await run_loop(load_harness("_orchestrator"), owner, [LLMMessage(role="user", content=OBJECTIVE)], Coordinator())
    assert len(seen) >= 3
    assert target.current(owner)["required_all"] == ["B"]
    assert target.current(owner)["required_issues"] == ["gap"]
    assert seen[0]["required_all"]["items"]["enum"] == ["A"]
    assert "enum" not in target.SCHEMA["properties"]["required_all"]["items"]


@pytest.mark.asyncio
async def test_missing_reasoning_does_not_guess_target_or_return_choices_to_another_node(owner):
    analyst = start(owner)
    await save(analyst, A, B)
    plan = request(owner, ["B"])
    failed = target.bind(owner, plan, "")
    assert "reasoning" in failed["retry"]["guidance"]
    assert target.KEY not in owner.hook_state
    assert "retry" not in target.bind(analyst, plan, "Must fail")
    assert target.choices(analyst) is None
    assert (await select(owner, plan))["status"] == "success"
