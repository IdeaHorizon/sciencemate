"""A prospective test is a new, dated statement about one frozen protocol.

The declaration is a typed artifact. The proposal references it and the
immutable task contract copies this selection. No mutable dispatch cache
can change what an experiment or a later reviewer should read.
"""
from __future__ import annotations

import hashlib
import json

from core.artifact_capabilities import save_typed_artifact
from core.artifact_provenance import is_imported, true_producer
from core.naming import canonical_node_type
from core.planned_task_proposal import (
    ArtifactReference, PlannedTaskSelection, ProposalPending, select_for_contract,
)
from core.prereg_parameters import formal_execution_contract, same_parameters
from core.task_contract import TaskContractLog, compute_digest

DECLARATION = "prospective_test"
SCHEMA = "prospective-test/v1"
PROTOCOL_FIELDS = ("execution_contract", "expected_params", "runtime_params", "run_role")
FORMAL_USE = "confirmatory"
LEGACY_KEYS = frozenset({"prereg_artifact_id", "prereg_version", "prereg_content_hash"})
REDISPATCH = ("Ask Analysis to record the test and publish a planned task. Accept it with "
              "task(action='contract', proposal_reference=..., planned_task_key=...) and "
              "re-dispatch with task_instance_uuid and task_contract_digest. "
              "Do not supply legacy prereg fields in node_inputs.")


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _name(prereg: ArtifactReference, test_id: str) -> str:
    if not isinstance(test_id, str) or not test_id.strip() or len(test_id) > 128:
        raise ProposalPending("test_id_invalid", "Choose a nonempty test_id up to 128 characters.")
    return hashlib.sha256(_json([prereg.as_dict(), test_id.strip()]).encode()).hexdigest()[:48]


def _scope(state):
    return {"project_id": state.project_id, "session_id": state.session_id}


def data_digest(contract: dict) -> str | None:
    """Bind a split to the bytes actually committed for verification when available."""
    verification = contract.get("verification") or {}
    implementation = contract.get("implementation") or {}
    if not isinstance(verification, dict) or not isinstance(implementation, dict):
        raise ProposalPending("data_identity_invalid", "Verification and implementation must be objects.")
    files = implementation.get("files") or {}
    labels = verification.get("labels")
    if not isinstance(files, dict) or (labels is not None and not isinstance(labels, str)):
        raise ProposalPending("data_identity_invalid", "Use a file digest map and the registered label path.")
    pinned = files.get(labels)
    supplied = contract.get("data_sha256")
    if supplied is not None and pinned is not None and supplied != pinned:
        raise ProposalPending("data_identity_mismatch", "data_sha256 contradicts the pinned labels")
    digest = supplied if supplied is not None else pinned
    if digest is not None and (not isinstance(digest, str) or len(digest) != 64
                               or any(c not in "0123456789abcdef" for c in digest)):
        raise ProposalPending("data_identity_invalid", "The data identity must be a lowercase SHA-256 digest")
    return digest


def _prior_results(state, contract: dict) -> dict:
    """Observe existing evidence from save history, including superseded versions.

    A matching split is positive evidence of exposure. Silence is not proof of
    a pristine holdout and cannot upgrade an author statement to a public filing.
    """
    from core.study_feedback import study_status
    from shared.lib.artifact_policy import is_empirical_result

    data_version = contract.get("data_version")
    data_hash = data_digest(contract)
    samples = []
    seen = 0
    first = None

    def observe(observed):
        nonlocal first
        if not first or str(observed["observed_at"]) < str(first["observed_at"]):
            first = observed
        if len(samples) < 10:
            samples.append(observed)

    for store in state._stores():
        for aid, head in store.heads(include_retired=True).items():
            if not is_empirical_result(head.artifact_type):
                continue
            for row in head.saves:
                seen += 1
                metadata = row.get("metadata") or {}
                digests = (row.get("sha256"), metadata.get("data_sha256"),
                           (row.get("provenance") or {}).get("source_sha256"))
                if ((data_version and metadata.get("data_version") == data_version)
                        or (data_hash and data_hash in digests)):
                    observe({"artifact_id": aid, "version": row.get("version"),
                             "content_hash": row.get("sha256"), "observed_at": row.get("created_at"),
                             "imported": is_imported(row)})
    for receipt in study_status(state):
        if receipt.get("observations") and (
                (data_hash and data_hash == receipt.get("data_sha256"))
                or (data_version and data_version == receipt.get("data_version"))):
            observe({"dispatch_id": receipt["dispatch_id"], "observed_at": receipt.get("returned_at")})
    return {"result_versions_seen": seen, "same_data_examples": samples, "first_same_data_result": first}


def record_test(state, prereg: ArtifactReference, test_id: str, details: dict,
                execution_contract: dict | None) -> dict:
    """Append by exact protocol + test identity. Resume only an identical draft."""
    from core.paths import home
    from core.study_feedback import goal_digest, goal_sources
    from shared.lib.filelock import exclusive

    if canonical_node_type(state.node_type) != "analysis":
        raise ProposalPending("test_author_required", "Analysis owns scientific test declarations.")
    name = _name(prereg, test_id)
    test_id = test_id.strip()
    if set(details) - {"test_scope", "analysis_rule", "prior_data_access", "prior_result_access",
                       "registration_reference"}:
        raise ProposalPending("test_declaration_invalid", "Host-managed declaration fields cannot be supplied.")
    if any(not isinstance(details.get(key), str) or not details[key].strip()
           for key in ("test_scope", "analysis_rule")):
        raise ProposalPending("test_declaration_invalid", "Supply the test scope and decision rule.")
    source = prereg.read(state, artifact_type="pre_registration")
    meta = source["metadata"]
    # A missing contract can still be archived. An explicitly supplied
    # conflicting contract is never silently substituted or frozen.
    contract = formal_execution_contract(meta, execution_contract) if execution_contract is not None else None
    goal = goal_digest(state)
    references = goal_sources(state)
    if goal != goal_digest(state):
        raise ProposalPending("test_goal_changed", "User scope changed during registration. Recheck the test.")
    request = {"schema": SCHEMA, "prereg": prereg.as_dict(), "test_id": test_id,
               "scope": _scope(state), "goal_digest": goal, "goal_sources": references, **details}
    if contract is not None:
        request["execution_contract"] = contract
    elif "execution_contract" in meta or "expected_params" in meta:
        # Preserve partial commitments without treating them as executable.
        request["execution_contract"] = meta.get("execution_contract")
    request["protocol_fields"] = {key: meta[key] for key in PROTOCOL_FIELDS if key in meta}
    declared = request.get("execution_contract")
    aid = DECLARATION + "__" + name
    with exclusive(home() / "locks" / "prospective-tests" / name):
        previous = state.read_artifact(aid)
        if previous:
            if hashlib.sha256(previous["content"].encode()).hexdigest() != previous["content_hash"]:
                raise ProposalPending("test_declaration_unreadable", "Restore the registered test before retrying.")
            document = json.loads(previous["content"])
            if not same_parameters({k: v for k, v in document.items() if k != "prior_results"}, request):
                raise ProposalPending("test_declaration_conflict",
                                      "This test was already recorded differently. Use a new test_id "
                                      "or explicitly revise the protocol. The original declaration is unchanged.",
                                      declaration_id=aid)
        else:
            if state.artifact_head(aid):
                raise ProposalPending("test_declaration_unreadable", "Restore the recorded declaration before retrying.")
            document = {**request, "prior_results": _prior_results(
                state, declared if isinstance(declared, dict) else {})}
            content = _json(document)
            if len(content.encode()) > 256 * 1024:
                raise ProposalPending("test_declaration_invalid", "Bound the test declaration to 256 KiB.")
            save_typed_artifact(state, artifact_type=DECLARATION, name=name, content=content)
        head = state.artifact_head(aid)
        if not head.frozen or head.frozen_version != head.version:
            if not document["prior_results"]["first_same_data_result"]:
                exposure = _prior_results(state, declared if isinstance(declared, dict) else {})
                if exposure["first_same_data_result"]:
                    raise ProposalPending("prior_result_exposure", "Results appeared before this draft was pinned.",
                                          prior_results=exposure)
            if goal_digest(state) != goal:
                raise ProposalPending("test_goal_changed", "User scope changed before registration completed.")
            state.mark_frozen(aid, metadata_patch={"registration_sha256": head.sha256},
                              expected_version=head.version, expected_hash=head.sha256)
        ref = ArtifactReference(aid, head.version, head.sha256)
        recorded = ref.read(state, artifact_type=DECLARATION)
        _verify_registration(recorded, ref)
        return {"test_id": test_id, "declaration": ref.as_dict(),
                "test_recorded_at": recorded["metadata"]["frozen_at"],
                "prior_results": document["prior_results"]}


def _verify_registration(row, reference):
    if row["metadata"].get("registration_sha256") != reference.content_hash:
        raise ProposalPending("test_registration_incomplete",
                              "A generic freeze did not register the test. Record a fresh test_id.")


def declaration_for(state, prereg: ArtifactReference, test_id: str,
                    reference: ArtifactReference | None = None, *, historical=False) -> dict:
    """Resolve by key only at publication. All later reads require the saved exact reference."""
    expected_id = DECLARATION + "__" + _name(prereg, test_id)
    if reference is None:
        head = state.artifact_head(expected_id)
        if not head or not head.frozen or head.frozen_version != head.version:
            raise ProposalPending("test_declaration_missing",
                                  "Analysis must call record_prospective_test for this test_id and protocol.")
        reference = ArtifactReference(expected_id, head.version, head.sha256)
    row = reference.read(state, artifact_type=DECLARATION)
    _verify_registration(row, reference)
    producer, _ = true_producer(row)
    document = json.loads(row["content"])
    if (reference.artifact_id != expected_id or canonical_node_type(producer or "") != "analysis"
            or is_imported(row) or document.get("schema") != SCHEMA
            or document.get("test_id") != test_id or document.get("prereg") != prereg.as_dict()
            or document.get("scope") != _scope(state)):
        raise ProposalPending("test_declaration_mismatch", "Declaration does not belong to this test and study.")
    if not historical:
        from core.study_feedback import goal_digest
        if document.get("goal_digest") != goal_digest(state):
            raise ProposalPending("test_goal_changed", "User scope changed. Return the affected task to Analysis.")
    if not document.get("prior_data_access"):
        raise ProposalPending("prior_data_access_missing", "Declare prior data access in a new test before formal use.")
    if document.get("prior_result_access") != "unseen" or document["prior_results"]["first_same_data_result"]:
        raise ProposalPending("prior_result_exposure", "Prior result exposure was reported, observed or remains uncertain. "
                              "Report exploratory findings or register a fresh independent test.",
                              prior_results=document["prior_results"])
    meta = prereg.read(state, artifact_type="pre_registration")["metadata"]
    for key in PROTOCOL_FIELDS:
        if not same_parameters(meta.get(key), document["protocol_fields"].get(key)):
            raise ProposalPending("protocol_fields_changed", f"The original {key} changed after registration.")
    supplement = document.get("execution_contract")
    contract = formal_execution_contract(meta, supplement if isinstance(supplement, dict) else None)
    return {**document, "declaration": reference.as_dict(), "execution_contract": contract,
            "scientific_params": contract["scientific_params"],
            "registered_at": row["metadata"]["frozen_at"]}


def formal_binding(state, identity: dict | None = None, *, historical=False) -> dict | None:
    """Authenticate a task's scientific purpose at dispatch, launch and review."""
    uuid, digest, number = ((identity.get(key) if identity is not None else getattr(state, key, None))
                            for key in ("task_instance_uuid", "task_contract_digest", "task_contract_revision"))
    if not any((uuid, digest, number)):
        return None
    if not uuid or not digest or not state.project_root:
        raise ProposalPending("task_identity_incomplete", REDISPATCH)
    from core.tasks import task_directory

    log = TaskContractLog(task_directory(state))
    revision = log.get(uuid, digest)
    if (revision is None or compute_digest(revision.as_dict()) != digest
            or (number is not None and (type(number) is not int or number != revision.revision))):
        raise ProposalPending("task_contract_identity_invalid", REDISPATCH)
    if not revision.planned_task:
        if revision.intended_use == FORMAL_USE:
            raise ProposalPending("test_declaration_missing", REDISPATCH)
        return None
    selected = PlannedTaskSelection.from_dict(revision.planned_task)
    if not selected.task.test_id:
        return None
    if not historical and log.children_of(uuid, digest):
        raise ProposalPending("task_contract_superseded", "Select the adopted revision for a new formal launch.")
    current = select_for_contract(state, selected.proposal.as_dict(), selected.task.key, historical=historical)
    if (current != selected or revision.target_node != selected.task.recommended_node
            or revision.intended_use != FORMAL_USE or not revision.assignment
            or revision.assignment.as_dict() != {"kind": "exact_bound", **selected.prereg.as_dict()}
            or revision.objective_digest != hashlib.sha256(selected.task.objective.encode()).hexdigest()):
        raise ProposalPending("planned_task_selection_conflict", REDISPATCH)
    document = declaration_for(state, selected.prereg, selected.task.test_id,
                               selected.task.declaration, historical=historical)
    return {**document, **selected.as_dict(), "task_contract_digest": digest,
            "task_instance_uuid": uuid, "task_contract_revision": revision.revision}


def wants_formal(inputs: dict) -> bool:
    """Only typed intent is authoritative. Never infer a commitment from prose."""
    return (inputs.get("intended_use") == FORMAL_USE or inputs.get("evidence_use") == FORMAL_USE
            or "formal_test" in inputs or "test_id" in inputs)


def dispatch_inputs(state, identity: dict | None, inputs: dict, extras: dict) -> dict:
    """Build the scientific parts of the child assignment from the accepted task."""
    combined = {**extras, **inputs}
    if LEGACY_KEYS.intersection(combined):
        raise ProposalPending("legacy_prereg_input_unsupported", REDISPATCH)
    binding = formal_binding(state, identity) if identity else None
    if binding is None:
        if wants_formal(combined):
            raise ProposalPending("test_declaration_missing", REDISPATCH)
        return inputs

    from core.study_feedback import check_dispatch

    check_dispatch(state, binding)
    comparison = {"source": {**binding["prereg"], "version": int(binding["prereg"]["version"])},
                  "decision_rule": binding["analysis_rule"], "scope_limit": binding["test_scope"]}
    expected = {"task": binding["task"]["objective"], "study_comparison": comparison,
                "intended_use": FORMAL_USE, "test_id": binding["test_id"]}
    for key, value in expected.items():
        if key in combined and not same_parameters(combined[key], value):
            raise ProposalPending("formal_task_override",
                                  f"{key} differs from the adopted task. Omit it or have Analysis revise the proposal.")
    if ({"prereg_assignment", "formal_test", "run_role", "execution_contract",
         "expected_params", "scientific_params"}.intersection(combined)
            or combined.get("scope") == "operation" or combined.get("evidence_use", FORMAL_USE) != FORMAL_USE):
        raise ProposalPending("formal_task_override", REDISPATCH)
    return {**inputs, **expected, "formal_test": {
        "declaration": binding["declaration"], "execution_contract": binding["execution_contract"],
        "question_ids": binding["task"]["question_ids"],
    }}
