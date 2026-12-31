"""A coordinator can forward Data's actual publication, never invent a child receipt."""
import json
from pathlib import Path

import pytest
import pytest_asyncio

from core.llm import LLMClient, LLMResponse
from core.state import State
from core.tool_registry import execute as execute_tool
from nodes.experiment.tests import test_060_parent_contract_dispatch as contracts
from nodes.experiment.tools import contract_audit as audit


def _tool(name, **arguments):
    return LLMResponse(
        content="", finish_reason="tool_calls", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        tool_calls=[{"id": f"call_{name}", "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments),
        }}],
    )


@pytest_asyncio.fixture
async def forwarded(tmp_path, monkeypatch, request):
    mode = getattr(request, "param", "formal")
    if mode == "study":
        create = contracts._worktree

        def managed_worktree(path):
            root = create(path)
            descriptor = root / ".research/workspace.json"
            descriptor.parent.mkdir(exist_ok=True)
            descriptor.write_text(json.dumps({"version": 1, "workspace_id": "study", "project_id": "forwarded-data"}))
            return root

        monkeypatch.setattr(contracts, "_worktree", managed_worktree)
    fixture = await contracts._initial_contract(tmp_path, monkeypatch, project_id="forwarded-data", max_turns=4)
    parent = fixture["parent"]
    parent.hook_state["_callable_nodes"] = ["data", "experiment"]
    if mode == "study":
        # Model a parent session created before the study was selected.
        # Its actual dispatch edges still carry the research scope.
        (parent.root / ".research-scope").unlink()
    request = {
        "request_kind": "formal_input_preparation",
        "purpose": "Prepare the solver inputs.",
        "scientific_parameters": "frozen_prereg_only",
        "source_prereg_artifact_id": fixture["binding"]["artifact_id"],
        "required_assets": [{"name": "sample.csv", "format": "CSV", "purpose": "solver input"}],
        "acceptance": {"columns": ["sample", "count"]},
    }
    if mode == "partial":
        request["required_assets"].append({"name": "extra.csv", "format": "CSV", "purpose": "metadata"})
    dispatched = {"research_question": "Survey sample availability."} if mode == "survey" else request
    published = fixture["worktree"] / "data/sample.csv"
    published.write_text("sample,count\nA,4\n", encoding="utf-8")
    answers = iter([
        _tool("deliver_data", files=[str(published)], summary="Published the selected sample counts."),
        LLMResponse(content="Published the file.", tool_calls=[], finish_reason="stop", usage={}),
    ])

    async def script(*args, **kwargs):
        return next(answers)

    monkeypatch.setattr(LLMClient, "chat", script)
    result = await execute_tool("run_node", parent, node_type="data", node_inputs=dispatched,
                                user_note="Prepare the frozen inputs.", resume_run_id="fresh")
    assert result.get("child_status") == ("incomplete" if mode == "partial" else "completed"), result
    dataset, = [a for a in result["all_child_artifacts"] if a["type"] == "dataset"]
    assert dataset["version"] == 1 and dataset["content_hash"]
    aid = dataset["id"]
    children = []
    new = State.new

    def capture(**kwargs):
        child = new(**kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(State, "new", staticmethod(capture))
    answers = iter([_tool("finish", outcome="blocked", summary="Fixture stops before execution.",
                          blocker={"blocker_id": "probe", "summary": "Do not start the solver."})])
    if mode == "consume":
        dispatched = json.loads(parent.read_artifact(aid)["content"])["request"]
        assert dispatched["source_prereg_content_hash"] == fixture["binding"]["content_hash"]
        answers = iter([
            _tool("validate_data_request_spec", spec=json.dumps(request)),
            _tool("verify_dataset_consumption", dataset_artifact_id=aid,
                  spec_id=dispatched["handoff_envelope"]["spec_id"]),
            *answers,
        ])
    experiment = await execute_tool(
        "run_node", parent, node_type="experiment",
        task_instance_uuid=fixture["task_instance_uuid"],
        task_contract_digest=fixture["contract"]["task_contract_digest"],
        node_inputs={"experiment_spec": "Inspect the selected solver inputs."},
        forward_artifact_ids=[aid], user_note="Verify the selected data.", resume_run_id="fresh",
    )
    assert experiment.get("child_status") == "blocked", experiment
    state, = children
    if mode == "consume":
        verified, = [event for event in contracts._events(state.transcript_path)
                     if event["event"] == "dataset_consumption_verification"]
        assert verified["passed"], verified
    registration = await audit._validate_data_request_spec(state, json.dumps(request))
    assert registration["status"] == "success", registration
    return state, parent, registration["spec_id"], aid, result["child_run_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", ["consume", "study"], indirect=True)
async def test_consumes_actual_forwarded_delivery_without_dispatch_or_fallback(forwarded):
    state, parent, sid, aid, producer = forwarded
    result = await audit._verify_dataset_consumption(state, aid, sid)
    assert result["status"] == "success", result
    assert result["upstream_data_source"]["producer_run_id"] == producer
    assert result["upstream_data_source"]["dispatcher_run_id"] == parent.run_id
    assert result["scientific_verification"] == "not_performed"
    assert (await audit._dispatch_data_request(state, sid, user_note="Do not repeat."))["status"] == "error"
    entry = audit.load_input_delivery_ledger(state)["specs"][sid]
    assert "data_dispatch_receipt" not in entry["delivery"]
    assert entry["delivery"]["upstream_data_source"] == result["upstream_data_source"]
    errors, _ = audit._managed_data_dispatch_receipt_errors(
        state, sid, entry["request"], entry["delivery"], require_blocked_report=True)
    assert errors == ["managed_data_dispatch_receipt_missing"]
    assert audit.audit_input_delivery_for_execution(state, aid)["passed"]
    # The action must read durable evidence again, including changed/deleted files.
    data = Path(result["file_bindings"]["sample.csv"])
    original = data.read_bytes()
    data.write_bytes(b"changed")
    assert not audit.audit_input_delivery_for_execution(state, aid)["passed"]
    data.write_bytes(original)
    manifest = Path(result["manifest_path"])
    saved_manifest = manifest.read_bytes()
    manifest.write_text("{}")
    assert not audit.audit_input_delivery_for_execution(state, aid)["passed"]
    manifest.write_bytes(saved_manifest)
    assert audit.audit_input_delivery_for_execution(state, aid)["passed"]
    child = state.root.parent / producer
    with (child / "transcript.jsonl").open("a") as log:
        first = next(e for e in contracts._events(child / "transcript.jsonl") if e["event"] == "run_start")
        log.write(json.dumps(first) + "\n")
    assert not audit.audit_input_delivery_for_execution(state, aid)["passed"]
    assert [e["child_node_type"] for e in contracts._events(parent.transcript_path)
            if e["event"] == "subagent_call_start"] == ["data", "experiment"]


@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", ["survey", "partial"], indirect=True)
async def test_not_formal_but_reports_reusable_bytes(forwarded):
    state, _, sid, aid, _ = forwarded
    result = await audit._verify_dataset_consumption(state, aid, sid)
    assert result["error_code"] == "formal_input_requires_dispatch_receipt", result
    assert result["inspection_only"] and result["asset_review"]["matched_count"] == 1
    assert result["available_assets"] == ["sample.csv"]
    if result["upstream_data_issue"] == "upstream_delivery_incomplete":
        assert result["asset_review"]["missing"] == ["extra.csv"]
    else:
        assert result["upstream_data_issue"] == "upstream_request_mismatch"
    assert not audit.load_input_delivery_ledger(state)["specs"][sid]["delivery"].get("verified")


@pytest.mark.asyncio
async def test_mismatches_never_replace_missing_direct_evidence(forwarded):
    state, parent, sid, aid, producer = forwarded
    child = state.root.parent / producer
    entry = audit.load_input_delivery_ledger(state)["specs"][sid]
    spec = entry["request"]
    for change in ({"purpose": "Another purpose"}, {"acceptance": {"columns": ["new"]}},
                   {"source_prereg_version": 2}, {"source_prereg_content_hash": "0" * 64},
                   {"required_assets": [{**spec["required_assets"][0], "format": "TSV"}]}):
        result = audit._inspect_delivered_dataset(state, aid, sid, {**spec, **change}, entry["delivery"])
        assert result["upstream_data_issue"] == "upstream_request_mismatch", result
    # Neither a caller-supplied child ID nor a broken direct receipt can redirect admission.
    broken = {"data_dispatch_receipt": {"child_run_id": producer}}
    rejected = audit._inspect_delivered_dataset(state, aid, sid, spec, broken)
    assert rejected["error"] == "managed_data_dispatch_receipt_invalid"
    state.hook_state["forwarded_input_ids"] = []
    assert (await audit._verify_dataset_consumption(state, aid, sid, child_run_id=producer))[
        "upstream_data_issue"] == "dataset_not_selected"
    state.hook_state["forwarded_input_ids"] = [aid]
    for name, changes in (
        ("summary.json", [{"project_id": "other"}, {"session_id": "other"}, {"tenant_id": "other"},
                          {"status": "paused"}, {"artifacts": []},
                          {"node_task_outcome": {"outcome": "failed"}}]),
        ("first_turn_node_inputs.json", [{"input_source": {}}, {"values": {}}, {"digest": "0" * 64}]),
    ):
        path = child / name
        original = path.read_text()
        for change in changes:
            path.write_text(json.dumps({**json.loads(original), **change}))
            failure = await audit._verify_dataset_consumption(state, aid, sid)
            assert failure.get("error_code") == "formal_input_requires_dispatch_receipt", failure
        path.write_text(original)
    scope_marker = child / ".research-scope"
    scope_marker.write_text("unrelated workspace")
    assert (await audit._verify_dataset_consumption(state, aid, sid))["status"] == "error"
    scope_marker.unlink()
    # Losing the parent's original return is not repairable from child-supplied fields.
    path = parent.transcript_path
    original = path.read_text()
    path.write_text(original.replace('"returned_artifacts_sha256":', '"unavailable":'))
    assert (await audit._verify_dataset_consumption(state, aid, sid))[
        "upstream_data_issue"] == "upstream_dataset_version_mismatch"
    path.write_text("".join(line for line in original.splitlines(keepends=True)
                            if json.loads(line).get("child_run_id") != producer))
    assert (await audit._verify_dataset_consumption(state, aid, sid))[
        "upstream_data_issue"] == "upstream_dispatch_unconfirmed"
    path.write_text(original)
    assert (await audit._verify_dataset_consumption(state, aid, sid))["passed"]
    # A new native revision of the same name, even by Data itself, wasn't returned.
    data = State.reopen("data", state.root.parent, producer, state.project_id,
                        session_id=state.session_id, project_worktree=state.project_worktree)
    prior = data.read_artifact(aid)
    saved = data.save_artifact("dataset", prior["name"], prior["content"] + "\n", metadata=prior["metadata"])
    assert saved["id"] == aid and saved["version"] > prior["version"]
    changed = audit.audit_input_delivery_for_execution(state, aid)
    assert not changed["passed"]
    assert changed["package_checks"][sid]["upstream_data_issue"] == "upstream_dataset_version_mismatch"
