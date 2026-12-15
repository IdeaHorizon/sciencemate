"""Versioned planning recommendations; only Core accepts them as task contracts.

The frozen artifact is the sole proposal record. Selection is copied into the
existing immutable task contract, never into a second mutable dispatch ledger.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from graphlib import CycleError, TopologicalSorter

SCHEMA = "planned-task-proposal/v1"
ARTIFACT_TYPE = "planned_task_proposal"
MAX_PROPOSAL_BYTES = 256 * 1024
MODALITIES = ("measurement", "observation", "derivation")
INTENDED_USES = ("scientific_evidence", "operational_support", "confirmatory")
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


class ProposalPending(ValueError):
    def __init__(self, code: str, detail: str, **facts):
        self.code, self.detail, self.facts = code, detail, facts
        super().__init__(detail)

    def as_dict(self):
        return {"status": "pending", "reason_code": self.code, "detail": self.detail, **self.facts}


def _text(value, field: str, *, limit=1024) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ProposalPending("proposal_invalid", f"{field} requires bounded nonempty text")
    return value.strip()


def _object(value, fields: set[str], name: str) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise ProposalPending("proposal_invalid", f"{name} requires exactly {sorted(fields)}")
    return value


def _strings(value, field: str, *, empty=False) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > 128 or (not value and not empty):
        raise ProposalPending("proposal_invalid", f"{field} requires a bounded list")
    result = tuple(_text(item, field, limit=128) for item in value)
    if len(set(result)) != len(result):
        raise ProposalPending("proposal_ambiguous", f"{field} contains duplicate keys")
    return result


@dataclass(frozen=True)
class ArtifactReference:
    artifact_id: str
    version: str
    content_hash: str

    def __post_init__(self):
        aid = _text(self.artifact_id, "artifact_id", limit=256)
        version = self.version
        if isinstance(version, bool) or not isinstance(version, (str, int)):
            raise ProposalPending("proposal_invalid", "artifact version must be a positive integer")
        text = str(version)
        if not text.isascii() or not text.isdecimal() or int(text) < 1:
            raise ProposalPending("proposal_invalid", "artifact version must be a positive integer")
        if not isinstance(self.content_hash, str) or not _SHA.fullmatch(self.content_hash):
            raise ProposalPending(
                "proposal_invalid", "artifact content_hash must be a sha256 identity"
            )
        object.__setattr__(self, "artifact_id", aid)
        object.__setattr__(self, "version", str(int(text)))

    def as_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(
            **_object(value, {"artifact_id", "version", "content_hash"}, "artifact reference")
        )

    def read(self, state, *, artifact_type: str | None = None, frozen=True) -> dict:
        from core.ledger import record_version, sha256_text

        try:
            records = state.artifact_versions(self.artifact_id)
        except (OSError, ValueError) as exc:
            raise ProposalPending(
                "proposal_source_unavailable",
                "Exact artifact version cannot be read",
                reference=self.as_dict(),
                error_type=type(exc).__name__,
            ) from exc
        record = next((r for r in records if str(record_version(r)) == self.version), None)
        if record is None:
            raise ProposalPending(
                "proposal_source_unavailable",
                "Exact artifact version is unavailable",
                reference=self.as_dict(),
            )
        content = record.get("content")
        if (
            not isinstance(content, str)
            or record.get("content_hash") != self.content_hash
            or sha256_text(content) != self.content_hash
            or (artifact_type and record.get("type") != artifact_type)
            or (frozen and not (record.get("metadata") or {}).get("frozen"))
        ):
            raise ProposalPending(
                "proposal_source_mismatch",
                "Exact artifact identity cannot be verified",
                reference=self.as_dict(),
            )
        return record


@dataclass(frozen=True)
class PlannedTask:
    key: str
    objective: str
    question_ids: tuple[str, ...]
    workflow_step_ids: tuple[str, ...]
    intended_use: str
    recommended_node: str
    modality: str
    depends_on: tuple[str, ...] = ()
    artifact_dependencies: tuple[ArtifactReference, ...] = ()
    test_id: str = ""
    declaration: ArtifactReference | None = None

    def __post_init__(self):
        key = _text(self.key, "planned-task key", limit=128)
        if not _KEY.fullmatch(key):
            raise ProposalPending("proposal_invalid", "planned-task key has invalid syntax")
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "objective", _text(self.objective, "objective", limit=4096))
        object.__setattr__(self, "question_ids", _strings(self.question_ids, "question_ids"))
        object.__setattr__(
            self, "workflow_step_ids", _strings(self.workflow_step_ids, "workflow_step_ids")
        )
        object.__setattr__(self, "depends_on", _strings(self.depends_on, "depends_on", empty=True))
        if self.intended_use not in INTENDED_USES or self.modality not in MODALITIES:
            raise ProposalPending(
                "proposal_invalid", "Unknown planned-task intended use or modality"
            )
        from core.naming import canonical_node_type

        node = canonical_node_type(_text(self.recommended_node, "recommended_node", limit=128))
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,127}", node):
            raise ProposalPending("proposal_invalid", "recommended_node must be a node identifier")
        object.__setattr__(self, "recommended_node", node)
        if self.test_id or self.declaration is not None or self.intended_use == "confirmatory":
            if (not isinstance(self.declaration, ArtifactReference) or not self.test_id
                    or self.intended_use != "confirmatory" or node != "experiment"
                    or self.modality != "measurement"):
                raise ProposalPending(
                    "test_declaration_missing", "Confirmatory measurements require a registered test_id "
                    "and an Experiment task with modality=measurement.")
            object.__setattr__(self, "test_id", _text(self.test_id, "test_id", limit=128))
        if (
            not isinstance(self.artifact_dependencies, (tuple, list))
            or len(self.artifact_dependencies) > 128
        ):
            raise ProposalPending(
                "proposal_invalid", "artifact_dependencies requires a bounded list"
            )
        if not all(isinstance(item, ArtifactReference) for item in self.artifact_dependencies):
            raise ProposalPending(
                "proposal_invalid", "artifact dependency must be an exact reference"
            )
        object.__setattr__(self, "artifact_dependencies", tuple(self.artifact_dependencies))

    def as_dict(self):
        return {
            **{k: v for k, v in asdict(self).items() if k not in {"test_id", "declaration"}},
            **({"test_id": self.test_id, "declaration": self.declaration.as_dict()}
               if self.declaration else {}),
            "question_ids": list(self.question_ids),
            "workflow_step_ids": list(self.workflow_step_ids),
            "depends_on": list(self.depends_on),
            "artifact_dependencies": [item.as_dict() for item in self.artifact_dependencies],
        }

    @classmethod
    def from_dict(cls, value):
        fields = {
            "key",
            "objective",
            "question_ids",
            "workflow_step_ids",
            "intended_use",
            "recommended_node",
            "modality",
            "depends_on",
            "artifact_dependencies",
        }
        if isinstance(value, dict) and ("test_id" in value or "declaration" in value):
            fields |= {"test_id", "declaration"}
        data = dict(_object(value, fields, "planned task"))
        if "declaration" in data:
            data["declaration"] = ArtifactReference.from_dict(data["declaration"])
        refs = data["artifact_dependencies"]
        if not isinstance(refs, list):
            raise ProposalPending("proposal_invalid", "artifact_dependencies requires a list")
        data["artifact_dependencies"] = tuple(ArtifactReference.from_dict(item) for item in refs)
        return cls(**data)


@dataclass(frozen=True)
class TaskProposal:
    prereg: ArtifactReference
    workflow: ArtifactReference
    tasks: tuple[PlannedTask, ...]
    pending_reasons: tuple[str, ...] = ()

    def __post_init__(self):
        if not isinstance(self.prereg, ArtifactReference) or not isinstance(
            self.workflow, ArtifactReference
        ):
            raise ProposalPending(
                "proposal_invalid", "Proposal requires exact prereg and workflow references"
            )
        if not isinstance(self.tasks, (tuple, list)) or len(self.tasks) > 128:
            raise ProposalPending("proposal_invalid", "tasks requires a bounded list")
        if not all(isinstance(task, PlannedTask) for task in self.tasks):
            raise ProposalPending("proposal_invalid", "tasks must be typed planned tasks")
        keys = [task.key for task in self.tasks]
        if len(set(keys)) != len(keys):
            raise ProposalPending(
                "proposal_ambiguous", "planned-task keys must be unique within a proposal"
            )
        graph = {task.key: task.depends_on for task in self.tasks}
        if any(set(task.depends_on) - set(keys) for task in self.tasks):
            raise ProposalPending("proposal_invalid", "Task dependency is outside this proposal")
        formal_keys = {task.key for task in self.tasks if task.declaration}
        if len(formal_keys) != len({task.test_id for task in self.tasks if task.declaration}):
            raise ProposalPending("proposal_ambiguous",
                                  "Use a distinct test_id for each confirmatory measurement.")
        for task in self.tasks:
            if task.declaration and set(task.depends_on) - formal_keys:
                raise ProposalPending("formal_dependency_invalid",
                                      "Only another registered test can provide a formal decision. "
                                      "Use artifact_dependencies for frozen inputs.")
        try:
            tuple(TopologicalSorter(graph).static_order())
        except CycleError as exc:
            raise ProposalPending(
                "proposal_invalid", "Planned-task dependencies contain a cycle"
            ) from exc
        object.__setattr__(self, "tasks", tuple(self.tasks))
        reasons = _strings(self.pending_reasons, "pending_reasons", empty=True)
        if not self.tasks and not reasons:
            reasons = ("planned_task_mapping_missing",)
        object.__setattr__(self, "pending_reasons", reasons)
        if len(json.dumps(self.as_dict(), ensure_ascii=False).encode("utf-8")) > MAX_PROPOSAL_BYTES:
            raise ProposalPending(
                "proposal_invalid", "Proposal exceeds its bounded document budget"
            )

    def as_dict(self):
        return {
            "schema": SCHEMA,
            "prereg": self.prereg.as_dict(),
            "workflow": self.workflow.as_dict(),
            "tasks": [task.as_dict() for task in self.tasks],
            "pending_reasons": list(self.pending_reasons),
        }

    @classmethod
    def from_dict(cls, value):
        data = _object(
            value, {"schema", "prereg", "workflow", "tasks", "pending_reasons"}, "proposal"
        )
        if data["schema"] != SCHEMA or not isinstance(data["tasks"], list):
            raise ProposalPending(
                "proposal_invalid", "Unsupported proposal schema or task collection"
            )
        return cls(
            ArtifactReference.from_dict(data["prereg"]),
            ArtifactReference.from_dict(data["workflow"]),
            tuple(PlannedTask.from_dict(task) for task in data["tasks"]),
            data["pending_reasons"],
        )

    def select(self, key: str) -> PlannedTask:
        if self.pending_reasons:
            raise ProposalPending(
                "planned_task_mapping_pending",
                "Proposal still requires an explicit mapping",
                pending_reasons=list(self.pending_reasons),
            )
        if not key:
            raise ProposalPending(
                "planned_task_selection_required",
                "Select an explicit planned-task key",
                candidate_keys=[task.key for task in self.tasks],
            )
        matches = [task for task in self.tasks if task.key == key]
        if len(matches) != 1:
            raise ProposalPending(
                "planned_task_key_unknown",
                "The selected task is not in this exact proposal",
                candidate_keys=[task.key for task in self.tasks],
            )
        return matches[0]


def read_proposal(state, reference: ArtifactReference, *, selected_key: str | None = None) -> TaskProposal:
    record = reference.read(state, artifact_type=ARTIFACT_TYPE)
    from core.artifact_provenance import true_producer
    from core.naming import canonical_node_type

    producer, _ = true_producer(record)
    if canonical_node_type(producer or "") != "analysis":
        raise ProposalPending("proposal_source_mismatch", "Proposal was not produced by Analysis")
    try:
        proposal = TaskProposal.from_dict(json.loads(record["content"]))
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ProposalPending):
            raise
        raise ProposalPending(
            "proposal_invalid", "Proposal content is not valid typed JSON"
        ) from exc
    proposal.prereg.read(state, artifact_type="pre_registration")
    proposal.workflow.read(state, artifact_type="research_plan", frozen=False)
    for task in proposal.tasks:
        if selected_key is not None and task.key != selected_key:
            continue
        for dependency in task.artifact_dependencies:
            dependency.read(state)
    return proposal


@dataclass(frozen=True)
class PlannedTaskSelection:
    """Accepted recommendation snapshot inside the existing contract digest."""

    proposal: ArtifactReference
    prereg: ArtifactReference
    workflow: ArtifactReference
    task: PlannedTask

    def as_dict(self):
        return {
            "schema": "planned-task-selection/v1",
            "proposal": self.proposal.as_dict(),
            "prereg": self.prereg.as_dict(),
            "workflow": self.workflow.as_dict(),
            "task": self.task.as_dict(),
        }

    @classmethod
    def from_dict(cls, value):
        data = _object(value, {"schema", "proposal", "prereg", "workflow", "task"}, "selection")
        if data["schema"] != "planned-task-selection/v1":
            raise ProposalPending("proposal_invalid", "Unsupported planned-task selection schema")
        return cls(
            ArtifactReference.from_dict(data["proposal"]),
            ArtifactReference.from_dict(data["prereg"]),
            ArtifactReference.from_dict(data["workflow"]),
            PlannedTask.from_dict(data["task"]),
        )


def select_for_contract(state, reference: dict, key: str, *, historical=False) -> PlannedTaskSelection:
    ref = ArtifactReference.from_dict(reference)
    proposal = read_proposal(state, ref, selected_key=key)
    task = proposal.select(key)
    if task.declaration:
        from core.formal_study import declaration_for
        declaration_for(state, proposal.prereg, task.test_id, task.declaration, historical=historical)
    return PlannedTaskSelection(ref, proposal.prereg, proposal.workflow, task)


def handoff_for_state(state) -> dict | None:
    """Project only proposals actually requested and published by this run."""
    entries = state.list_artifacts(ARTIFACT_TYPE, own_only=True)
    proposals = []
    for entry in entries:
        aid = entry["id"]
        head = state.artifact_head(aid)
        if head is None:
            continue
        ref = ArtifactReference(aid, head.version, head.sha256)
        try:
            proposal = read_proposal(state, ref)
            proposals.append(
                {
                    "reference": ref.as_dict(),
                    "prereg": proposal.prereg.as_dict(),
                    "workflow": proposal.workflow.as_dict(),
                    "status": "pending" if proposal.pending_reasons else "ready",
                    "pending_reasons": list(proposal.pending_reasons),
                    "tasks": [
                        {key: value for key, value in task.as_dict().items() if key != "objective"}
                        for task in proposal.tasks
                    ],
                }
            )
        except ProposalPending as exc:
            proposals.append({"reference": ref.as_dict(), **exc.as_dict()})
    if proposals:
        return {"schema": SCHEMA, "proposals": proposals}
    return None
