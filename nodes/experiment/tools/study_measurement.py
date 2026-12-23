"""Independent measurement at the existing Experiment intent/terminal boundaries.

Only a registered verifier reading the observed *created* output can evaluate a
condition. Exit status, a model-supplied number or an unobserved file cannot.
"""
from __future__ import annotations

import hashlib
import json
import math
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

from core.kb_history import atomic_write
from core.planned_task_proposal import ProposalPending
from core.secrets import is_sensitive_path
from . import ledger


def _file(state, relative):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError("Expected a project-relative file")
    root = Path(state.project_worktree).resolve()
    path = root / relative
    if (not path.resolve().is_relative_to(root) or path.resolve() != path
            or any(p.startswith(".") for p in Path(relative).parts)
            or is_sensitive_path(path)):
        raise ValueError("Invalid study input or output location")
    return path


def _hash(path):
    if not path.is_file():
        raise ValueError("Required input is not a file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _validate(state, contract, command, workdir):
    impl = contract.get("implementation") or {}
    files = impl.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("Analysis must pin implementation.files, command_sha256 and workdir before launch")
    if not isinstance(command, str) or impl.get("command_sha256") != hashlib.sha256(command.encode()).hexdigest():
        raise ValueError("Command differs from the registered implementation")
    cwd = _file(state, impl.get("workdir"))
    if not workdir or cwd != (Path(state.project_worktree) / workdir).resolve() or not cwd.is_dir():
        raise ValueError("Select the registered workdir explicitly")
    for relative, expected in files.items():
        if _hash(_file(state, relative)) != expected:
            raise ValueError("Implementation or data changed: " + relative[:200])
    v = contract.get("verification")
    if v:
        if (v.get("kind") != "exact_accuracy/v1" or v.get("labels") not in files
                or ("data_sha256" in contract and contract["data_sha256"] != files[v["labels"]])):
            raise ValueError("Independent verification needs a registered evaluator and pinned reference labels")
        _definition(v)
    return impl


def _definition(v):
    arms = v.get("arms")
    kind = v.get("rule")
    if (not isinstance(arms, list) or not all(isinstance(a, str) and a for a in arms)
            or len(arms) != len(set(arms)) or kind not in ("absolute_gap_max", "drop_max", "minimum", "measure")
            or (kind in ("absolute_gap_max", "drop_max") and len(arms) != 2)
            or (kind == "minimum" and len(arms) != 1) or not 1 <= len(arms) <= 32):
        raise ValueError("Invalid evaluator rule or comparison arms")
    threshold = v.get("threshold", 0)
    if (type(threshold) not in (int, float) or not 0 <= threshold <= 1 or not math.isfinite(threshold)):
        raise ValueError("Invalid predeclared threshold")
    if kind != "measure" and "threshold" not in v:
        raise ValueError("A gate requires a predeclared threshold")
    return arms, kind, Fraction(str(threshold))


def recompute(contract, labels, predictions):
    """Compare all arms on precisely the same labeled examples at the final stage."""
    arms, kind, threshold = _definition(contract["verification"])
    if (not isinstance(labels, dict) or not labels or not all(
            isinstance(i, str) and i and isinstance(label, str) for i, label in labels.items())):
        raise ValueError("Reference must map every distinct sample ID to a string label")
    if not isinstance(predictions, dict) or set(predictions) != set(arms):
        raise ValueError("The designated arms are missing or changed")
    counts, values = {}, []
    for arm in arms:
        payload = predictions[arm]
        if (not isinstance(payload, dict) or payload.get("stage") != contract["measurement_stage"]
                or payload.get("data_version") != contract["data_version"]):
            raise ValueError("Wrong measurement stage or data split")
        rows = payload.get("predictions")
        if not isinstance(rows, dict) or rows.keys() != labels.keys() or not all(
                isinstance(x, str) for x in rows.values()):
            raise ValueError("Incomplete or changed denominator")
        hits = sum(rows[i] == label for i, label in labels.items())
        counts[arm] = {"numerator": hits, "denominator": len(labels)}
        values.append(Fraction(hits, len(labels)))
    value = values[0]
    if kind in ("drop_max", "absolute_gap_max"):
        value -= values[1]
    if kind == "absolute_gap_max":
        value = abs(value)
    passed = kind == "measure" or (value >= threshold if kind == "minimum" else value <= threshold)
    return {"counts": counts, "rule": kind, "value": float(value), "threshold": float(threshold),
            "conformance": "passed" if passed else "failed",
            "reason": "Independent measurement completed" if passed else "Registered condition failed"}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate sample or arm")
    return result


def _raw(path):
    if not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Unverified measurement file or size")
    return path.read_bytes()


def _output(state, v, index):
    name = v.get("predictions")
    if not isinstance(name, str):
        raise ValueError("Provide the exact predictions output path")
    return _file(state, name.replace("{attempt}", str(index)))


def _attempts(records):
    jobs = ledger.project_jobs(records)
    return [row for row in records if row.get("kind") == "intent" and row.get("study_launch")
            and jobs[row["nonce"]]["state"] != "absent"]


def check_launch(state, binding, *, runner, command, workdir):
    if runner != "submit_job":
        raise ProposalPending("study_managed_job_required", "Use submit_job for a formal measurement. Keep probes diagnostic.")
    contract = binding["execution_contract"]
    try:
        impl = _validate(state, contract, command, workdir)
        records = ledger.open_ledger(state).records()
        if ledger.open_jobs(records):
            raise ProposalPending("study_job_unsettled", "Reconcile the existing job before another attempt")
        attempts = _attempts(records)
        index = len(attempts)
        if attempts:
            terminal = next((r for r in records if r.get("kind") == "job_terminal"
                             and r.get("nonce") == attempts[-1]["nonce"]), {})
            if (terminal.get("study_measurement") or {}).get("conformance") != "failed":
                raise ProposalPending("study_branch_closed", "Return this result to Analysis before further formal work")
        if index > contract["max_remedies"]:
            raise ProposalPending("study_remedies_exhausted", "Return the failed precondition to Analysis")
        if contract.get("verification"):
            output = _output(state, contract["verification"], index)
            if output.exists() or output.is_symlink():
                raise ValueError("Output already exists. Preserve prior evidence and use a fresh attempt.")
        return {"attempt": index, "dispatch_id": state.parent_dispatch_id,
                "task_contract_digest": binding["task_contract_digest"],
                "command_sha256": impl["command_sha256"], "files": impl["files"]}
    except ProposalPending:
        raise
    except (ValueError, OSError, TypeError, KeyError) as exc:
        raise ProposalPending("study_implementation_unverified", str(exc)[:350]) from exc


def _integrity_detail(name, expected, actual):
    return {"path": name, "status": "unverifiable" if actual is None else "changed",
            "expected_sha256": expected, "actual_sha256": actual}


def pinned_inputs(state, launch):
    """Pin the same inputs in the native write boundary, through physical exit."""
    from core.formal_study import formal_binding
    from core.study_feedback import check_dispatch
    binding = formal_binding(state)
    if not binding or binding["task_contract_digest"] != launch["task_contract_digest"]:
        raise ProposalPending("study_assignment_changed", "Study contract unavailable before physical launch")
    check_dispatch(state, binding)
    files = (binding["execution_contract"].get("implementation") or {}).get("files")
    if not files or files != launch.get("files"):
        raise ProposalPending("study_assignment_changed", "Registered files differ from the job intent")
    pinned = []
    for name, expected in files.items():
        path = _file(state, name)
        actual = _hash(path)
        if actual != expected:
            raise ProposalPending("study_input_changed", "Registered file changed before job launch",
                                  input_integrity=_integrity_detail(name, expected, actual))
        pinned.append(path)
    return pinned


def intent(state, command, workdir):
    """The caller serializes this check with writing the durable job intent."""
    from core.formal_study import formal_binding
    from core.study_feedback import bind_attempt, check_dispatch
    binding = formal_binding(state)
    if not binding:
        return {}
    check_dispatch(state, binding)
    launch = check_launch(state, binding, runner="submit_job", command=command, workdir=workdir)
    bind_attempt(state, binding)
    return {"study_launch": launch}


def _input_problem(state, files, observation=None):
    """A later read cannot erase an input conflict already seen by this job."""
    window = observation or {}
    if window.get("coordinate_space") in {"project_ssh", "slurm_remote"}:
        window = {}  # Remote names are not local workspace identities.
    identities = window.get("identities") or {}
    deleted = set(window.get("deleted") or ())
    root = Path(state.project_worktree).resolve()
    for name, expected in files.items():
        # Match the original name without following a replacement. A timestamp
        # change or an entry omitted from a bounded scan alone proves nothing.
        key = str(root / name)
        observed = identities.get(key) or {}
        for phase in ("before", "after"):
            actual = (observed.get(phase) or {}).get("sha256")
            if actual and actual != expected:
                return _integrity_detail(name, expected, actual)
        if key in deleted:
            return _integrity_detail(name, expected, None)
        try:
            actual = _hash(_file(state, name))
        except (OSError, ValueError, RuntimeError):
            actual = None
        if actual != expected or actual is None:
            return _integrity_detail(name, expected, actual)
    return None


def terminal(state, nonce, record, observation, derived_state, exit_code):
    """Save immutable raw bytes with the physical terminal observation, even on a failed gate."""
    if not getattr(state, "task_contract_digest", None):
        return {}
    try:
        from core.formal_study import formal_binding
        binding = formal_binding(state, historical=True)
        if not binding:
            return {}
        contract = binding["execution_contract"]
        rows = ledger.open_ledger(state).records()
        launch = next(r["study_launch"] for r in _attempts(rows) if r["nonce"] == nonce)
        files = (contract.get("implementation") or {}).get("files") or {}
        if launch.get("task_contract_digest") != binding["task_contract_digest"] or launch.get("files") != files:
            raise ValueError("Study input binding differs from the registered launch")
        if problem := _input_problem(state, files, observation):
            reason = f"Registered study input {problem['status']}: {problem['path']}"
            return {"study_measurement": {"conformance": "missing", "reason": reason[:300],
                                          "input_integrity": problem}}
        if derived_state != "COMPLETED" or exit_code != 0:
            raise ValueError("Job did not complete with a verified zero exit")
        if not contract.get("verification"):
            raise ValueError("No independent verifier registered")
        impl = _validate(state, contract, record["command"], record["workdir"])
        v = contract["verification"]
        path = _output(state, v, launch["attempt"])
        observed = (observation.get("identities", {}).get(str(path), {}).get("after") or {})
        if (str(path) not in observation.get("created", []) or observed.get("kind") != "file"
                or observation.get("status") != "observed"):
            raise ValueError("Missing a complete, newly created prediction observation")
        raw = _raw(path)
        digest = hashlib.sha256(raw).hexdigest()
        labels = _raw(_file(state, v["labels"]))
        if digest != observed.get("sha256") or hashlib.sha256(labels).hexdigest() != impl["files"][v["labels"]]:
            raise ValueError("Prediction or label identity changed during settlement")
        for data in (raw, labels):
            target = ledger.ledger_dir(state) / "measurements" / hashlib.sha256(data).hexdigest()
            if not target.exists():
                atomic_write(target, data)
            if _hash(target) != target.name:
                raise ValueError("Measurement archive integrity error")
        checked = recompute(contract, json.loads(labels, object_pairs_hook=_unique),
                            json.loads(raw, object_pairs_hook=_unique))
        return {"study_measurement": {**checked, "attempt": launch["attempt"],
                "predictions_sha256": digest, "labels_sha256": impl["files"][v["labels"]]}}
    except (ValueError, OSError, TypeError, KeyError, StopIteration, RecursionError) as exc:
        return {"study_measurement": {"conformance": "missing", "reason": str(exc)[:300] or "Unverified study job"}}


def archive_current(root, measurement):
    folder = ledger.ledger_dir(SimpleNamespace(root=root)) / "measurements"
    try:
        if root.is_symlink() or folder.resolve() != folder.absolute():
            return False
        for key in ("labels_sha256", "predictions_sha256"):
            digest = measurement[key]
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)
                    or (folder / digest).is_symlink() or _hash(folder / digest) != digest):
                return False
    except (OSError, ValueError, KeyError):
        return False
    return True


def observations(state, binding, child_id, dispatch):
    """Project all attempts, including unsuccessful ones, from the child ledger."""
    result = {"conformance": "missing", "reason": "No verified measurement", "observations": []}
    if not child_id or Path(child_id).name != child_id or child_id in (".", ".."):
        return result
    root = state.root.parent / child_id
    if root.is_symlink() or not root.is_dir():
        return result
    child = SimpleNamespace(root=root, run_id=child_id, session_id=state.session_id)
    records = ledger.open_ledger(child).records()
    if ledger.open_jobs(records):
        return {**result, "reason": "A physical job remains unresolved", "unsettled": True}
    attempts = _attempts(records)
    contract = binding["execution_contract"]
    for index, row in enumerate(attempts):
        launch = row["study_launch"]
        context = row.get("execution_context") or {}
        job = ledger.project_jobs(records)[row["nonce"]]
        ends = [r for r in records if r.get("nonce") == row["nonce"] and r.get("kind") == "job_terminal"]
        if (launch["dispatch_id"] != dispatch or launch["task_contract_digest"] != binding["task_contract_digest"]
                or launch["attempt"] != index or index > contract["max_remedies"] or len(ends) != 1
                or not job["external_id"] or job.get("runtime_identity_conflict")
                or str(ends[0].get("external_id")) != str(job["external_id"])
                or (context.get("formal_test") or {}).get("declaration") != binding["declaration"]
                or (context.get("parameter_comparison") or {}).get("passed") is not True):
            return {**result, "reason": "Incomplete, unexpected or unbound attempt"}
        end = ends[0]
        seen = end.get("study_measurement") or {}
        if seen.get("input_integrity"):
            return {**result, "reason": seen["reason"], "input_integrity": seen["input_integrity"]}
        if seen.get("conformance") not in ("passed", "failed"):
            return {**result, "reason": seen.get("reason") or result["reason"]}
        if end["derived_state"] != "COMPLETED" or end.get("exit_code") != 0:
            return result
        if not archive_current(root, seen):
            return {**result, "reason": "Raw evidence archive changed"}
        result["observations"].append({"nonce": row["nonce"], **seen})
        if seen["conformance"] == "passed" and index + 1 != len(attempts):
            return {**result, "reason": "Unexpected attempt after passing the registered branch"}
    if attempts:
        exhausted = seen["conformance"] == "failed" and len(attempts) > contract["max_remedies"]
        result.update(conformance=seen["conformance"], reason=seen["reason"], exhausted=exhausted)
    return result
