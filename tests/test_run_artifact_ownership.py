"""Shared scientific access does not make a previous run's outputs current work."""
from core.state import State
from nodes.writing.tests.test_project_native_review import _bound_author


def test_missing_submission_keeps_public_finding_and_recovers_on_real_submission(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from core.loop_hooks import HookContext
    from core.loader import load_harness
    from core.review_findings import receive
    from core.task_outcome import task_outcome
    from core.tool_registry import execute
    from nodes._reviewer.hooks import _finish_review, _missing_actual_opinion
    from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject
    from nodes.writing.tools.w_referee import _record_review

    author = _bound_author(tmp_path)
    first = _subject(author, "first")
    other = _subject(author, "other")
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": first["id"], "source_node_type": "writing"}
    ctx = HookContext(harness=load_harness("_reviewer"), state=reviewer, messages=[], turn=3)
    text = "The value printed in the figure disagrees with its caption."
    wrong = asyncio.run(execute("record_manuscript_finding", reviewer, artifact_under_review=other["id"], key="wrong", text=text))
    assert wrong["status"] == "error"
    wrong = asyncio.run(execute("submit_scientific_review", reviewer, artifact_under_review=other["id"], review={"summary": text}))
    assert wrong["status"] == "error"
    result = asyncio.run(execute("record_manuscript_finding", reviewer, key="figure numerator", text=text))
    assert result["status"] == "success" and not result["complete_review"]
    attempt = {"render": {"source_revision": "v1"}, "round": 1, "subject_artifact_id": first["id"]}
    receipt = asyncio.run(_record_review(author, attempt, {"child_run_id": reviewer.run_id, "child_status": "error"}))
    assert receipt["status"] == "error" and receipt["published_findings"][0]["text"] == text
    partial = asyncio.run(_record_review(author, attempt, {"child_run_id": reviewer.run_id, "child_status": "incomplete"}))
    assert partial["status"] == "partial" and not partial["complete_review"] and "next" in partial
    assert not receive(author, reviewer.run_id, other["id"])
    assert not receive(author, "../", first["id"])
    assert _missing_actual_opinion(ctx)
    _finish_review(ctx, SimpleNamespace(status="completed"))
    assert task_outcome(reviewer)["outcome"] == "partial"
    assert not reviewer.list_artifacts("review_critique", own_only=True)
    opinion = asyncio.run(execute("submit_scientific_review", reviewer, review={"summary": text}))
    assert opinion["status"] == "success", opinion
    assert not _missing_actual_opinion(ctx)
    _finish_review(ctx, SimpleNamespace(status="completed"))
    assert task_outcome(reviewer)["outcome"] == "success"


def test_scheduler_assignment_with_only_prose_needs_its_own_native_opinion(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from core.tool_registry import execute
    from core.task_outcome import task_outcome
    from nodes._reviewer.hooks import _finish_review
    from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject
    from core.review_findings import receive

    author = _bound_author(tmp_path)
    subject = _subject(author, "subject")
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"task": "Read the supplied paper.", "source_node_type": "writing"}
    ctx = SimpleNamespace(state=reviewer, turn=1)
    _finish_review(ctx, SimpleNamespace(status="completed"))
    assert task_outcome(reviewer)["outcome"] == "partial"
    note = asyncio.run(execute("record_manuscript_finding", reviewer, artifact_under_review=subject["id"],
                               key="inference", text="The claim extends beyond the experiment."))
    assert note["status"] == "success" and receive(author, reviewer.run_id, subject["id"])
    result = asyncio.run(execute("submit_scientific_review", reviewer, artifact_under_review=subject["id"],
                                 review={"summary": "The abstract should limit its inference to the measured sample."}))
    assert result["status"] == "success"
    _finish_review(ctx, SimpleNamespace(status="completed"))
    assert task_outcome(reviewer)["outcome"] == "success"


def test_checked_observations_survive_an_unsubmitted_review(tmp_path):
    from types import SimpleNamespace
    from nodes._reviewer.hooks import _finish_review
    from nodes._reviewer.tools.critique_builder import _DRAFT_KEY
    from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject
    from core.task_outcome import task_outcome
    import json

    author = _bound_author(tmp_path)
    subject = _subject(author, "subject")
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    row = {"target_id": "t1", "status": "unverified", "rationale": "The source lacks the original measurement."}
    reviewer.hook_state[_DRAFT_KEY] = {"_revision_subject_id": subject["id"], "final_claim_checks": [row]}
    _finish_review(SimpleNamespace(state=reviewer, turn=3), SimpleNamespace(status="completed"))
    [item] = reviewer.list_artifacts("review_critique", own_only=True)
    payload = json.loads(reviewer.read_artifact(item["id"])["content"])
    assert payload["final_claim_checks"] == [row] and payload["review_subject"]["artifact_id"] == subject["id"]
    assert task_outcome(reviewer)["outcome"] == "partial"
    ctx = SimpleNamespace(state=reviewer, turn=4)
    _finish_review(ctx, SimpleNamespace(status="completed"))
    assert len(reviewer.artifact_versions(item["id"])) == 1
    reviewer.hook_state[_DRAFT_KEY]["final_claim_checks"].append({**row, "target_id": "t2"})
    _finish_review(ctx, SimpleNamespace(status="completed"))
    versions = reviewer.artifact_versions(item["id"])
    assert len(versions) == 2
    assert len(json.loads(reviewer.read_artifact(item["id"])["content"])["final_claim_checks"]) == 2


def test_same_role_history_remains_readable_but_is_not_owned_by_new_run(tmp_path):
    first = _bound_author(tmp_path)
    old = first.save_artifact("manuscript", "first_actual_draft", "Original source")
    second = State.new("writing", first.root.parent, project_id=first.project_id,
                       project_worktree=first.project_worktree)
    assert second.read_artifact(old["id"])["content"] == "Original source"
    assert old["id"] in {a["id"] for a in second.list_artifacts("manuscript")}
    assert not second.list_artifacts("manuscript", own_only=True)
    new = second.save_artifact("manuscript", "second_actual_draft", "Actual new source")
    assert {a["id"] for a in second.list_artifacts("manuscript", own_only=True)} == {new["id"]}
    restored = State.reopen(node_type="writing", run_id=second.run_id, base_dir=second.root.parent,
        project_id=first.project_id, project_worktree=first.project_worktree)
    assert {a["id"] for a in restored.list_artifacts("manuscript", own_only=True)} == {new["id"]}


def test_prior_review_does_not_suppress_a_new_reviewers_actual_partial_opinion(tmp_path):
    from core.loop_hooks import HookContext
    from core.loader import load_harness
    from nodes._reviewer.hooks import _critique_landed, _land_partial_critique, _missing_actual_opinion
    from nodes._reviewer.tools.critique_builder import _DRAFT_KEY
    author = _bound_author(tmp_path)
    first = State.new("_reviewer", author.root.parent, project_id=author.project_id,
                      project_worktree=author.project_worktree)
    import asyncio
    from core.tool_registry import execute
    subject = author.save_artifact("manuscript", "actual_review_subject", "Actual supplied manuscript")
    first.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    asyncio.run(execute("submit_scientific_review", first, review={"summary": "Actual previous opinion"}))
    second = State.new("_reviewer", author.root.parent, project_id=author.project_id,
                       project_worktree=author.project_worktree)
    assert not _critique_landed(second)
    ctx = HookContext(harness=load_harness("_reviewer"), state=second, messages=[], turn=4)
    assert _missing_actual_opinion(ctx)
    second.hook_state[_DRAFT_KEY] = {"summary": "Actual new partial scientific opinion"}
    _land_partial_critique(ctx, None)
    current = second.list_artifacts("review_critique", own_only=True)
    assert len(current) == 1
    assert "Actual new partial scientific opinion" in second.read_artifact(current[0]["id"])["content"]
    from nodes.writing.tools.w_deliver import read_native_critique
    observed = asyncio.run(read_native_critique(author, second.run_id, current[0]["id"], subject["id"]))
    assert observed["status"] == "error"
    assert observed["partial_opinion"]["content"]["summary"] == "Actual new partial scientific opinion"
    assert not observed["partial_opinion"]["complete_review_credential"]
    assert not observed["partial_opinion"]["subject_binding_verified"]
    # The same notes cannot be attributed to a different actual reviewer.
    wrong_run = asyncio.run(read_native_critique(author, first.run_id, current[0]["id"], subject["id"]))
    assert wrong_run["status"] == "error" and "partial_opinion" not in wrong_run


def test_direct_referee_return_carries_the_subject_and_limits_of_approval(tmp_path):
    import asyncio
    import json

    from core.loader import load_harness
    from core.tool_registry import execute
    from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject
    from shared.tools import run_node

    author = _bound_author(tmp_path)
    subject = _subject(author, "working-manuscript")
    peer = _reviewer(author)
    peer.hook_state["node_inputs"] = {"source_node_type": "writing", "task": "Confirm the two revised captions."}
    submitted = asyncio.run(execute("submit_scientific_review", peer, artifact_under_review=subject["id"],
        review={"summary": "The two revised figure captions now agree.", "verdict": "approve",
                "review_scope": "Two captions only", "unverified_checks": ["Remaining manuscript"]}))
    assert submitted["status"] == "success", submitted
    records = peer.list_artifacts("review_critique", own_only=True)
    summary = {"run_id": peer.run_id, "state_dir": str(peer.root), "status": "completed",
               "artifacts": records, "project_workspace": {"paths": []}}
    result = run_node._finish_child(author, "_reviewer", {}, summary, load_harness("_reviewer"), None)
    opinion, = result["current_delivery"]["review_opinions"]
    assert opinion["artifact_id"] == records[0]["id"]
    assert opinion["review_subject"]["artifact_id"] == subject["id"]
    assert opinion["verdict"] == "approve" and opinion["review_scope"] == "Two captions only"
    assert opinion["unverified_checks"] == ["Remaining manuscript"]
    compact = run_node._compact_run_node_result(json.dumps(result))
    assert json.loads(compact.split("\n", 1)[1])["current_delivery"]["review_opinions"] == [opinion]


def test_project_opinion_carries_scoped_public_observations_with_optional_locators(tmp_path):
    import asyncio
    import hashlib
    import json
    from pathlib import Path
    from core.tool_registry import execute
    from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject

    author = _bound_author(tmp_path)
    manuscript = _subject(author, "project assignment")
    aid = manuscript["id"]
    record = author.read_artifact(aid)
    reviewer = _reviewer(author)
    pin = {"artifact_id": aid, "version": record["version"], "content_hash": record["content_hash"]}
    reviewer.hook_state["node_inputs"] = {"artifact_id": aid, "project_review_assignment": pin,
                                          "source_node_type": "_project"}

    data = Path(author.project_worktree) / "numbers.txt"
    data.write_text("measured\n0.32\n")
    (data.parent / "raw").mkdir()
    finding = {"key": "sample denominator", "text": "The stated denominator omits a group."}
    result = asyncio.run(execute("record_manuscript_finding", reviewer, **finding,
                                 evidence_paths=["raw", "numbers.txt:2", "absent.csv"]))
    assert result["status"] == "success", result
    published = result["published_finding"]
    assert published["evidence"] == [{"path": str(data), "location": "line 2",
                                      "sha256": hashlib.sha256(data.read_bytes()).hexdigest()}]
    assert [r["requested_locator"] for r in published["unbound_references"]["evidence"]] == ["raw", "absent.csv"]
    assert all(r["status"] == "unverified" for r in published["unbound_references"]["evidence"])
    result = asyncio.run(execute("submit_scientific_review", reviewer,
                                 review={"summary": "The tables were also compared."}))
    assert result["status"] == "success", result
    row = reviewer.list_artifacts("review_critique", own_only=True)[0]
    opinion = json.loads(reviewer.read_artifact(row["id"])["content"])
    assert opinion["summary"] == "The tables were also compared."
    assert opinion["published_findings"] == [{**published, "complete_review": False}]
    assert opinion["published_findings"][0]["subject"]["version"] == pin["version"]
    fetched = asyncio.run(execute("read_artifact", author, artifact_id=row["id"],
                                  finding_group="published_findings", finding_index=0))
    assert json.loads(fetched["content"])["text"] == finding["text"]
    from core.review_observations import review_observations
    assert any(item.get("field") == "published_findings" and item.get("text") == finding["text"]
               for item in review_observations(opinion)["findings"])


    reviewer.hook_state["node_inputs"]["project_review_assignment"] = {**pin, "version": pin["version"] + 1}
    wrong_version = asyncio.run(execute("record_manuscript_finding", reviewer, **finding))
    assert wrong_version["status"] == "error"
