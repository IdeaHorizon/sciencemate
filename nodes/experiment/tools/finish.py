"""finish：可选的专业核验与结构化交付工具。

模型说明 outcome、摘要与实际交付，可附针对具体结果的核验方法。
方法是模型的专业解释，不能改写原任务；框架做的是：

1. 读冻结的 required obligations（A）与账本（B），为每一项找**正面证据**：
   文件在、非空、且账本里有本 run 的某个 action 的 observation 记录它被写出；
   检查命令由框架自己跑（受沙箱、只读、记账约束）；
2. 找**确定性矛盾**：开放 / unknown 的作业；当前 required 检查失败；
   适用的 fatal 信号；产物身份对不上
   observation；
3. success 谓词 = 每个 required 都有正面证据 ∧ 没有矛盾。谓词不成立而模型要
   success：**一次**返回缺口与可达的诚实 outcome，不冻结；partial / failed /
   blocked / cancelled 永远可达；
4. 冻结 raw → clean → experiment_log 三件（所有 outcome 同一封套），写平台
   闭包元数据；账本记一条 finish。

这里没有 route、receipt、attempt 术语；模型不需要知道账本长什么样。
"""

from __future__ import annotations

import glob as _glob
import hashlib
import json
import shlex
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable

from core.tool_registry import ToolDefinition, register_tool
from core.project_workspace import resolve_tool_path
from core.secrets import is_sensitive_path, redact
from core import materials

try:
    from . import capture as _capture
    from . import content_verification, claim_evidence, task_criteria, delivery_report, report_support
    from . import comparison_attribution as _comparison_attribution
    from . import delivery_transaction as _delivery_transaction
    from . import ledger as _ledger
    from . import finish_findings, mpi_runtime
    from .network_observations import network_note
    from . import obligations as _obligations
    from . import run_bootstrap as _run_bootstrap
    from .run_contract import run_manifest_reference
    from . import task_verification as _task_verification
except ImportError:  # pragma: no cover - standalone node bootstrap
    from tools import capture as _capture  # type: ignore
    from tools import content_verification, claim_evidence, task_criteria, delivery_report, report_support  # type: ignore
    from tools import comparison_attribution as _comparison_attribution  # type: ignore
    from tools import delivery_transaction as _delivery_transaction  # type: ignore
    from tools import ledger as _ledger  # type: ignore
    from tools import finish_findings, mpi_runtime  # type: ignore
    from tools.network_observations import network_note  # type: ignore
    from tools import obligations as _obligations  # type: ignore
    from tools import run_bootstrap as _run_bootstrap  # type: ignore
    from tools.run_contract import run_manifest_reference  # type: ignore
    from tools import task_verification as _task_verification  # type: ignore

OUTCOMES = ("success", "partial", "failed", "blocked", "cancelled")
_SUCCESS_STATES = {"COMPLETED", "completed", "success", "succeeded", "0"}

CheckRunner = Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]]


# ── 证据 ─────────────────────────────────────────────────────────────────────

def _producer_generation(path: str, action_id: str, identity: dict[str, Any]) -> str:
    """An observed output generation; metadata adjustments retain this anchor."""
    payload = json.dumps([path, action_id, identity], sort_keys=True,
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _source_discontinuities(path: Path, rows: list[dict[str, Any]], observed: dict[str, Any],
                            witness: dict[str, Any]) -> list[dict[str, Any]]:
    """Project a definite observation, including absence, before early returns.

    An inaccessible object or incomplete hash is not a proven change. Seeing
    any known generation, including a retired one, does not prove that another
    generation's object changed. Its own existing break still disqualifies it;
    selecting it must neither revive it nor invalidate an untouched successor.
    """
    facts = [r["discontinuity"] for r in rows if r.get("discontinuity") and not r.get("invalidation")]
    if observed.get("kind") in (None, "error") or observed.get("hash_error"):
        return facts
    if any(_identity_matches(r.get("after"), observed)[0] for r in rows):
        return facts
    known = {fact["producer_generation"] for fact in facts}
    for row in rows:
        same, basis = _identity_matches(row.get("after"), observed)
        if (same or basis == "hash_unavailable" or row.get("invalidation")
                or row["generation"] in known):
            continue
        facts.append({"path": str(path), "producer_action_id": row["action_id"],
                      "producer_generation": row["generation"], "producer_identity": row["after"],
                      "observed_identity": observed, "witness": witness})
    return facts


def _source_evidence(records: list[dict[str, Any]], path: Path,
                     observed: dict[str, Any], *,
                     view: _OutputView | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The same source projection serves files, members and finish readbacks."""
    rows = _producer_rows(records, path, view=view)
    witness = {"kind": "finish_readback", "through_seq": max((r.get("seq", 0) for r in records), default=0)}
    return rows, {"path": str(path), "identity_now": observed,
                  "producers": [r["action_id"] for r in rows],
                  "identity_basis": [r.get("basis") for r in rows],
                  "identity_discontinuities": _source_discontinuities(path, rows, observed, witness),
                  "invalidated_sources": [r["invalidation"] for r in rows if r.get("invalidation")]}


class _OutputView:
    """A derived index for one ledger snapshot, never a cross-check cache.

    Expanding digest-checked observation sidecars belongs to the snapshot, not
    to each delivered file. Keep observation order, including unknown writes
    which invalidate an earlier producer.
    """

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.by_path: dict[str, list[dict[str, Any]]] = {}
        for row in _ledger.project_output_observations(records):
            paths = {path for field in ("created", "modified", "unknown", "deleted")
                     for path in (row.get(field) or []) if isinstance(path, str)}
            paths.update((row.get("source_observations") or {}).keys())
            for path in paths:
                self.by_path.setdefault(path, []).append(row)


def _producer_rows(records: list[dict[str, Any]], path: Path, *,
                   view: _OutputView | None = None) -> list[dict[str, Any]]:
    """Content provenance projected from before/after observations.

    A same-inode, same-content timestamp change cannot establish a new content
    producer: touch and an identical in-place recomputation look the same.
    Preserve the previous producer through that identity adjustment instead
    of attributing scientific content to the metadata-changing command.
    """
    key = str(path)
    out: list[dict[str, Any]] = []
    starts = {r.get("action_id"): r["seq"] for r in records if r.get("kind") == "action_started"}

    def observe(identity, row, phase, sources=None):
        for fact in _source_discontinuities(path, out if sources is None else sources, identity, {
                "kind": phase, "action_id": row.get("action_id"), "observation_seq": row.get("seq")}):
            for producer in out:
                if producer["generation"] == fact["producer_generation"]:
                    producer.setdefault("discontinuity", fact)

    for row in (view or _OutputView(records)).by_path.get(key, []):
        if key in (row.get("unknown") or []):
            out = []
            continue
        observed_before = (row.get("source_observations") or {}).get(key)
        start = starts.get(row.get("action_id"))
        if isinstance(observed_before, dict) and isinstance(start, int):
            # Only generations already observed when this action started can
            # be tested against its before snapshot. Later producers belong
            # to a different window and must not be invalidated retroactively.
            prior = [r for r in out if r.get("last_observation_seq", start) < start]
            observe(observed_before, row, "action_before_snapshot", prior)
        if key in (row.get("deleted") or []):
            observe({"kind": "missing"}, row, "action_after_snapshot")
            continue
        if key not in (row.get("created") or []) and key not in (row.get("modified") or []):
            continue
        frozen = ((row.get("identities") or {}).get(key) or {})
        if not frozen.get("after") or frozen.get("before_unknown") or frozen.get("basis") == "hash_unavailable":
            # A failed hash probe is not evidence of a physical write.
            continue
        before, after = frozen.get("before"), frozen.get("after")
        if any(isinstance(ident, dict) and ident.get("hash_error") for ident in (before, after)):
            continue
        if isinstance(before, dict):
            observe(before, row, "action_before_snapshot")
        same_file_object = (
            isinstance(before, dict) and isinstance(after, dict)
            and before.get("kind") == after.get("kind") == "file"
            and before.get("inode") == after.get("inode")
            and before.get("size") == after.get("size")
        )
        if same_file_object and (before.get("sha256") is None or after.get("sha256") is None):
            # A metadata delta cannot distinguish touch from an in-place,
            # same-size rewrite. Keep B's observation, but do not invent a
            # content producer or carry the old content identity forward.
            continue
        same_content_object = (
            same_file_object
            and before.get("sha256") is not None
            and before.get("sha256") == after.get("sha256")
        )
        same_directory_object = (
            isinstance(before, dict) and isinstance(after, dict)
            and before.get("kind") == after.get("kind") == "dir"
            and before.get("inode") == after.get("inode")
        )
        # Directory metadata is not evidence of a fresh container producer.
        # Members are evaluated separately; touching an empty failed output
        # must preserve its creator just as touching a file preserves content.
        if same_content_object or same_directory_object:
            out = [({**producer, "after": after,
                     "last_observation_seq": row.get("seq"),
                     "identity_adjustments": [*producer.get("identity_adjustments", []), str(row.get("action_id"))]}
                    if _identity_matches(producer.get("after"), before)[0] else producer)
                   for producer in out]
            continue
        # A real new object/content generation can recover this path, but its
        # observation also proves older generations are no longer current.
        # Restoring an older inode outside a recorded action cannot revive it.
        observe(after, row, "action_after_snapshot")
        out.append({"action_id": str(row.get("action_id")), "after": frozen.get("after"),
                    "generation": _producer_generation(key, str(row.get("action_id")), frozen["after"]),
                    "last_observation_seq": row.get("seq"),
                    "basis": frozen.get("basis"), "before_unknown": bool(frozen.get("before_unknown"))})
    invalidated = {row.get("producer_generation"): row for row in records
                   if row.get("kind") == "output_identity_invalidated" and row.get("path") == key}
    for producer in out:
        fact = invalidated.get(producer["generation"])
        if fact is not None and fact.get("producer_action_id") == producer["action_id"]:
            producer["invalidation"] = fact
    return out


def _producers(records: list[dict[str, Any]], path: Path) -> list[str]:
    return [row["action_id"] for row in _producer_rows(records, path)]


def _identity_matches(frozen: dict[str, Any] | None, now: dict[str, Any]) -> tuple[bool, str]:
    """冻结的 after 身份与当前身份是不是同一个东西。

    挡住的是：action 写出了文件，之后又被别的东西覆盖，finish 只看"这条路径被动过"
    就会把别人的内容当成这次的产物（Codex 21 号 P0-B）。
    """
    if not isinstance(frozen, dict) or not frozen:
        return False, "no_frozen_identity"
    return _capture.same_identity(frozen, now)


def _content_path(state: Any, value: str) -> Path:
    path = resolve_tool_path(state, value, write=False)
    denial = is_sensitive_path(path)
    if denial:
        raise ValueError(denial)
    return path


def _session_material(state: Any, path: Path) -> dict[str, Any] | None:
    worktree = getattr(state, "project_worktree", None)
    if worktree is None or path.parent != materials.materials_dir(Path(worktree).resolve()):
        return None
    for item in materials.inventory(worktree):
        if item.absolute_path == path and item.sha256:
            return {"role": "session_material", "path": item.path, "sha256": item.sha256}
    return None


def _file_evidence(state: Any, records: list[dict[str, Any]], ob: dict[str, Any], *,
                   allow_input_reference: bool = False,
                   before_check: dict[str, Any] | None = None,
                   observed_identity: dict[str, Any] | None = None,
                   resolved_path: Path | None = None,
                   view: _OutputView | None = None) -> dict[str, Any]:
    try:
        path = resolved_path if resolved_path is not None else _obligations.resolve_path(state, ob["path"])
    except (ValueError, OSError, RuntimeError) as exc:
        return {"passed": False, "gap": "path_unavailable", "evidence": {"path": ob["path"], "error": str(exc)}}
    now = observed_identity if observed_identity is not None else _capture.identity(path)
    exists = now.get("kind") == "file"
    size = now.get("size", 0) if exists else 0
    rows, evidence = _source_evidence(records, path, now, view=view)
    evidence.update(exists=exists, bytes=size)
    if not exists:
        return {"passed": False, "gap": "path_unavailable" if now.get("kind") == "error" else "missing", "evidence": evidence}
    if ob.get("non_empty", True) and size == 0:
        return {"passed": False, "gap": "empty", "evidence": evidence}
    record = run_manifest_reference(state, path, now.get("sha256")) if allow_input_reference else None
    reference = _obligations.input_reference(state, path) if allow_input_reference else None
    if allow_input_reference and reference is None:
        reference = _session_material(state, path)
    if reference is not None or record is not None:
        same, basis = _identity_matches(before_check, now) if before_check is not None else (True, "current")
        stable = now.get("kind") == "file" and same
        incomplete = (now.get("kind") == "error" or (before_check or {}).get("kind") == "error"
                      or basis == "hash_unavailable")
        evidence.update(identity_now=now, before_check=before_check)
        if record:
            evidence.update(object_kind="runtime_record_reference", record_reference=record,
                            limitation="Versioned lifecycle record; it supplies no sampling or output-production evidence.")
        else:
            evidence.update(object_kind="existing_input_reference", input_reference=reference,
                            limitation="identity observed during verification, not a run-start immutability proof")
            if reference.get("sha256") and reference["sha256"] != now.get("sha256"):
                return {"passed": False, "gap": "input_digest_unverified", "evidence": evidence}
        return {"passed": stable, "gap": None if stable else (
            "input_observation_incomplete_during_check" if incomplete else "input_changed_during_check"),
                "evidence": evidence}
    if not rows:
        return {"passed": False, "gap": "unattributed", "evidence": evidence}
    matches = [r for r in rows if not (r.get("invalidation") or r.get("discontinuity"))
               and _identity_matches(r.get("after"), now)[0]]
    if not matches:
        evidence["frozen_identities"] = [r.get("after") for r in rows][:3]
        # Retain the existing mismatch diagnostic while the object visibly
        # differs. Use the durable-loss diagnostic when old stat/hash fields
        # match again but their source is no longer valid.
        gap = ("output_identity_invalidated" if any(
            (r.get("invalidation") or r.get("discontinuity"))
            and _identity_matches(r.get("after"), now)[0] for r in rows)
            else "identity_changed_since_the_action")
        return {"passed": False, "gap": gap,
                "evidence": evidence}
    if before_check is not None:
        same, basis = _identity_matches(before_check, now)
        if not same:
            evidence.update(before_check=before_check, window_identity_basis=basis)
            gap = ("output_observation_incomplete_during_check" if basis == "hash_unavailable"
                   or before_check.get("kind") == "error" or now.get("kind") == "error"
                   else "output_changed_during_check")
            return {"passed": False, "gap": gap, "evidence": evidence}
    evidence["producers"] = [r["action_id"] for r in matches]
    evidence["identity_adjustments"] = [aid for r in matches for aid in r.get("identity_adjustments", [])]
    return {"passed": True, "evidence": evidence}


def _open_content_window(state, methods, *, snapshot=True):
    """Keep only file identities across command checks; each authorized path is sampled once."""
    opened, identities = {}, {}
    for method in methods:
        if method.get("content_error"):
            opened[method["id"]] = (method, None, {"error": method["content_error"]})
            continue
        if not {"json_value", "json_equals", "exact_sha256"}.intersection(method):
            continue
        try:
            path = _content_path(state, method["path"])
            if path not in identities:
                identities[path] = content_verification.observe(path)[0] if snapshot else None
            opened[method["id"]] = (method, path, identities[path])
        except (ValueError, OSError, RuntimeError) as exc:
            opened[method["id"]] = (method, None, {"error": str(exc)})
    return opened


def _content_check(method, evidence, observation):
    return {"name": method["id"], "passed": observation["passed"], "required": method["required"],
            "source": method["source"], "gap": None if observation["passed"] else "content_unverified",
            "evidence": {**evidence, "content_verification": observation}}


def _close_content_window(state, records, opened, view):
    """Recheck authorization and identity at close, then evaluate all fields of a file on the same bytes."""
    if not opened:
        return []
    result, by_path = {}, {}
    for name, (method, path, before) in opened.items():
        if path is None:
            result[name] = _content_check(method, {"path": method["path"]}, {"passed": False, "reason": before["error"]})
        else:
            by_path.setdefault(path, []).append(method)

    execution_ids = {r.get("action_id") for r in records if r.get("kind") == "action_started"
                     and r.get("effect_class") == "experiment" and r.get("tool") in {"safe_run_bash", "safe_execute_python"}}
    executions = {r["action_id"]: r["tool"] for r in _ledger.project_actions(records)
                  if r["action_id"] in execution_ids and r["state"] == "settled"
                  and type(r.get("exit_code")) is int and r["exit_code"] == 0}
    for path, candidates in by_path.items():
        methods = []
        for method in candidates:
            try:
                if _content_path(state, method["path"]) != path:
                    raise ValueError("content path changed during verification")
                methods.append(method)
            except (ValueError, OSError, RuntimeError) as exc:
                result[method["id"]] = _content_check(method, {"path": method["path"]}, {"passed": False, "reason": str(exc)})
        if not methods:
            continue
        before = opened[methods[0]["id"]][2]
        evidence = {"path": str(path)}
        try:
            identity, data = content_verification.observe(path)
            # Share bytes, not authority. An optional input observation must
            # never turn an existing input into a newly required output.
            by_role = {}
            for method in methods:
                allow_input = method["source"] == "model_interpretation"
                if allow_input not in by_role:
                    by_role[allow_input] = _file_evidence(
                        state, records, {"path": str(path), "non_empty": False},
                        resolved_path=path, allow_input_reference=allow_input, before_check=before,
                        observed_identity=identity, view=view)
                row = by_role[allow_input]
                evidence = row["evidence"]
                producers = evidence.get("producers") or []
                if row["passed"] and len(producers) == 1 and producers[0] in executions and not evidence.get("object_kind"):
                    evidence["measurement_action"] = {"action_id": producers[0], "tool": executions[producers[0]]}
                if not row["passed"] or data is None:
                    observation = {"passed": False, "reason": row.get("gap") or identity.get("hash_error")
                                   or identity.get("error") or "content unavailable"}
                else:
                    observation = content_verification.compare(data, identity, method)
                result[method["id"]] = _content_check(method, evidence, observation)
        except (OSError, ValueError, RuntimeError) as exc:
            for method in methods:
                result[method["id"]] = _content_check(method, evidence, {"passed": False, "reason": str(exc)})
    return [result[name] for name in opened]


def _close_advisory_reads(state, records, methods, checks, view):
    """A command can invalidate a prior observation, even when it exits zero.

    Only revisit selected witnesses. Required objects and JSON reads already
    close after all commands. Reuse their identities without expanding globs
    or turning optional observations into new delivery requirements.
    """
    last = max((i for i, c in enumerate(checks) if "command" in c["evidence"]
                and c["evidence"].get("executed") is not False), default=-1)
    if last < 0:
        return
    # A bounded JSON reader can decline a file whose ordinary identity is
    # available. Never substitute that reader's error for the file check.
    cache = {}

    def remember(evidence):
        identity = evidence.get("identity_now") or {}
        if (evidence.get("path") and identity.get("kind") == "file"
                and identity.get("sha256") and not identity.get("hash_error")):
            cache[evidence["path"]] = identity

    for check in checks[last + 1:]:
        remember(check["evidence"])
    methods = {ob["id"]: ob for ob in methods}
    for index, check in enumerate(checks):
        method = methods.get(check["name"])
        if not method or not check["passed"]:
            continue
        evidence = check["evidence"]
        if method["kind"] == "file" and index < last:
            witnesses = [{"path": evidence["path"], "before_check": evidence["identity_now"]}]
        elif method["kind"] == "glob":
            # The original members were selected before the first command.
            witnesses = evidence["selected_objects"]
        else:
            continue
        for witness in witnesses:
            requested = method["path"] if method["kind"] == "file" else witness["path"]
            path = witness["path"]
            try:
                target = _obligations.resolve_path(state, requested)
                if target != Path(path):
                    raise ValueError("selected path changed during verification")
            except (ValueError, OSError, RuntimeError) as exc:
                row = {"passed": False, "gap": "path_unavailable", "evidence": {"path": path, "error": str(exc)}}
            else:
                row = _file_evidence(state, records, {"path": path, "non_empty": False},
                                     before_check=witness["before_check"], observed_identity=cache.get(path),
                                     allow_input_reference=True, resolved_path=target, view=view)
                remember(row["evidence"])
            if row["passed"]:
                continue
            check.update(passed=False, gap=row["gap"])
            if method["kind"] == "file":
                check["evidence"] = {**row["evidence"], "before_check": witness["before_check"]}
            else:
                evidence.setdefault("members", []).append(
                    {"passed": False, "gap": row["gap"], **row["evidence"]})


def direct_content_observations(state):
    """No report or checker execution. Read bounded, already designated outputs only."""
    methods = [m for m in _obligations.frozen(state) if m["required"] and m["kind"] == "file"
               and {"json_equals", "json_value", "content_error"}.intersection(m)]
    source = _obligations.task_source(state)
    assignment = task_criteria.assignment(source)
    condition = task_criteria.mpi_condition(source)
    if not methods and not assignment and not condition:
        return None
    records = _ledger.open_ledger(state, write=False).records()
    view = _OutputView(records)
    literals = task_criteria.bind(assignment, view.by_path, {m["id"] for m in methods}, state, records)
    # Limit automatic reads on normal termination. No checker runs between
    # opening and observing, so a single validated read per path suffices.
    selected = [*literals, *methods][:16]
    opened = _open_content_window(state, selected, snapshot=False)
    observed = _close_content_window(state, records, opened, view)
    findings = []
    for check in observed:
        info = check["evidence"]
        content = info["content_verification"]
        findings.append({"name": check["name"], "source": check["source"],
                         "path": info.get("path"), "sha256": (info.get("identity_now") or {}).get("sha256"),
                         "status": content_verification.comparison_status(content),
                         "fields": content.get("failed_pointers", []), "reason": content.get("reason")})
    result = {"observed": findings, "not_read": len(methods) + len(literals) - len(selected)}
    if condition:
        result["execution_condition"] = mpi_runtime.assess_world(condition, records, observed, methods)
    return result


def _record_identity_discontinuities(led: _ledger.Ledger, checks: list[dict[str, Any]]) -> None:
    """Append immutable B observations once, with no separate mutable state.

    Replays confirm durability of the first observation instead of replacing
    its observed identity with the latest readback. Scope is one path and one
    recorded producer generation; an independent new generation is unaffected.
    """
    records = led.records()
    existing = {row.get("producer_generation"): row for row in records
                if row.get("kind") == "output_identity_invalidated"}
    settled = {row.get("action_id") for row in records if row.get("kind") == "action_settled"}
    pending = [row for row in records if row.get("kind") == "action_started"
               and row.get("action_id") not in settled and row.get("tool") != "finish.check"]

    def owned_by_pending_writer(path):
        target = Path(path)
        for row in pending:
            if str(target) in (row.get("candidates") or []):
                return True
            roots = [*((row.get("observation_boundary") or {}).get("roots") or []),
                     *([row["work_root"]] if row.get("work_root") else [])]
            if any(target.is_relative_to(Path(root)) for root in roots):
                return True
        return False

    def facts(evidence):
        yield from evidence.get("identity_discontinuities", [])
        for member in evidence.get("members", []):
            yield from facts(member)

    candidates = {}
    for check in checks:
        for fact in facts(check.get("evidence") or {}):
            # A recorded writer that has not settled still owns its window.
            # Its before/after observation, not an early finish, must decide
            # whether the continuous chain was preserved.
            if not owned_by_pending_writer(fact["path"]):
                candidates.setdefault(fact["producer_generation"], fact)
    # A previous row may be visible after fsync failed. Re-acknowledge it only
    # through append_once, which confirms both file and parent durability.
    for generation, fact in {**candidates, **existing}.items():
        fields = {key: fact[key] for key in ("path", "producer_action_id", "producer_generation",
                                             "producer_identity", "observed_identity")}
        if "witness" in fact:
            fields["witness"] = fact["witness"]
        try:
            led.append_once("output_identity_invalidated", f"output-identity:{generation}", **fields)
        except (OSError, _ledger.LedgerError) as exc:
            raise _FinishAssemblyError(
                "output_identity_observation_not_durable",
                "输出身份断链的观察未确认持久化；不能把后续快照匹配当成已恢复的来源。",
                owner="experiment_runtime", payload_must_not_rerun=True,
                next_action="保留当前产物；恢复账本写入后重试 finish。不要回拨时间戳或为改变来源重跑载荷。",
                cause=f"{type(exc).__name__}: {exc}",
            ) from exc


def _empty_directory_evidence(state: Any, records: list[dict[str, Any]], path: Path,
                              current: dict[str, Any], *,
                              before_check: dict[str, Any] | None = None,
                              view: _OutputView | None = None) -> dict[str, Any]:
    sources, evidence = _source_evidence(records, path, current, view=view)
    evidence["identity_adjustments"] = []
    reference = _obligations.input_reference(state, path)
    if reference is not None:
        evidence["input_reference"] = reference
        stable = before_check is None or _identity_matches(before_check, current)[0]
        return {"passed": stable, "gap": None if stable else "input_changed_during_check", "evidence": evidence}
    rows = [row for row in sources if not (row.get("invalidation") or row.get("discontinuity"))
            and _identity_matches(row.get("after"), current)[0]]
    evidence["producers"] = [row["action_id"] for row in rows]
    evidence["identity_adjustments"] = [aid for row in rows for aid in row.get("identity_adjustments", [])]
    return {"passed": bool(rows), "gap": None if rows else "unattributed_directory", "evidence": evidence}


def _directory_evidence(state: Any, records: list[dict[str, Any]], path: Path, *,
                        before_check: dict[str, Any] | None = None,
                        before_members: dict[str, Any] | None = None,
                        view: _OutputView | None = None) -> dict[str, Any]:
    """A directory is a bounded collection, not a file nor a provenance waiver.

    This is a C view of existing B observations, never another manifest owner.
    Nonempty containers are supported by the actual members' identities and
    lineage. Empty output directories need their own observed creation/change;
    an existing input directory remains an input reference, not a new result.
    """
    current = _capture.identity(path)
    evidence: dict[str, Any] = {
        "path": str(path), "exists": current.get("kind") != "missing",
        "object_kind": "directory", "identity_now": current,
        "producers": [], "identity_adjustments": [], "members": [],
    }
    if current.get("kind") != "dir":
        # The current container can disappear or become inaccessible. Preserve
        # observations of previously selected members, including absence;
        # an unreadable member remains unknown, never a proved deletion.
        evidence["members"] = [
            {"passed": False, "gap": "object_kind_changed",
             **_source_evidence(records, Path(value), _capture.identity(Path(value)), view=view)[1]}
            for value in (before_members or {}).get("entries", {})]
        return {"passed": False, "gap": "object_kind_changed", "evidence": evidence}
    snapshot = _capture.snapshot([], [path], include_directories=True)
    coverage = snapshot.get("root_coverage") or []
    evidence["coverage"] = coverage
    evidence["truncated"] = bool(snapshot.get("truncated"))
    evidence["limitation"] = "bounded member observations; directory identity alone does not prove member contents"
    gaps = []
    producers: set[str] = set()
    adjustments: set[str] = set()
    input_root = _obligations.input_reference(state, path)
    entries = snapshot.get("entries") or {}
    previous_entries = (before_members or {}).get("entries") or {}
    # Only leaf directories are independent empty objects. Intermediate
    # containers derive their delivered contents from their actual members;
    # requiring a fresh producer for every old parent would invent a task.
    parents_with_members = {str(Path(value).parent) for value in entries if Path(value) != path}
    # A subtree omitted by capture cannot be silently claimed as a verified
    # part of a whole-directory delivery. No recursive symlink traversal.
    after_complete = bool(coverage) and not snapshot.get("truncated") and not any(
        row.get("status") != "complete" for row in coverage)
    if not after_complete:
        gaps.append({"path": str(path), "gap": "directory_observation_incomplete"})
    before_complete = bool(before_members and before_members.get("root_coverage")) and not (
        before_members.get("snapshot_error") or before_members.get("truncated") or any(
            row.get("status") != "complete" for row in before_members.get("root_coverage", [])))
    if not before_complete:
        gaps.append({"path": str(path), "gap": "directory_before_observation_incomplete"})
    view = view or _OutputView(records)
    for value, observed in entries.items():
        member = Path(value)
        kind = observed.get("kind")
        if kind == "dir" and value in parents_with_members:
            continue
        if kind == "dir":
            row = _empty_directory_evidence(state, records, member, observed,
                    before_check=previous_entries.get(value), view=view)
        elif kind != "file":
            row = {"passed": False, "gap": "member_kind_unverified",
                   "evidence": {"path": value, "identity_now": observed}}
        else:
            row = _file_evidence(state, records, {"path": value, "non_empty": False},
                                 allow_input_reference=True,
                                 before_check=previous_entries.get(value), view=view)
        facts = row["evidence"]
        producers.update(facts.get("producers") or [])
        adjustments.update(facts.get("identity_adjustments") or [])
        evidence["members"].append({"passed": row["passed"], "gap": row.get("gap"), **facts})
        if not row["passed"]:
            gaps.append({"path": value, "gap": row.get("gap")})
    if input_root:
        evidence["input_reference"] = input_root
    # Input/output provenance differs, but a passed check refers to the same
    # observed object in either case. Checking only surviving output members
    # would let a directory lose required contents after the check succeeded.
    # These are existing bounded observations, not an atomic filesystem lease.
    if before_complete and after_complete and set(previous_entries) != set(entries):
        gaps.append({"path": str(path), "gap": "directory_members_changed_during_check"})
    for value in previous_entries.keys() & entries.keys():
        previous, observed = previous_entries[value], entries[value]
        if (value in parents_with_members and previous.get("kind") == observed.get("kind") == "dir"):
            # A nonempty container's mtime is not its members' content.
            same, basis = previous.get("inode") == observed.get("inode"), "directory_inode"
        else:
            same, basis = _identity_matches(previous, observed)
        if not same:
            gap = ("directory_member_observation_incomplete" if basis == "hash_unavailable"
                   or previous.get("kind") == "error" or observed.get("kind") == "error"
                   else "directory_member_changed_during_check")
            gaps.append({"path": value, "gap": gap, "basis": basis})
    if after_complete:
        # Do not inspect only survivors: a vanished member is an observation,
        # not permission to resurrect its old producer if the file reappears.
        for value in previous_entries.keys() - entries.keys():
            facts = _source_evidence(records, Path(value), _capture.identity(Path(value)), view=view)[1]
            evidence["members"].append({"passed": False, "gap": "missing", **facts})
    evidence["producers"] = sorted(producers)
    evidence["identity_adjustments"] = sorted(adjustments)
    evidence["member_count"] = len(evidence["members"])
    evidence["member_gaps"] = gaps
    return {"passed": not gaps, "gap": "directory_members_unverified" if gaps else None,
            "evidence": evidence}


def _glob_evidence(state: Any, records: list[dict[str, Any]], ob: dict[str, Any], *,
                   view: _OutputView | None = None) -> dict[str, Any]:
    try:
        pattern = str(_obligations.resolve_path(state, ob["pattern"]))
    except (ValueError, OSError, RuntimeError) as exc:
        return {"passed": False, "gap": "path_unavailable", "evidence": {"pattern": ob["pattern"], "error": str(exc)}}
    matches = sorted(Path(p) for p in _glob.glob(pattern, recursive=True) if Path(p).is_file())
    candidates: dict[str, dict[str, Any]] = {}
    fatal_actions = {str(row.get("action_id")) for row in records
                     if row.get("kind") == "action_settled" and row.get("fatal_signals")}
    view = view or _OutputView(records)
    for path in matches:
        candidates[str(path)] = _file_evidence(
            state, records, {"path": str(path), "non_empty": False},
            allow_input_reference=ob.get("source") == "model_interpretation", view=view)
    attributed = [p for p, row in candidates.items() if row["passed"] and row["evidence"].get("producers")]
    reference_paths = {p for p, row in candidates.items() if row["passed"] and row["evidence"].get("input_reference")}
    record_paths = {p for p, row in candidates.items() if row["passed"] and row["evidence"].get("record_reference")}
    selected_references = reference_paths | record_paths
    unattributed = [str(p) for p in matches if str(p) not in attributed and str(p) not in selected_references]
    eligible = [p for p, row in candidates.items() if row["passed"] and not fatal_actions.intersection(
        [*row["evidence"].get("producers", []), *row["evidence"].get("identity_adjustments", [])])]
    # Prefer a settled zero-exit witness when several candidates satisfy the
    # same predicate, without rejecting a valid nonzero-exit candidate when
    # it is needed. This is evidence selection, not another acceptance gate.
    nonzero = {str(row.get("action_id")) for row in records
               if row.get("kind") == "action_settled" and row.get("exit_code") not in (0, None)}
    eligible.sort(key=lambda p: bool(nonzero.intersection(
        [*candidates[p]["evidence"].get("producers", []),
         *candidates[p]["evidence"].get("identity_adjustments", [])])))
    minimum = int(ob.get("min_count") or 1)
    selected = eligible[:minimum]
    passed = len(selected) >= minimum
    # When the predicate cannot be met, retain observed failed candidates as
    # explanatory facts; when it can, unselected matches are not deliverables.
    witness_paths = selected if passed else list(candidates)
    witnesses = [candidates[p]["evidence"] for p in witness_paths]
    evidence = {"pattern": pattern, "matched": len(matches), "attributed": attributed[:50],
                "unattributed": unattributed[:50], "min_count": minimum,
                "selected": selected, "unselected_count": len(matches) - len(selected),
                "producers": sorted({aid for row in witnesses for aid in row.get("producers", [])}),
                "identity_adjustments": sorted({aid for row in witnesses for aid in row.get("identity_adjustments", [])}),
                "input_references": [candidates[p]["evidence"] for p in selected if p in reference_paths],
                "record_references": [candidates[p]["evidence"]["record_reference"] for p in selected if p in record_paths],
                "selected_objects": [{"path": p, "before_check": candidates[p]["evidence"]["identity_now"]
                                      if p == candidates[p]["evidence"]["path"] else _capture.identity(Path(p))}
                                     for p in selected],
                "identity_discontinuities": [fact for row in candidates.values()
                                             for fact in row["evidence"].get("identity_discontinuities", [])]}
    if passed and len(matches) > minimum:
        # Keep only failed producer identities for the surplus. The path
        # previews above may be truncated and cannot prove this relationship.
        surplus = set(attributed).difference(selected)
        rejected = {aid for p in surplus for aid in candidates[p]["evidence"].get("producers", [])
                    if aid in nonzero or aid in fatal_actions}
        if rejected:
            evidence["unselected_failed_producers"] = sorted(rejected)
    return {"passed": passed, "gap": None if passed else "missing" if not matches else "unattributed", "evidence": evidence}


def read_only_roots(state: Any, cwd: str | None) -> tuple[list[Path], list[Path]]:
    """检查命令的只读执行根（Codex 21 号 P0-E）。

    ``sandbox_write_targets=[]`` 并不等于只读：``bash_sandbox_roots`` 仍会按 cwd 的
    可写角色加进 writable roots，而 ``_exec_and_log`` 又要求至少有一个可写根。所以
    这里把该 run 的**所有**角色根压成只读，另给一个工作域 scratch 作为唯一
    可写根：命令跑得起来，往交付物或源码写就是 EACCES。scratch 可复用、保留在盘，
    不声称为空或独立证据；实际目录在核验结果中披露。
    """
    try:
        from .safe_bash import _sandbox_roots_for_payload
    except ImportError:  # pragma: no cover
        from tools.safe_bash import _sandbox_roots_for_payload  # type: ignore
    from core.project_workspace import working_directory
    from core.sandbox import model_path_is_writable
    from .path_roles import matching_path_roles, IMMUTABLE_ROLES
    scratch = (working_directory(state) / ".experiment_check_work" / str(state.run_id) / "check_scratch").resolve()
    if not model_path_is_writable(state, scratch):
        raise ValueError("check scratch is outside the current writable scope")
    if any(not role.writable or role.container_only or role.role in IMMUTABLE_ROLES
           for role in matching_path_roles(scratch, state)):
        raise PermissionError("check scratch is inside an explicitly protected path role")
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        writable, readonly = _sandbox_roots_for_payload(
            state, cwd or str(state.root), sandbox_profile="bash", authorized_targets=None)
    except Exception:
        writable, readonly = [], [Path(state.root)]
    read_only = []
    for root in [*writable, *readonly]:
        root_path = Path(str(root))
        if root_path == scratch or scratch in root_path.parents:
            continue
        if root_path not in read_only:
            read_only.append(root_path)
    return [scratch], read_only


async def _default_check_runner(state: Any, ob: dict[str, Any]) -> dict[str, Any]:
    """检查命令走与 safe_run_bash 同一条沙箱路径，但用只读执行根，并进账本。"""
    try:
        from .safe_bash import _exec_and_log, _bash_static_validity_block  # type: ignore
        from .bash_paths import uses_wsl_paths
        from .execution_guard import classify_high_risk
    except ImportError:  # pragma: no cover
        from tools.safe_bash import _exec_and_log, _bash_static_validity_block  # type: ignore
        from tools.bash_paths import uses_wsl_paths  # type: ignore
        from tools.execution_guard import classify_high_risk
    # A read-only filesystem does not prevent signals or external control.
    # Reuse execution's safety analysis; do not let verification be an alternate
    # launch/approval channel. Risky work belongs in the normal authorized tool,
    # after which its evidence can be checked here without repeating the effect.
    from . import result_acceptance
    if result_acceptance.restricted(state) and not result_acceptance.is_inspection_command(state, ob["command"]):
        return {"exit_code": None, "stdout_tail": "", "stderr_tail": "", **result_acceptance.refusal("finish.check")}
    admission = _bash_static_validity_block(
        state, ob["command"], expected_duration_s=None, check_after_seconds=None)
    risk = classify_high_risk(ob["command"], mode="shell")
    if admission is not None or risk is not None:
        return {"exit_code": None, "executed": False, "stdout_tail": "", "stderr_tail": "",
                "error": "核验命令不满足既有执行边界或包含高风险动作；实际操作请走原授权工具，这里只检查其结果，不重做副作用。",
                "admission": admission, "risk_category": risk}
    cwd = str(_obligations.resolve_path(state, ob.get("cwd") or "."))
    roots = read_only_roots(state, cwd)
    scratch_path = roots[0][0]
    if uses_wsl_paths():
        from core.isolation import target_paths

        try:
            # Roots stay in Core's host coordinates; only the shell's variable
            # value belongs to WSL. Command bodies are not rewritten by Core.
            scratch_path = target_paths().to_linux(scratch_path)
            if not isinstance(scratch_path, str) or not scratch_path.startswith("/"):
                raise ValueError("Core did not return an absolute Linux scratch path")
        except Exception as exc:
            return {"exit_code": None, "executed": False, "stdout_tail": "", "stderr_tail": "",
                    "error": ("[check_scratch_target_unavailable] WSL 核验临时目录无法映射："
                              f"{type(exc).__name__}: {exc}。核验尚未执行；"
                              "恢复所选 WSL 执行目标后重试核验，无需重跑原实验。")}
    scratch = shlex.quote(str(scratch_path))
    command = f"export TMPDIR={scratch} TMP={scratch} TEMP={scratch}\n{ob['command']}"
    result = await _exec_and_log(state, command, timeout=int(ob.get("timeout_s") or 120),
                                 cwd=cwd, sandbox_profile="bash", sandbox_roots=roots, _read_only_check=True)
    # A timeout has no exit code. Preserve the executor's outcome and residual
    # output instead of turning it into an unexplained, apparently unrun check.
    status = result.get("status")
    error = result.get("error")
    if status == "timeout" and not error:
        limit = result.get("timeout_s")
        error = f"核验命令在 {limit} 秒后超时，未观测到退出码。" if limit is not None else "核验命令超时，未观测到退出码。"
    executed = result.get("executed")
    if type(executed) is not bool:
        executed = result.get("payload_spawned")
    if type(executed) is not bool:
        executed = True if type(result.get("returncode")) is int else None
    return {"exit_code": result.get("returncode"),
            "executed": executed,
            "execution_status": status,
            "timeout_s": result.get("timeout_s"),
            "next_steps": result.get("next_steps"),
            "stdout_tail": str(result.get("stdout_tail") or result.get("stdout") or result.get("partial_stdout") or "")[-2000:],
            "stderr_tail": str(result.get("stderr_tail") or result.get("stderr") or result.get("partial_stderr") or "")[-2000:],
            "error": error,
            "execution_profile": {"writable_roots": [str(p) for p in roots[0]],
                                  "read_only_roots": [str(p) for p in roots[1]][:12],
                                  "note": "请求的写入范围仅限列出的临时工作区，其余根请求只读。工作区可能复用，其内容不是独立证据"}}


_check_runner: CheckRunner = _default_check_runner


async def _check_evidence(state: Any, led: _ledger.Ledger, ob: dict[str, Any]) -> dict[str, Any]:
    action_id = f"check-{ob['id']}"
    records = led.records()
    used_ids = {row.get("action_id") for row in records}
    if action_id in used_ids:
        # Rechecking with another method is a new physical execution, never an
        # overwrite of the previous check's result (including failed results).
        action_id = f"{action_id}-{max((row['seq'] for row in records), default=0) + 1}"
        while action_id in used_ids:
            action_id += "_"
    led.append("action_started", action_id=action_id, tool="finish.check", command=ob["command"],
               effect_class="support", namespace=None, work_root=ob.get("cwd"),
               verification_method=ob)
    try:
        run = await _check_runner(state, ob)
    except Exception as exc:  # 检查命令自己炸了：如实记，不冒充通过
        run = {"exit_code": None, "executed": None, "error": f"{type(exc).__name__}: {exc}", "stdout_tail": "", "stderr_tail": ""}
    led.append("action_settled", action_id=action_id, state="settled", exit_code=run.get("exit_code"),
               error=run.get("error"), executed=run.get("executed", type(run.get("exit_code")) is int),
               execution_status=run.get("execution_status"), timeout_s=run.get("timeout_s"))
    expected_exit = int(ob.get("expect_exit", 0))
    marker = ob.get("expect_stdout_contains")
    exit_ok = (type(run.get("exit_code")) is int and run["exit_code"] == expected_exit
               and run.get("executed", True) is True and not run.get("error"))
    marker_ok = (marker is None) or (marker in (run.get("stdout_tail") or ""))
    evidence = {"action_id": action_id, "command": ob["command"], "exit_code": run.get("exit_code"), "expected_exit": expected_exit,
                "marker": marker, "marker_found": marker_ok if marker else None,
                "stdout_tail": (run.get("stdout_tail") or "")[-400:], "error": run.get("error"),
                "stderr_tail": (run.get("stderr_tail") or "")[-2000:],
                "executed": run.get("executed", type(run.get("exit_code")) is int),
                "execution_status": run.get("execution_status"), "timeout_s": run.get("timeout_s"),
                "next_steps": run.get("next_steps"),
                "admission": run.get("admission"), "risk_category": run.get("risk_category"),
                "execution_profile": run.get("execution_profile")}
    if evidence["executed"] is True and exit_ok and marker_ok:
        return {"passed": True, "evidence": evidence}
    return {"passed": False, "gap": "check_failed", "evidence": evidence}


# ── 矛盾 ─────────────────────────────────────────────────────────────────────

def _job_contradictions(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Require settled ownership, not a successful outcome for every attempt.

    Authoritative terminal facts remain in B and the delivery's job references.
    Current task requirements, output identity and applicable fatal evidence
    decide acceptance; terminal failure history is disclosed, never rewritten.
    A later success alone does not prove a failed job repaired or unrelated.
    """
    jobs = _ledger.project_jobs(records)
    out: list[dict[str, Any]] = []
    for row in records:
        if row.get("kind") != "job_terminal":
            continue
        measurement = row.get("study_measurement") or {}
        if issue := measurement.get("input_integrity"):
            problem = "内容已变化" if issue["status"] == "changed" else "无法核实"
            out.append({"name": "study_input_integrity", "job": row["nonce"],
                        "input_integrity": issue,
                        "reason": f"本轮登记的实验输入 {issue['path']!r} {problem}。"
                                  "请核对原始版本，本次测量不能用于确认结论。"})
    for nonce, job in jobs.items():
        if job["state"] in {"intent", "submitted"}:
            out.append({"name": "jobs_open", "job": nonce, "external_id": job.get("external_id"),
                        "reason": "作业尚未终态"})
        elif job["state"] == "unknown":
            out.append({"name": "jobs_unknown", "job": nonce, "reason": job.get("unknown_reason")})
    return out


def _could_change_required_files(start, evaluation):
    """Exclude an unfinished writer only from positively verified, physically disjoint files."""
    roots = start.get("enforced_write_roots")
    if start.get("tool") == "safe_write_file":
        # The node records its exact resolved target as the first candidate.
        roots = (start.get("candidates") or [])[:1]
    if not isinstance(roots, list) or not roots or not all(isinstance(r, str) and Path(r).is_absolute() for r in roots):
        return True
    required = [c for c in evaluation.get("checks", []) if c.get("required")
                and (c.get("evidence") or {}).get("frozen_by") != "finish"]
    if not required:
        return True
    try:
        roots = [Path(r).resolve() for r in roots]
        for check in required:
            name = (check.get("evidence") or {}).get("path")
            if not name or not check.get("passed"):
                return True
            path = Path(name).resolve(strict=True)
            if not path.is_file() or path.stat().st_nlink != 1 or any(path.is_relative_to(r) for r in roots):
                return True
    except (OSError, RuntimeError):
        return True
    return False


def _action_contradictions(
    records: list[dict[str, Any]], evaluation: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Keep action outcome, output provenance and task acceptance distinct.

    A nonzero composite command may have produced valid outputs before an
    auxiliary command failed. Its exit remains in B, not a blanket rejection
    of everything it wrote. Required checks determine task acceptance; open
    actions and applicable fatal evidence still contradict completion. Neither
    a passing check nor a later command rewrites the original producer/exit.
    """
    actions = _ledger.project_actions(records)
    starts = {}
    fatal = {}
    for row in records:
        action_id = str(row.get("action_id") or "")
        if row.get("kind") == "action_started":
            starts[action_id] = row
        if row.get("kind") == "action_settled" and row.get("fatal_signals"):
            fatal[action_id] = list(row.get("fatal_signals") or [])
    evaluation = evaluation or {}
    current_lineage: set[str] = set()
    for check in evaluation.get("checks", []):
        if not check.get("required"):
            continue
        evidence = check.get("evidence") or {}
        if "producers" in evidence:
            producers = set(evidence.get("producers") or [])
            current_lineage.update(producers)
            current_lineage.update(evidence.get("identity_adjustments") or [])

    out: list[dict[str, Any]] = []
    for action in actions:
        aid = action["action_id"]
        start = starts.get(aid, {})
        file_write = action.get("tool") == "safe_write_file"
        if (start.get("effect_class", "experiment") != "experiment" and not file_write
                or action.get("tool") == "finish.check"):
            continue
        if action.get("state") == "started":
            if not _could_change_required_files(start, evaluation):
                continue
            out.append({"name": "action_open", "action": aid,
                        "reason": "该动作的写入结果尚未确认，无法排除对交付物的影响"})
            continue
        # Actual required execution/quality checks are evaluated separately.
        # Do not invent an extra "every producer exited zero" requirement.
        if not file_write and aid in current_lineage and fatal.get(aid):
            out.append({"name": "fatal_signal",
                        "action": aid, "exit_code": action.get("exit_code"),
                        "fatal_signals": fatal.get(aid) or [],
                        "reason": "当前交付对象仍关联已观察到的 fatal 信号；核对相关结果与任务要求，不能靠无关成功命令消除。"})
    return out


# ── 谓词 ─────────────────────────────────────────────────────────────────────

async def evaluate(state: Any, led: _ledger.Ledger, verification: Any = None,
                   deliverables: list[dict[str, Any]] | None = None, *, previous=None) -> dict[str, Any]:
    records = led.records()
    obligations = _obligations.frozen(state)
    try:
        interpreted = _task_verification.prepare(state, verification, keep_observations=True)
    except _task_verification.VerificationError as exc:
        # Optional model-authored methods are not a protocol admission gate.
        # No executable groups, or a request-wide error. Frozen conditions
        # and delivered objects are still evaluated independently.
        interpreted = {"source_task": _obligations.task_source(state),
                       "semantic_coverage": "not_assessed", "requirements": [],
                       "checks": [], "issues": [s["reason"] for s in exc.skipped_groups] or [str(exc)]}
        if isinstance(verification, list):
            interpreted["submitted_groups"] = len(verification)
        if exc.skipped_groups:
            interpreted["skipped_groups"] = exc.skipped_groups
    if interpreted.get("issues"):
        led.append("task_verification_unavailable", issues=interpreted["issues"])
    if interpreted["checks"]:
        led.append("task_verification_proposed", **interpreted)
    checks: list[dict[str, Any]] = []
    # Read content observations at the closing edge of the check window. A
    # later command must not turn an earlier successful read into stale proof.
    applicable = [*obligations, *interpreted["checks"]]
    view = _OutputView(records)
    literals = task_criteria.bind(task_criteria.assignment(interpreted["source_task"]), view.by_path,
                                  {ob["id"] for ob in applicable}, state, records)
    if literals:
        interpreted["task_literals"] = literals
    elif deliverables or any(m["kind"] == "file" and m["required"] for m in obligations):
        target = task_criteria.output_reference(interpreted["source_task"], view.by_path, state, records)
        if target:
            interpreted["output_reference"] = target
    content_methods = _open_content_window(state, [*applicable, *literals])
    gaps: list[dict[str, Any]] = []
    # Objects remain visible even when the model changes its checking method.
    # Formal required files are independently evaluated below, never exempted
    # by an input reference or a new interpretation in C.
    objects: dict[str, dict[str, Any]] = {}
    object_items = [*(deliverables or []), *[ob for ob in applicable if ob["kind"] == "file" and ob["required"]]]
    # A glob is a candidate/min_count predicate, not a declaration that every
    # matching old file is a required deliverable. Its own evaluator retains
    # selected member identities and lineage; explicit objects remain required.
    # Keep the declaration → actual check link across duplicate paths, formal
    # requirements and aliases. Never infer a match from the basename.
    declared_paths: dict[str, list[int]] = {}
    for position, item in enumerate(object_items):
        if not item.get("path"):
            continue
        try:
            path = _obligations.resolve_path(state, item["path"])
            reference = _obligations.input_reference(state, path)
            key = str(path)
            objects[key] = {"path": key, "input_reference": reference,
                            "before_check": _capture.identity(path)}
            if objects[key]["before_check"].get("kind") == "dir":
                objects[key]["before_members"] = _capture.snapshot([], [path], include_directories=True)
        except (ValueError, OSError, RuntimeError) as exc:
            key = str(item["path"])
            objects[key] = {"path": key, "error": str(exc)}
        if position < len(deliverables or []):
            declared_paths.setdefault(key, []).append(position)
    # Select necessary witnesses before ANY check executes. A check appearing
    # before a glob must not turn its post-check identity into a fake baseline.
    initial_globs = {}
    for ob in applicable:
        if ob["kind"] == "glob":
            row = _glob_evidence(state, records, ob, view=view)
            initial_globs[ob["id"]] = row
            if ob["required"]:
                for selected in row["evidence"].get("selected_objects", []):
                    objects.setdefault(selected["path"], selected)
    # Persist the opening window before awaiting ANY checker. Otherwise a
    # checker can restore old metadata after we already observed the break,
    # and a later retry would have no durable memory of that observation.
    opening = [{"evidence": row["evidence"]} for row in initial_globs.values()]
    for obj in objects.values():
        if obj.get("error"):
            continue
        snapshot = obj.get("before_members")
        if snapshot is not None:
            entries = snapshot.get("entries") or {}
            parents = {str(Path(value).parent) for value in entries if value != obj["path"]}
            selected = [(value, identity) for value, identity in entries.items()
                        if identity.get("kind") != "dir" or value not in parents]
        else:
            selected = [(obj["path"], obj["before_check"])]
        for value, identity in selected:
            opening.append({"evidence": _source_evidence(records, Path(value), identity, view=view)[1]})
    _record_identity_discontinuities(led, opening)
    records = led.records()
    # Initial glob witnesses were chosen before the checks, but may have just
    # had a broken source persisted. Reuse the selection; final object checks
    # below apply the same refreshed B view to every selected member.
    for ob in applicable:
        kind = ob["kind"]
        if kind == "task":
            # Natural task text stays authoritative. Requiring the model to
            # translate it into another checklist adds no semantic guarantee
            # and makes optional checking methods a completion ceremony.
            continue
        if kind == "artifact":
            checks.append({"name": ob["id"], "passed": True, "required": ob["required"],
                           "evidence": {"artifact_type": ob["artifact_type"], "frozen_by": "finish"}})
            continue
        if ob["id"] in content_methods:
            continue
        if kind == "file":
            row = _file_evidence(state, records, ob, allow_input_reference=ob.get("source") == "model_interpretation", view=view)
        elif kind == "glob":
            row = initial_globs[ob["id"]]
        else:
            row = await _check_evidence(state, led, ob)
        checks.append({"name": ob["id"], "passed": row["passed"], "required": ob["required"],
                       "source": ob.get("source"),
                       "gap": row.get("gap"),
                       "evidence": row["evidence"]})
        if not row["passed"] and ob["required"]:
            gaps.append({"obligation": ob["id"], "kind": kind, "gap": row.get("gap"), "evidence": row["evidence"]})
    # A check is itself a ledgered support action. Re-read after all checks so
    # contradictions and the delivery snapshot describe one final B view.
    records = led.records()
    view = _OutputView(records)
    for row in _close_content_window(state, records, content_methods, view):
        checks.append(row)
        if row["required"] and not row["passed"]:
            gaps.append({"obligation": row["name"], "kind": "file",
                         "gap": row["gap"], "evidence": row["evidence"]})
    for index, obj in enumerate(objects.values()):
        name = f"delivery_object_{index}"
        path = Path(obj["path"])
        if obj.get("error"):
            row = {"passed": False, "gap": "path_unavailable", "evidence": obj}
        elif obj.get("before_check", {}).get("kind") == "dir":
            row = _directory_evidence(state, records, path, before_check=obj.get("before_check"),
                                      before_members=obj.get("before_members"), view=view)
        else:
            row = _file_evidence(state, records, {"path": str(path), "non_empty": False},
                                 allow_input_reference=True, before_check=obj.get("before_check"), view=view)
        checks.append({"name": name, "required": True, "assessment_kind": "delivery_object",
                       "model_declared": obj["path"] in declared_paths,
                       "declaration_indices": declared_paths.get(obj["path"], []),
                       "passed": row["passed"], "evidence": row["evidence"]})
        if not row["passed"]:
            gaps.append({"obligation": name, "kind": "delivery_object", "gap": row.get("gap"), "evidence": row["evidence"]})
    _close_advisory_reads(state, records, interpreted["checks"], checks, view)
    _record_identity_discontinuities(led, checks)
    records = led.records()
    contradictions = _job_contradictions(records) + _action_contradictions(
        records, {"obligations": obligations, "checks": checks, "task_verification": interpreted})
    # Object findings still constrain success, but are not additional task
    # requirements. Do not count the same required file a second time merely
    # because it is also listed as a deliverable.
    required = [c for c in checks if c["required"] and c["evidence"].get("frozen_by") != "finish"
                and c.get("assessment_kind") != "delivery_object"]
    satisfied = [c for c in required if c["passed"]]
    predicate = not gaps and not contradictions
    claims = None
    if content_methods or any(entry.get("commitment") for entry in interpreted["requirements"]):
        claims = claim_evidence.summarize(state, interpreted, checks, formal_obligations=obligations,
                                          previous=previous)
        inactive = {name for entry, item in zip(interpreted["requirements"], claims["items"])
                    if item["status"] == "not_triggered" for name in entry["check_names"]}
        for check in checks:
            if check["name"] in inactive:
                check["applicable"] = False
    return {"obligations": obligations, "checks": checks, "gaps": gaps, "contradictions": contradictions,
            "claim_evidence": claims,
            "task_verification": interpreted,
            "success_supported": predicate, "required_total": len(required), "required_satisfied": len(satisfied)}


def _failure_context(records: list[dict[str, Any]], evaluation: dict[str, Any]) -> list[dict[str, Any]]:
    """Bounded recovery context from B; not a new verdict or retry relation."""
    starts = {row["action_id"]: row for row in records if row.get("kind") == "action_started"}
    paths: dict[str, set[str]] = {}
    for check in evaluation.get("checks", []):
        evidence = check.get("evidence") or {}
        for obj in [evidence, *evidence.get("members", [])]:
            for aid in [*obj.get("producers", []), *obj.get("identity_adjustments", [])]:
                if obj.get("path"):
                    paths.setdefault(aid, set()).add(obj["path"])
    failed = [action for action in _ledger.project_actions(records)
              if action.get("exit_code") not in (0, None) and action.get("tool") != "finish.check"]
    failed.sort(key=lambda action: action["action_id"] not in paths)
    return [{
        "action": action["action_id"], "exit_code": action.get("exit_code"),
        "command": str(starts.get(action["action_id"], {}).get("command") or "")[:800],
        "paths": sorted(paths.get(action["action_id"], []))[:10],
        "meaning": "命令非零退出仍保留；不自动证明这些对象无效，也不代表失败已恢复。按实际任务条件核验。",
    } for action in failed[:8]]


def _reachable_outcomes(evaluation: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    if evaluation["required_satisfied"] > 0:
        out.append({"outcome": "partial", "when": "部分 required 已有正面证据，缺口逐条披露"})
    failure_like = [c for c in evaluation["contradictions"] if c["name"] in {
        "job_failed_unsuperseded", "action_failed_unsuperseded", "fatal_signal", "study_input_integrity"}] \
        or [g for g in evaluation["gaps"] if g.get("gap") == "check_failed"]
    if failure_like:
        out.append({"outcome": "failed", "when": "有失败证据（作业 / action / 检查命令）"})
    out.append({"outcome": "blocked", "when": "外部原因阻塞，给出 blocker 说明"})
    out.append({"outcome": "cancelled", "when": "计划内停止"})
    return out


# ── ExperimentDeliveryV1 cutover ─────────────────────────────────────────────
# The persisted transaction manifest is the sole C authority.


class _FinishAssemblyError(ValueError):
    def __init__(self, code: str, detail: str, **facts: Any) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.facts = facts

    def as_result(self) -> dict[str, Any]:
        return {"status": "error", "error_code": self.code,
                "error": self.detail, **self.facts}


def _read_manifest(state: Any) -> dict[str, Any] | None:
    """Compatibility read view; transaction code remains the sole manifest owner."""
    return _delivery_transaction.read_manifest(state)


def _project_authority(records: list[dict[str, Any]]) -> dict[str, Any]:
    authority = _run_bootstrap.project_run_authority(records)
    if not isinstance(authority, dict):
        raise _FinishAssemblyError(
            "run_authority_unavailable",
            "bootstrap is ready but its canonical run authority cannot be projected",
        )
    if int(authority.get("schema_version") or 0) != 1:
        raise _FinishAssemblyError(
            "run_authority_invalid", "unsupported or missing run authority schema",
            authority_schema_version=authority.get("schema_version"),
        )
    scope = authority.get("scope")
    scope_status = authority.get("scope_status")
    if scope not in {None, "operation", "scientific"}:
        raise _FinishAssemblyError(
            "run_authority_invalid", f"unsupported authority scope: {scope!r}")
    expected_status = "undecided" if scope is None else "resolved"
    if scope_status != expected_status:
        raise _FinishAssemblyError(
            "run_authority_invalid", "scope and scope_status disagree in run authority",
            scope=scope, scope_status=scope_status,
        )
    return authority


def _run_scope(state: Any, led: _ledger.Ledger | None = None) -> str | None:
    """Read-only compatibility view backed only by the canonical bootstrap A."""
    source = led or _ledger.open_ledger(state)
    authority = _run_bootstrap.project_run_authority(source.records())
    return authority.get("scope") if isinstance(authority, dict) else None


def _formal_input_from_authority(authority: dict[str, Any]) -> dict[str, Any]:
    prereg_status = str(authority.get("prereg_status") or "")
    if prereg_status in {"none", "omitted"}:
        return {"status": "none", "binding": None, "error": None}
    if prereg_status == "bound_valid":
        binding = authority.get("prereg")
        if not isinstance(binding, dict):
            raise _FinishAssemblyError(
                "run_authority_invalid", "bound_valid authority has no exact prereg binding")
        exact_binding = {
            "artifact_id": binding.get("artifact_id"),
            "version": binding.get("version"),
            "content_hash": binding.get("content_hash"),
        }
        return {"status": "valid", "binding": exact_binding, "error": None}
    status = {
        "pending": "pending",
        "invalid": "invalid",
        "legacy_unsupported": "unsupported",
        "mixed_conflict": "conflict",
    }.get(prereg_status)
    if status is None:
        raise _FinishAssemblyError(
            "run_authority_invalid", f"unsupported prereg_status: {prereg_status!r}")
    startup = authority.get("startup_blocker")
    startup = startup if isinstance(startup, dict) else {}
    code = str(startup.get("code") or f"formal_input_{status}").strip()
    reason = str(startup.get("reason") or authority.get("reason")
                 or f"formal input is {status}").strip()
    return {"status": status, "binding": None,
            "error": {"code": code, "reason": reason}}


def _authority_findings(
    authority: dict[str, Any], formal_input: dict[str, Any], scope: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    gaps: list[dict[str, Any]] = []
    contradictions: list[dict[str, Any]] = []
    limitations: list[str] = []
    if scope == "unknown":
        limitations.append(
            "scope remains unknown; completion is evaluated against task evidence, "
            "not an operation/scientific label."
        )
    formal_error = formal_input.get("error")
    if isinstance(formal_error, dict):
        item = {"name": "formal_input_unavailable",
                "status": formal_input.get("status"), "error": formal_error}
        if formal_input.get("status") == "conflict":
            contradictions.append(item)
        else:
            gaps.append(item)
    startup = authority.get("startup_blocker")
    if isinstance(startup, dict) and not isinstance(formal_error, dict):
        item = {"name": "run_authority_blocker", "blocker": dict(startup)}
        if startup.get("code") == "scope_resolution_conflict":
            # A different descriptive label is not a changed task or evidence.
            # Keep the existing interpretation and disclose the disagreement.
            limitations.append(f"scope_resolution_conflict: {startup.get('reason')}")
        elif startup.get("code") == "run_authority_input_changed":
            contradictions.append(item)
        else:
            gaps.append(item)
    return gaps, contradictions, limitations


def _external_job_refs(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for nonce, job in sorted(_ledger.project_jobs(records).items()):
        ref = {"nonce": nonce, "scheduler": job.get("scheduler"),
               "state": job.get("state"), "external_id": job.get("external_id")}
        if isinstance(job.get("terminal"), dict):
            ref["terminal"] = dict(job["terminal"])
        if job.get("unknown_reason") is not None:
            ref["unknown_reason"] = job.get("unknown_reason")
        if job.get("absent_reason") is not None:
            ref["absent_reason"] = job.get("absent_reason")
        refs.append(ref)
    return refs


def _parameter_value_conflict(authority: dict[str, Any], context: dict[str, Any]) -> bool:
    """Only an explicit different value can contradict this exact commitment.

    Omitted witness fields do not prove omitted execution parameters, and an
    unregistered field has no promised value to contradict.  Keep those
    comparison failures as limitations, not as proof of a contradictory value.
    """
    comparison = context.get("parameter_comparison") or {}
    return bool(
        authority.get("prereg_status") == "bound_valid"
        and context.get("prereg_binding") == authority.get("prereg")
        and comparison.get("passed") is False
        and comparison.get("mismatched_parameters")
    )


def _parameter_witness_limitations(action_id: str, comparison: dict[str, Any]) -> list[str]:
    """Preserve incomplete comparisons without inventing actual parameter use."""
    limitations = []
    if missing := comparison.get("missing_expected_parameters"):
        limitations.append(
            f"{action_id}: parameter witness omits preregistered fields {missing}; "
            "actual parameter use for those fields was not verified."
        )
    if extra := comparison.get("unexpected_execution_parameters"):
        limitations.append(
            f"{action_id}: parameter witness includes unregistered fields {extra}; "
            "their actual parameter use and scientific effect were not verified. "
            "Unregistered fields alone do not establish a contradictory value."
        )
    return limitations


def _execution_lineage_findings(
    authority: dict[str, Any], records: list[dict[str, Any]], evaluation: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Read the current deliverables' B witnesses, never a run-wide params cache.

    A match only compares tool arguments with a frozen commitment. Missing
    observation is disclosed, not invented as a match or made a new form the
    model must fill. Other preparation actions do not decide this delivery.
    """
    producer_ids = {aid for check in evaluation.get("checks", []) if check.get("required")
                    for aid in check.get("evidence", {}).get("producers", [])}
    modifier_ids = {aid for check in evaluation.get("checks", []) if check.get("required")
                    for aid in check.get("evidence", {}).get("identity_adjustments", [])}
    contexts = {str(row.get("action_id")): row.get("execution_context")
                for row in records if row.get("kind") == "action_started"}
    intents = {str(row.get("nonce")): row.get("execution_context")
               for row in records if row.get("kind") == "intent"}
    for row in records:
        if row.get("kind") == "job_terminal" and row.get("output_observation"):
            contexts[str(row["output_observation"])] = intents.get(str(row.get("nonce")))
    lineage, gaps, contradictions, limitations = [], [], [], []
    for row in records:
        if row.get("kind") == "job_terminal":
            observation = row.get("output_diff") or {}
            if observation.get("limitation"):
                limitations.append(f"{row.get('nonce')}: {observation['limitation']}")
    has_parameter_contract = authority.get("prereg_status") == "bound_valid"
    expected_binding = authority.get("prereg") if has_parameter_contract else None
    if not producer_ids and (has_parameter_contract or authority.get("scope") == "scientific"):
        limitations.append("No result-producer lineage was recorded for the required checks; actual parameter use was not verified.")
        unresolved = []
        for aid, context in contexts.items():
            if not isinstance(context, dict) or authority.get("prereg_status") != "bound_valid":
                continue
            comparison = context.get("parameter_comparison") or {}
            if context.get("prereg_binding") == authority.get("prereg"):
                limitations.extend(_parameter_witness_limitations(aid, comparison))
            if _parameter_value_conflict(authority, context):
                unresolved.append({"action": aid, "comparison": comparison})
        if unresolved:
            # This is not a claim that all preparation is relevant. There is
            # no B relation establishing relevance or irrelevance here, so a
            # known conflict cannot simply disappear from a success claim.
            gaps.append({"name": "parameter_lineage_unresolved",
                         "candidates": unresolved,
                         "reason": "required checks do not identify the result producer; existing parameter conflicts cannot be resolved by unrelated matches"})
    for aid in sorted(producer_ids | modifier_ids):
        context = contexts.get(aid)
        context = context if isinstance(context, dict) else {}
        binding = context.get("prereg_binding")
        comparison = context.get("parameter_comparison") or {"applicable": False, "passed": None}
        source = context.get("parameter_source", "not_observed")
        relationship = "content_producer" if aid in producer_ids else "identity_modifier"
        if expected_binding and binding and binding != expected_binding:
            reason = "the delivered output's observed lineage is bound to a different preregistration"
            contradictions.append({
                "name": "producer_prereg_binding_conflict", "action": aid,
                "relationship": relationship, "reason": reason,
                "expected_binding": expected_binding, "observed_binding": binding,
            })
            comparison = {"applicable": False, "passed": None, "reason": reason}
        lineage.append({"action_id": aid, "parameter_source": source,
                        "relationship": relationship, "prereg_binding": binding,
                        "parameter_comparison": comparison,
                        "input_verification": context.get("input_verification", {"status": "not_observed"})})
        input_observation = context.get("input_verification") or {}
        if input_observation.get("status") == "structure_checked":
            limitations.append(f"{aid}: selected dataset structure and current artifact identity were inspected; formal dispatch binding, payload hashes and scientific task fitness were not verified.")
        elif (input_observation.get("audit") or {}).get("inspection_kind") == "registered_dataset_current_structure":
            limitations.append(f"{aid}: applicable registered-delivery source/receipt checks and current dataset identity/structure were repeated; package-member content hashes and scientific task fitness were not revalidated.")
        if not has_parameter_contract and authority.get("scope") != "scientific":
            continue
        if source != "tool_argument_witness":
            limitations.append(f"{aid}: no parameter-use witness was observed; output checks do not prove actual parameter use.")
        else:
            limitations.append(f"{aid}: parameters are tool-argument witnesses, not observations of the program's actual parameter use.")
        limitations.extend(_parameter_witness_limitations(aid, comparison))
        if comparison.get("passed") is False and not any(comparison.get(key) for key in (
                "mismatched_parameters", "missing_expected_parameters", "unexpected_execution_parameters")):
            limitations.append(f"{aid}: the recorded parameter claim could not be compared with a complete formal parameter contract.")
        # Only an explicit contradictory claim against this exact A is a
        # contradiction. No comparator, incomplete metadata or absent inputs
        # cannot be upgraded into a supposed observed deviation.
        if _parameter_value_conflict(authority, context):
            contradictions.append({"name": "producer_parameter_claim_conflict", "action": aid,
                                   "source": source, "comparison": comparison,
                                   "relationship": relationship,
                                   "reason": "the delivered output's observed lineage contains a parameter claim inconsistent with the bound preregistration"})
    return lineage, gaps, contradictions, limitations


def _checks_record_an_attempt(evaluation: dict[str, Any]) -> bool:
    """Identify an attempted observation. Method shape cannot prove task success."""
    if (evaluation.get("task_verification") or {}).get("task_literals"):
        return False
    methods = [ob for ob in [*evaluation.get("obligations", []),
                            *(evaluation.get("task_verification") or {}).get("checks", [])]
               if ob.get("kind") not in {"artifact", "task"}
               and (ob.get("required") or ob.get("source") == "model_interpretation")]
    evidence_by_name = {c["name"]: c.get("evidence") or {} for c in evaluation.get("checks", [])}
    return bool(methods) and all(
        ob["kind"] == "check"
        or evidence_by_name.get(ob["id"], {}).get("object_kind") == "existing_input_reference"
        or (ob["kind"] == "glob" and evidence_by_name.get(ob["id"], {}).get("input_references")
            and not evidence_by_name.get(ob["id"], {}).get("unattributed"))
        for ob in methods)


def _execution_status(records: list[dict[str, Any]], evaluation: dict[str, Any] | None = None) -> str:
    attempted_job_events = {
        "submission_attempted", "job_bound", "job_terminal", "job_cancelled",
        "job_reconciled", "job_unknown",
    }
    check_actions = {row.get("action_id") for row in records
                     if row.get("kind") == "action_started" and row.get("tool") == "finish.check"}
    check_only_task = _checks_record_an_attempt(evaluation or {})
    for row in records:
        kind = row.get("kind")
        if kind in attempted_job_events:
            return "attempted"
        # Support writers also perform real work (for example, a requested
        # file or download). The frozen obligations and producer evidence
        # decide whether that work fulfils the task; its tool category does
        # not erase the execution fact.
        if kind == "action_started" and row.get("tool") != "finish.check":
            return "attempted"
        if (check_only_task and kind == "action_settled" and row.get("action_id") in check_actions
                and row.get("executed") is True):
            # A self-test can be the whole task. Count actual check execution,
            # not an admission refusal, an unexecuted intent, or inspection of
            # missing outputs from a task whose actual payload never ran.
            return "attempted"
    return "not_run"


def _effective_blocker(
    outcome: str, blocker: dict[str, Any] | None, authority: dict[str, Any],
) -> dict[str, Any] | None:
    if blocker is not None and not isinstance(blocker, dict):
        raise _FinishAssemblyError("finish_parameters_invalid", "blocker must be an object")
    selected = dict(blocker) if blocker else None
    if outcome == "blocked" and not selected:
        startup = authority.get("startup_blocker")
        if isinstance(startup, dict) and startup:
            selected = {
                "blocker_id": str(startup.get("code") or "run_authority_blocker"),
                "summary": str(startup.get("reason") or authority.get("reason")
                               or "run authority is blocked"),
            }
    if outcome == "blocked" and not selected:
        raise _FinishAssemblyError(
            "finish_parameters_invalid",
            "blocked needs blocker={'blocker_id'|'summary'} describing the external cause",
        )
    if outcome == "success" and selected is not None:
        raise _FinishAssemblyError(
            "finish_parameters_invalid", "success cannot carry a blocker")
    return selected


def _result_status(
    outcome: str, execution_status: str, evaluation: dict[str, Any],
) -> str:
    if outcome == "success":
        return "delivered"
    has_result = int(evaluation.get("required_satisfied") or 0) > 0 or any(
        c.get("assessment_kind") == "delivery_object" and c.get("passed")
        for c in evaluation.get("checks", []))
    if execution_status == "attempted" and has_result:
        return "partial"
    return "unavailable"


def _planned_stop_with_result(state, job, nonce, checks):
    """Use the same confirmed planned stop as operation completion, on its own result."""
    terminal = job.get("terminal") or {}
    if job.get("scheduler") != "local" or terminal.get("derived_state") != "CANCELLED":
        return False
    raw = terminal.get("raw") or {}
    evidence = raw.get("evidence") if isinstance(raw, dict) else None
    if not isinstance(evidence, dict) or evidence.get("source") != "confirmed_local_cancellation":
        return False
    # Settlement accepts both old runtime IDs and scheduler names in
    # external_id. Resolve the job by its confirmed identity in either case.
    identity = evidence.get("identity")
    if (not isinstance(identity, dict) or not identity.get("job_id") or not identity.get("container_runtime_id")
            or identity.get("submission_nonce") != nonce or job.get("runtime_identity_conflict")
            or job.get("external_id") not in (identity["job_id"], identity["container_runtime_id"])
            or job.get("container_runtime_id") not in (None, "", identity["container_runtime_id"])):
        return False
    if not any(c.get("passed") and c.get("required") and c.get("assessment_kind") != "delivery_object"
               and f"job-{nonce}" in c["evidence"].get("producers", []) for c in checks):
        return False
    from . import resource_manager as rm
    try:
        record = rm._external_job_record(state, "local", identity["job_id"], submission_nonce=nonce,
                                         container_runtime_id=identity["container_runtime_id"], current_run_only=True)
        proof = rm.planned_stop_cancellation(state, record) if record else None
    except (rm.SubmissionLedgerError, OSError, ValueError):
        return False
    return bool(proof and all(proof.get(key) and proof[key] == evidence.get(key)
                              for key in ("cancellation_intent_artifact_id", "cancellation_outcome_artifact_id")))


def _account_for_failed_execution(evaluation, records, failures, failed_jobs):
    """One decision before sealing. A different successful action is not a repair."""
    scope = evaluation.get("evidence_scope")
    if not scope or not (failures or failed_jobs):
        return
    attempts = {r["action_id"] for r in records if r.get("kind") == "action_started"
                and r.get("effect_class", "experiment") == "experiment" and r.get("tool") != "finish.check"}
    if not failed_jobs and attempts.isdisjoint(failures):
        return

    # A required file can be an attachment to a separate execution goal.
    # Its presence or format proves that condition, not the failed run.
    # With no prose assignment the frozen conditions are the whole contract.
    task = evaluation["task_verification"]
    if evaluation["required_total"] and not (task.get("source_task") or {}).get("text"):
        return
    separate_execution = any(item.get("output_clause_only") for item in task.get("task_literals", []))
    target = task.get("output_reference")
    failed_attempts = attempts.intersection(failures)
    required_producers = {aid for c in evaluation["checks"] if c.get("required")
                          for aid in c["evidence"].get("producers", [])}
    successful_actions = {r.get("action_id") for r in records if r.get("kind") == "action_settled"
                          and r.get("exit_code") == 0 and r.get("action_id") not in failures}
    for row in evaluation["checks"]:
        if not row.get("passed") or not row.get("applicable", True):
            continue
        evidence = row["evidence"]
        if row.get("required") and evidence.get("executed") is True:
            return
        if separate_execution:
            continue
        # Only remove failures actually belonging to the unselected part
        # of this successful selection. A different job remains unresolved.
        if (not failed_jobs and evidence.get("unselected_failed_producers")
                and failed_attempts.isdisjoint(required_producers)
                and failed_attempts <= set(evidence["unselected_failed_producers"])
                and evidence.get("producers") and set(evidence["producers"]) <= successful_actions
                and not evidence.get("input_references") and not evidence.get("record_references")
                and task_criteria.matches_output_minimum(task.get("source_task"), evidence["min_count"])):
            return
        if row.get("source") == "task_literal":
            return
        identity = evidence.get("identity_now") or {}
        if (target and row.get("assessment_kind") == "delivery_object" and evidence.get("producers")
                and evidence.get("path") == target and identity.get("kind") == "file"):
            return
    if witness := task_criteria.independent_check(task, evaluation["checks"]):
        scope["independent_check"] = witness
        return
    reason = ("only_failed_executions" if not failed_jobs and attempts <= failures.keys()
              else "execution_result_unconfirmed")
    scope["concerns"].insert(0, {"reason": reason, "limits_claim": True})
    scope["claims_unconfirmed"] += 1


def _delivery_and_evaluation(
    state: Any,
    *,
    outcome: str,
    summary: str,
    limitations: list[str],
    next_step: str,
    blocker: dict[str, Any] | None,
    authority: dict[str, Any],
    records: list[dict[str, Any]],
    evaluation: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    scope = str(authority.get("scope") or "unknown")
    scope_status = "undecided" if scope == "unknown" else "resolved"
    formal_input = _formal_input_from_authority(authority)
    authority_gaps, authority_contradictions, authority_limitations = _authority_findings(
        authority, formal_input, scope)
    lineage, lineage_gaps, lineage_contradictions, lineage_limitations = _execution_lineage_findings(
        authority, records, evaluation)
    merged = {
        **evaluation,
        "execution_lineage": lineage,
        "gaps": [*list(evaluation.get("gaps") or []), *authority_gaps, *lineage_gaps],
        "contradictions": [*list(evaluation.get("contradictions") or []),
                           *authority_contradictions, *lineage_contradictions],
    }
    merged["success_supported"] = bool(
        evaluation.get("success_supported")
        and not authority_gaps and not authority_contradictions and not lineage_gaps and not lineage_contradictions)
    # A removed model interpretation is not a frozen requirement. Preserve
    # failed B facts and disclose the missing relevance proof without making
    # an old mistaken C association a new success gate.
    blocked_ids = {row.get("action") for row in merged["contradictions"]}
    unbound_failures = {
        str(row["action_id"]): row.get("exit_code") for row in records
        if row.get("kind") == "action_settled" and row.get("action_id") and row["action_id"] not in blocked_ids
        and (row.get("exit_code") not in (0, None) or row.get("fatal_signals"))
    }
    relevance_limitations = []
    coverage = evaluation.get("evidence_scope") or {}
    if coverage and not (coverage["content_reads"] or coverage["checks_executed"]):
        relevance_limitations.append(
            f"交付对象核实 {coverage['verified_objects']} 项。本次收尾没有核对内容字段或运行验收命令，"
            "不能据此判断内容是否符合任务要求。")
    unresolved = finish_findings.unresolved_claims(evaluation)
    if unresolved:
        summary_counts = ", ".join(f"{key}={count}" for key, count in sorted(unresolved.items()))
        relevance_limitations.append(f"Claim observations: {summary_counts}. See clean_results.evaluation.claim_evidence.")
    advisory_failures = [c for c in evaluation.get("checks", [])
                         if c.get("source") == "model_interpretation" and not c.get("passed")
                         and c.get("applicable", True)]
    method_issues = (evaluation.get("task_verification") or {}).get("issues") or []
    if method_issues:
        notice = finish_findings.verification_notice(finish_findings.verification_counts(evaluation))
        if notice:
            relevance_limitations.append(notice)
    if advisory_failures or method_issues:
        relevance_limitations.append(
            f"Optional model-proposed verification observations include "
            f"{len(advisory_failures)} failed checks and {len(method_issues)} invalid declarations. "
            "Their actual results are retained in clean_results/raw_results; they do not add "
            "frozen task conditions or certify scientific correctness. Do not rewrite correct "
            "research outputs merely to satisfy a checking method.")
    if unbound_failures:
        # Caller sees the sealed limitations, not necessarily the full ledger.
        # Show actual command exits, including when no output was declared.
        examples = ", ".join(
            f"{aid} (exit {code})" if code not in (0, None) else f"{aid} (fatal signal)"
            for aid, code in list(unbound_failures.items())[-5:]
        )
        relevance_limitations.insert(
            0, f"Historical failed actions ({len(unbound_failures)}) include {examples}. "
            "A passing check does not prove these failures unrelated or repaired. "
            "See raw_results for the full execution history.",
        )
    terminal_failures = [
        (nonce, job) for nonce, job in _ledger.project_jobs(records).items()
        if job.get("state") == "terminal"
        and str((job.get("terminal") or {}).get("derived_state") or "").lower() not in _SUCCESS_STATES
    ]
    unresolved_jobs = [(nonce, job) for nonce, job in terminal_failures
                       if not _planned_stop_with_result(state, job, nonce, merged["checks"])]
    _account_for_failed_execution(merged, records, unbound_failures, unresolved_jobs)
    if terminal_failures:
        examples = ", ".join(
            f"{nonce}={job.get('terminal', {}).get('derived_state')}"
            for nonce, job in terminal_failures[:5]
        )
        relevance_limitations.append(
            f"Historical non-success job terminals remain in raw_results and external_job_refs "
            f"({len(terminal_failures)}; examples: {examples}). Task acceptance does not rewrite "
            "their scheduler states or exit facts, establish successful retry, or prove those "
            "failures unrelated or repaired. Current required checks and output provenance "
            "decide the delivered task claim; natural-language coverage remains model interpretation.")
    # The small receipt only displays the first few limitations. Put the
    # specific affected input ahead of the generic failed-job history.
    input_limitations = [item["reason"] for item in merged["contradictions"]
                         if item["name"] == "study_input_integrity"]
    if note := network_note(records):
        relevance_limitations.insert(0, note)
    execution_status = _execution_status(records, evaluation)
    delivery = {
        "schema": _delivery_transaction.DELIVERY_SCHEMA,
        "delivery_id": _delivery_transaction.delivery_id(state),
        "delivery_owner": "finish",
        "scope": scope,
        "scope_status": scope_status,
        "outcome": outcome,
        "execution_status": execution_status,
        "result_status": _result_status(outcome, execution_status, merged),
        "summary": summary,
        "gaps": merged["gaps"],
        "contradictions": merged["contradictions"],
        "formal_input": formal_input,
        "limitations": list(dict.fromkeys([
            *input_limitations, *relevance_limitations, *limitations,
            *authority_limitations, *lineage_limitations,
            *([_task_verification.LIMITATION]
              if (evaluation.get("task_verification") or {}).get("checks") else []),
        ])),
        "external_job_refs": _external_job_refs(records),
        "next_step": next_step.strip() or None,
        "blocker": blocker,
    }
    return delivery, merged


def _json_payload(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True,
                      allow_nan=False, default=str) + "\n"


def _finish_dispatch(state):
    from core import approvals
    operation = approvals.current_operation(state) or {}
    if operation.get("tool") != "finish" or not operation.get("tool_call_id") or not operation.get("dispatch_anchor"):
        return None
    return {"call": operation["tool_call_id"], "anchor": operation["dispatch_anchor"],
            "arguments_sha256": approvals.invocation_arguments_digest(operation["arguments"])}


def _dataset_input_references(lineage: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project dataset selections from content producers, without claiming file reads."""
    references = []
    for action in lineage:
        if action.get("relationship") != "content_producer" or not action.get("action_id"):
            continue
        observation = action.get("input_verification") or {}
        audit = observation.get("audit") or {}
        if observation.get("source") != "tool_entry_preflight" or audit.get("passed") is not True:
            continue
        level = observation.get("status")
        # Ordinary packages are keyed by artifact, registered ones by request.
        # A fallback receipt without a dataset check is not a Data artifact.
        for key, check in (audit.get("package_checks") or {}).items():
            if check.get("passed") is not True:
                continue
            if level == "verified" and audit.get("inspection_kind") == "registered_dataset_current_structure":
                aid = (audit.get("input_package_bindings") or {}).get(key)
                if check.get("spec_id") != key or check.get("dataset_artifact_id") != aid:
                    continue
            elif level == "structure_checked" and audit.get("inspection_kind") == "ordinary_dataset_structure":
                aid = key
                if check.get("artifact_id") != aid:
                    continue
            else:
                continue
            identity = check.get("artifact_identity") or {}
            # read_artifact may omit the lookup key. Reject any conflicting echo.
            if not aid or any(identity[k] != aid for k in ("id", "artifact_id") if k in identity):
                continue
            references.append({
                "action_id": action["action_id"], "dataset_artifact_id": aid,
                **({"spec_id": key} if level == "verified" else {}),
                "verification": level, "version": identity.get("version"),
                "content_hash": identity.get("content_hash"),
            })
    return references


def _triplet_contents(
    state: Any,
    *,
    delivery: dict[str, Any],
    authority: dict[str, Any],
    records: list[dict[str, Any]],
    evaluation: dict[str, Any],
    declared_deliverables: list[dict[str, Any]],
    finish_request: dict[str, Any] | None = None,
) -> dict[str, str]:
    through_seq = max((int(row.get("seq") or 0) for row in records), default=0)
    ledger_pointer = {
        "path": str((_ledger.ledger_dir(state) / "events.jsonl").resolve()),
        "through_seq": through_seq,
    }
    try:
        from .remote_admission import isolation_disclosure
    except ImportError:  # pragma: no cover - standalone node bootstrap
        from tools.remote_admission import isolation_disclosure  # type: ignore
    write_boundary = []
    schedulers = {str(job.get("scheduler") or "local")
                  for job in delivery["external_job_refs"]} or {"local"}
    for scheduler in sorted(schedulers):
        try:
            write_boundary.append(isolation_disclosure(scheduler))
        except Exception as exc:
            write_boundary.append({
                "scheduler": scheduler, "remote_write_isolation": "unknown",
                "enforced": False,
                "notes": [f"isolation disclosure unavailable: {type(exc).__name__}: {exc}"],
            })
    raw = {
        "schema": "ExperimentDeliveryRawV1",
        "delivery": delivery,
        "run_authority": authority,
        "ledger_pointer": ledger_pointer,
        "ledger_records": records,
        "write_boundary": write_boundary,
        "obligations": evaluation.get("obligations") or [],
        "task_verification": evaluation.get("task_verification"),
        "declared_deliverables": declared_deliverables,
        "finish_request": finish_request,
        "finish_dispatch": _finish_dispatch(state),
    }
    clean = {
        "schema": "ExperimentDeliveryCleanV1",
        "delivery": delivery,
        "ledger_pointer": ledger_pointer,
        "write_boundary": write_boundary,
        "evaluation": {
            key: evaluation.get(key) for key in (
                "checks", "gaps", "contradictions", "success_supported",
                "required_total", "required_satisfied",
                "execution_lineage", "evidence_scope",
                "task_verification",
                "comparison_attribution",
            )
        },
        "jobs": _external_job_refs(records),
        "actions": _ledger.project_actions(records),
    }
    references = _dataset_input_references(evaluation.get("execution_lineage") or [])
    if references:
        clean["evaluation"]["dataset_input_references"] = references
    claims = evaluation.get("claim_evidence")
    if claims:
        clean["evaluation"]["claim_evidence"] = claims
    unlocated = [i for i, f in enumerate(declared_deliverables) if not f.get("path")]
    if unlocated:
        clean["evaluation"]["unlocated_declarations"] = unlocated
    report_support.attach(state, raw, clean)
    formal = delivery["formal_input"]
    intro, report_copy = delivery_report.reader_intro(
        state, clean, declared_deliverables,
        support_bodies=raw.get("support_files"),
        authored_limits=(finish_request or {}).get("limitations") or [],
    )
    if report_copy:
        clean["evaluation"]["report_copy"] = report_copy
    log = "\n".join([
        intro,
        *delivery_report.engineering(clean),
        *claim_evidence.render_index(claims, evaluation, actions=clean["actions"]),
        "## 交付标识与核查记录",
        "",
        f"- delivery_id: `{delivery['delivery_id']}`",
        f"- scope: `{delivery['scope']}` ({delivery['scope_status']})",
        f"- outcome: `{delivery['outcome']}`",
        f"- execution_status: `{delivery['execution_status']}`",
        f"- result_status: `{delivery['result_status']}`",
        f"- formal_input_status: `{formal['status']}`",
        f"- ledger_through_seq: `{through_seq}`",
        "",
        "## Formal input and evidence sources",
        "",
        "```json",
        json.dumps(formal, ensure_ascii=False, indent=2, sort_keys=True),
        "```",
        "",
        "Action-scoped parameters, input observations and result-producer comparisons are in raw_results and clean_results.",
        "",
        "## Limitations and next step",
        "",
        *[f"- {item}" for item in delivery["limitations"]],
        "",
        delivery.get("next_step") or "No next step specified.",
        "",
        *_comparison_attribution.render_markdown_section(evaluation.get("comparison_attribution")),
        "## Write boundary disclosure",
        "",
        "```json",
        json.dumps(write_boundary, ensure_ascii=False, indent=2, sort_keys=True),
        "```",
        "",
        "## Gaps and contradictions",
        "",
        "```json",
        json.dumps({"gaps": delivery["gaps"],
                    "contradictions": delivery["contradictions"]},
                   ensure_ascii=False, indent=2, sort_keys=True, default=str),
        "```",
        "",
    ])
    if claims:
        log += "\n## Observed claim evidence\n\n" + _json_payload(claims["items"]) + "\n"
    return {"raw_results": _json_payload(raw),
            "clean_results": _json_payload(clean), "experiment_log": log}


def _adapt_settled_result(
    settled: dict[str, Any], manifest: dict[str, Any], evaluation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = dict(settled)
    sealed = finish_findings.sealed_evaluation(manifest)
    result["evidence_counts"] = finish_findings.evidence_counts(sealed)
    scope = sealed.get("evidence_scope") or {}
    result["verification_concerns"] = len(scope.get("concerns") or [])
    if scope.get("verification_notice"):
        result["verification_notice"] = scope["verification_notice"]
    # Recovery of a past revision has no live state to consult. Decide what
    # to forward from the immutable manifest in both paths.
    result["has_evidence_refs"] = bool(
        sealed.get("report_copy") or sealed.get("support_files") or sealed.get("claim_evidence")
        or result["evidence_counts"] or any(c.get("model_declared") for c in sealed.get("checks") or []))
    if sealed.get("report_copy"):
        result["report_copy"] = sealed["report_copy"]
    delivery = result.get("delivery")
    if isinstance(delivery, dict):
        if delivery.get("outcome") == "partial":
            result["verification_followup"] = finish_findings.verification_followup(sealed)
        result.update({
            "outcome": delivery.get("outcome"),
            "declared_outcome": delivery.get("outcome"),
            "gaps": list(delivery.get("gaps") or []),
            "contradictions": list(delivery.get("contradictions") or []),
        })
    if isinstance(evaluation, dict):
        result["required_satisfied"] = (
            f"{int(evaluation.get('required_satisfied') or 0)}/"
            f"{int(evaluation.get('required_total') or 0)}"
        )
    return result


def _owner_ledger(state: Any) -> tuple[_ledger.Ledger | None, dict[str, Any] | None]:
    try:
        led = _ledger.open_ledger(state, write=True)
    except Exception as exc:
        return None, {"status": "error", "error_code": "ledger_unavailable",
                      "error": f"{type(exc).__name__}: {exc}"}
    if led.read_only:
        return None, {"status": "error", "error_code": "not_run_owner",
                      "error": f"finish requires the run owner: {led.reason}"}
    return led, None


def _accepted_source_objects(clean: dict[str, Any]) -> list[dict[str, Any]]:
    objects: dict[str, dict[str, Any]] = {}

    def accepted(evidence):
        if (not evidence.get("members") and evidence.get("path")
                and evidence.get("producers") and evidence.get("identity_now")):
            objects[evidence["path"]] = evidence
        for member in evidence.get("members", []):
            if member.get("passed"):
                accepted(member)

    for check in clean.get("evaluation", {}).get("checks", []):
        if check.get("passed") and (check.get("required") or "content_verification" in (check.get("evidence") or {})):
            accepted(check.get("evidence") or {})
    return list(objects.values())


def delivery_source_findings(state: Any, persisted: dict[str, Any], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read later B invalidations of the exact generations accepted by this C.

    This does not change historical C integrity. Old C without a usable B
    pointer is unchanged when no related invalidation exists; with a related
    fact its current source cannot be certified by guessing another window.
    """
    facts = [row for row in records if row.get("kind") == "output_identity_invalidated"]
    raw = json.loads(persisted["artifacts"]["raw_results"]["content"])
    clean = json.loads(persisted["artifacts"]["clean_results"]["content"])
    objects = _accepted_source_objects(clean)
    # A durable action's before snapshot can prove the break before finish
    # has emitted the normalized invalidation row. Read the same projection
    # here, or a stat-restored old C could be replayed without evaluation.
    known = {row.get("producer_generation") for row in facts}
    for obj in objects:
        for producer in _producer_rows(records, Path(obj["path"])):
            fact = producer.get("discontinuity")
            if fact and fact["producer_generation"] not in known:
                sequence = fact["witness"].get("observation_seq")
                if type(sequence) is int:
                    facts.append({**fact, "seq": sequence})
                    known.add(fact["producer_generation"])
    pointer = raw.get("ledger_pointer") or {}
    through = pointer.get("through_seq")
    usable = (type(through) is int and through >= 0
              and through in {row.get("seq") for row in records}
              and Path(str(pointer.get("path") or "")).resolve()
              == (_ledger.ledger_dir(state) / "events.jsonl").resolve())
    prefix = [row for row in records if usable and row.get("seq", through + 1) <= through]
    findings = {}
    for obj in objects:
        related = [row for row in facts if row.get("path") == obj["path"]
                   and row.get("producer_action_id") in obj["producers"]
                   and (not usable or row.get("seq", 0) > through)]
        if not related:
            continue
        sources = [row for row in _producer_rows(prefix, Path(obj["path"]))
                   if row["action_id"] in obj["producers"] and not row.get("invalidation")
                   and _identity_matches(row.get("after"), obj["identity_now"])[0]] if usable else []
        generations = {row["generation"] for row in sources}
        for fact in related:
            if generations and fact["producer_generation"] not in generations:
                continue
            findings[fact["producer_generation"]] = {
                "code": "delivery_source_invalidated" if generations else "delivery_source_history_unavailable",
                "path": fact["path"], "producer_action_id": fact["producer_action_id"],
                "producer_generation": fact["producer_generation"], "invalidation_seq": fact["seq"],
            }
    return list(findings.values())


def _delivery_changed(
    state: Any, persisted: dict[str, Any], request: dict[str, Any], records: list[dict[str, Any]],
) -> bool:
    """A replay reads old C; a correction evaluates A/B again.

    Reuse the sealed object observations, not every ledger-tail event and not
    a new provenance source. This is bounded cache validation, not proof of
    arbitrary shell dependencies or continuous filesystem immutability.
    """
    raw = json.loads(persisted["artifacts"]["raw_results"]["content"])
    clean = json.loads(persisted["artifacts"]["clean_results"]["content"])
    dispatch = _finish_dispatch(state)
    if dispatch and raw.get("finish_dispatch") == dispatch:
        return False
    if delivery_source_findings(state, persisted, records):
        return True
    if _delivery_transaction.canonical_digest(raw.get("finish_request")) != _delivery_transaction.canonical_digest(request):
        return True
    if raw.get("run_authority") != _project_authority(records):
        return True
    if persisted["delivery"]["external_job_refs"] != _external_job_refs(records):
        return True
    evaluation = clean.get("evaluation") or {}
    interpreted = evaluation.get("task_verification") or {}
    methods = {row["id"]: row for row in [*(raw.get("obligations") or []),
               *interpreted.get("checks", []), *interpreted.get("task_literals", [])]}
    if interpreted.get("task_literals"):
        taken = set(methods) - {m["id"] for m in interpreted["task_literals"]}
        if task_criteria.bind(task_criteria.assignment(interpreted.get("source_task")), _OutputView(records).by_path,
                              taken, state, records) != interpreted["task_literals"]:
            return True
    seen: set[str] = set()
    content_identities = {}
    for check in evaluation.get("checks", []):
        evidence = check.get("evidence") or {}
        if "content_verification" in evidence:
            method = methods.get(check["name"], {})
            if method.get("content_error"):
                continue
            try:
                path = _content_path(state, method["path"])
            except (KeyError, ValueError, OSError, RuntimeError):
                if evidence.get("identity_now") is not None:
                    return True
                continue
            if evidence.get("path") != str(path) or "identity_now" not in evidence:
                return True
            if path not in content_identities:
                content_identities[path] = content_verification.observe(path)[0]
            if evidence["identity_now"] != content_identities[path]:
                return True
            continue
        if not check.get("required"):
            continue
        value = evidence.get("path")
        if not value or value in seen:
            continue
        seen.add(value)
        path = _obligations.resolve_path(state, value)
        now = _capture.identity(path)
        old = evidence.get("identity_now")
        if evidence.get("object_kind") == "directory":
            snapshot = _capture.snapshot([], [path], include_directories=True)
            if snapshot.get("truncated") or any(
                    row.get("status") != "complete" for row in snapshot.get("root_coverage", [])):
                return True
            entries = snapshot.get("entries") or {}
            parents = {str(Path(item).parent) for item in entries if item != value}
            leaves = {key: identity for key, identity in entries.items()
                      if identity.get("kind") != "dir" or key not in parents}
            members = {row["path"]: row for row in evidence.get("members", [])}
            if set(leaves) != set(members):
                return True
            if any(not _identity_matches(members[key].get("identity_now"), identity)[0]
                   for key, identity in leaves.items()):
                return True
            if not isinstance(old, dict) or old.get("inode") != now.get("inode"):
                return True
        elif isinstance(old, dict):
            if not _identity_matches(old, now)[0]:
                return True
        elif evidence.get("exists") is False:
            if now.get("kind") != "missing":
                return True
        else:
            # An incomplete old observation cannot prove an unchanged object.
            return True
    if not seen:
        through = int((raw.get("ledger_pointer") or {}).get("through_seq") or 0)
        # With no file objects, new actual experiment actions may be the
        # result (self-test, measurement). Pure observations are not revisions.
        return any(row.get("kind") == "action_started"
                   and row.get("effect_class") == "experiment"
                   and int(row.get("seq") or 0) > through for row in records)
    return False


def _child_obligation_effect(delivery: dict[str, Any]) -> tuple[str, str]:
    """封存交付的 (scope, outcome) → 这一趟对父任务目标的效应（#1099）。

    只往保守一侧取：交付不成立的什么也没关掉；scientific 只有 success 才算交出
    关闭科学目标的证据，partial 推进了它但不关；operation 与 scope 未定的 run
    再成功也只是运维/构建子任务——纯构建 child 可以 completed，父的科学目标
    不得被节点侧标完成。
    """
    from core.obligation_effect import (
        CONTRIBUTION_EVIDENCE, CONTRIBUTION_NONE,
        EFFECT_FULL, EFFECT_NONE, EFFECT_OPERATIONAL,
    )

    outcome = str(delivery.get("outcome") or "")
    if outcome not in {"success", "partial"}:
        return EFFECT_NONE, CONTRIBUTION_NONE
    if delivery.get("scope") == "scientific":
        return EFFECT_FULL, (CONTRIBUTION_EVIDENCE if outcome == "success" else CONTRIBUTION_NONE)
    return EFFECT_OPERATIONAL, CONTRIBUTION_NONE


def _record_core_delivery(state: Any, result: dict[str, Any]) -> None:
    """从同一封存 C 派生 Core 的任务结局与 child obligation effect。

    任务是否完成（#1086）与对上游科学目标的贡献（#1099）是不同轴。
    fresh、恢复重放和修订都只读实际封存结果，不认本次请求实参。
    """
    if not isinstance(result, dict) or result.get("status") != "success":
        return
    delivery = result.get("delivery")
    if not isinstance(delivery, dict):
        return
    from core.secrets import redact
    from core.task_outcome import record_task_outcome

    detail = delivery.get("summary", "")
    if note := result.get("verification_notice"):
        detail = f"{redact(note)[:160]}\n交付摘要「{detail}」"
    # A short preview can be truncated or removed by the caller. Preserve
    # evidence concerns via Core's version-bound findings, independently of
    # whether the author recommended another experiment.
    findings = None
    counts = result.get("evidence_counts") or {}
    pending = delivery.get("next_step") and (
        delivery.get("scope") != "operation" or delivery["outcome"] == "partial" or note)
    concerns = result.get("verification_concerns", 0)
    has_details = counts or result.get("report_copy") or concerns
    if (has_details or delivery.get("contradictions") or pending
            or (delivery.get("scope") != "operation" and delivery.get("gaps"))):
        field = "/evaluation" if has_details else "/delivery"
        # Pure field-check failures are explained by the scope itself. Other
        # evidence, such as a disputed claim, also needs the sibling records.
        followup = result.get("verification_followup")
        if (concerns and not result.get("report_copy") and not followup
                and counts.keys() <= {"failed_checks", "unverified"}):
            field = "/evaluation/evidence_scope"
        example = finish_findings.evidence_notice(counts)
        if followup:
            example = "。".join(filter(None, (example, followup)))
        findings = {
            "counts": finish_findings.handoff_counts(delivery, counts, concerns),
            "example": example or delivery.get("summary"),
            "pending": delivery.get("next_step"),
            "artifact_id": (result.get("artifact_ids") or {}).get("clean_results"),
            "field": field,
        }
    # 此投影参与 Core 的完成判定，不能静默漏记。异常时保留已封存 C，
    # 下次 finish 重放即可补记；不改证据、不重跑载荷、不清除其他 blocker。
    record_task_outcome(
        state, delivery["outcome"], detail=detail,
        reported_by="experiment.finish", findings=findings,
    )
    effect, contribution = _child_obligation_effect(delivery)
    try:
        from core.obligation_effect import record_obligation_effect

        record_obligation_effect(
            state, upstream_goal_effect=effect, scientific_contribution=contribution,
            source_receipt={
                "closure_id": result.get("closure_id"),
                "revision": result.get("revision"),
                "delivery_id": delivery.get("delivery_id"),
                "delivery_digest": result.get("delivery_digest"),
                "artifact_identities": result.get("artifact_identities") or {},
                **({"report_copy": result["report_copy"]} if result.get("report_copy") else {}),
                "outcome": delivery.get("outcome"),
                "scope": delivery.get("scope"),
            },
        )
    except Exception:  # 记账失败不能把已经封存的交付弄丢
        pass


async def _finish(
    state: Any,
    outcome: str,
    summary: str,
    deliverables: list[dict[str, Any]] | None = None,
    limitations: list[str] | None = None,
    next_step: str = "",
    blocker: dict[str, Any] | None = None,
    verification: list[dict[str, Any]] | None = None,
    comparisons: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    result = await _seal_finish(
        state, outcome, summary, deliverables=deliverables,
        limitations=limitations, next_step=next_step, blocker=blocker,
        verification=verification, comparisons=comparisons, **kwargs,
    )
    _record_core_delivery(state, result)
    return result


async def _seal_finish(
    state: Any,
    outcome: str,
    summary: str,
    deliverables: list[dict[str, Any]] | None = None,
    limitations: list[str] | None = None,
    next_step: str = "",
    blocker: dict[str, Any] | None = None,
    verification: list[dict[str, Any]] | None = None,
    comparisons: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    # Incomplete transaction recovery owns precedence over new arguments.
    # A sealed C may instead be followed by an independently evaluated revision.
    try:
        persisted = _delivery_transaction.read_manifest(state)
    except _delivery_transaction.DeliveryTransactionError as exc:
        return exc.as_result()
    request = {"outcome": outcome, "summary": summary,
               "deliverables": deliverables or [], "limitations": limitations or [],
               "next_step": next_step, "blocker": blocker, "verification": verification or [],
               **({"comparisons": comparisons} if comparisons is not None else {}),
               **kwargs}
    if persisted is not None:
        led, ledger_error = _owner_ledger(state)
        if ledger_error is not None:
            return ledger_error
        assert led is not None
        try:
            _delivery_transaction.validate_manifest(state, persisted)
            if persisted.get("commit") is None:
                settled = _delivery_transaction.settle_delivery(state, led, None)
                return _adapt_settled_result(settled, persisted)
            _delivery_transaction._sealed(state, led, persisted)
            clean = json.loads(persisted["artifacts"]["clean_results"]["content"])
            records = led.records()
            observations = []
            view = _OutputView(records)
            for obj in _accepted_source_objects(clean):
                path = Path(obj["path"])
                observations.append({"evidence": _source_evidence(records, path, _capture.identity(path), view=view)[1]})
            _record_identity_discontinuities(led, observations)
            if not _delivery_changed(state, persisted, request, led.records()):
                settled = _delivery_transaction.settle_delivery(state, led, None)
                return _adapt_settled_result(settled, persisted)
        except _delivery_transaction.DeliveryTransactionError as exc:
            return exc.as_result()
        except _FinishAssemblyError as exc:
            return exc.as_result()
        except (ValueError, TypeError, KeyError, OSError) as exc:
            return {"status": "error", "error_code": "closure_observation_unavailable",
                    "error": f"Cannot compare the sealed delivery with current facts: {exc}",
                    "owner": "experiment", "closure_id": persisted["closure_id"],
                    "side_effects": "none", "retryable_after_change": True,
                    "next_action": "Restore access to the delivery objects and retry finish; "
                                   "do not rerun the workload. If the persisted delivery is damaged, "
                                   "retain it and ask the runtime owner to repair or take over."}

    # Fresh calls are validated only after recovery has been ruled out.
    if kwargs:
        return {"status": "error", "error_code": "finish_parameters_invalid",
                "error": f"unknown parameters: {sorted(kwargs)}"}
    outcome = str(outcome or "").strip().lower()
    if outcome not in OUTCOMES:
        return {"status": "error", "error_code": "finish_parameters_invalid",
                "error": f"outcome must be one of {OUTCOMES}"}
    if not isinstance(summary, str) or not summary.strip():
        return {"status": "error", "error_code": "finish_parameters_invalid",
                "error": "summary must be a non-empty string"}
    if deliverables is not None and (
            not isinstance(deliverables, list)
            or any(not isinstance(item, dict) for item in deliverables)):
        return {"status": "error", "error_code": "finish_parameters_invalid",
                "error": "deliverables must be an array of objects"}
    if limitations is not None and (
            not isinstance(limitations, list)
            or any(not isinstance(item, str) for item in limitations)):
        return {"status": "error", "error_code": "finish_parameters_invalid",
                "error": "limitations must be an array of strings"}
    if not isinstance(next_step, str):
        return {"status": "error", "error_code": "finish_parameters_invalid",
                "error": "next_step must be a string"}
    phase = _ledger.bootstrap_phase(state)
    if phase != "ready":
        return {"status": "error", "error_code": "bootstrap_incomplete",
                "bootstrap_phase": phase,
                "error": "the v3 run bootstrap has not established canonical A"}
    led, ledger_error = _owner_ledger(state)
    if ledger_error is not None:
        return ledger_error
    assert led is not None

    try:
        previous = clean if persisted is not None else None
        evaluation = await evaluate(state, led, verification, deliverables, previous=previous)
        evaluation["evidence_scope"] = _task_verification.evidence_scope(
            evaluation.get("task_verification") or {"requirements": []}, evaluation.get("checks", []),
            evaluation.get("claim_evidence"), previous)
        records = led.records()
        condition = task_criteria.mpi_condition(evaluation["task_verification"].get("source_task"))
        if finding := mpi_runtime.assess_world(condition, records, evaluation["checks"], evaluation["obligations"]):
            scope = evaluation["evidence_scope"]
            scope["execution_condition"] = finding
            if finding["status"] != "matched":
                scope["concerns"].insert(0, {"reason": "mpi_world_" + finding["status"],
                                             "limits_claim": True, "detail": finding["detail"]})
                scope["claims_unconfirmed"] += 1
        comparison_audit = _comparison_attribution.audit_comparisons(comparisons, records)
        evaluation["comparison_attribution"] = comparison_audit
        authority = _project_authority(records)
        merged_limitations = list(limitations or [])
        if outcome != "success" and finding and finding["status"] != "matched":
            merged_limitations.append(finding["detail"] + "。保留已有结果，核对原作业的进程编号、通信组大小与集合通信。")
        for disclosure in comparison_audit.get("disclosures") or []:
            if disclosure not in merged_limitations:
                merged_limitations.append(disclosure)
        # A submitted report is a snapshot. An outstanding writer can limit
        # its claim, while the runtime keeps custody of the original work.
        pending = [item for item in evaluation["contradictions"]
                   if item["name"] in {"jobs_open", "jobs_unknown", "action_open"}]
        if pending and outcome in {"success", "cancelled"}:
            outcome = "partial"
            merged_limitations.append(
                "交付时仍有执行状态未确认，已有材料按部分结果保存。原操作由运行时继续持有。"
            )
        effective_blocker = _effective_blocker(outcome, blocker, authority)
        delivery, evaluation = _delivery_and_evaluation(
            state, outcome=outcome, summary=summary.strip(),
            limitations=merged_limitations, next_step=next_step,
            blocker=effective_blocker, authority=authority, records=records,
            evaluation=evaluation,
        )
        revision = persisted["revision"] + 1 if persisted is not None else 1
        delivery["delivery_id"] = _delivery_transaction.delivery_id(state, revision)
        if outcome == "success" and not evaluation.get("obligations"):
            return {
                "status": "clarification_required",
                "error_code": "task_acceptance_unavailable",
                "reason": "没有可读取的原任务或正式验收要求；说明缺少的业务输入，不要事后补造成功标准。",
            }
        if outcome == "success" and (
                not evaluation.get("success_supported")
                or delivery.get("execution_status") != "attempted"):
            return {
                "status": "success_unsupported",
                "execution_status": delivery.get("execution_status"),
                "gaps": evaluation["gaps"],
                "contradictions": evaluation["contradictions"],
                "required_satisfied": (
                    f"{evaluation['required_satisfied']}/{evaluation['required_total']}"),
                "reachable_outcomes": _reachable_outcomes(evaluation),
                "failed_actions": _failure_context(records, evaluation),
                "next_action": (
                    "先处理 gaps 中具体文件或检查命令及其输出，以及 contradictions 中的实际冲突。"
                    "核验方法写错可纠正后再次 finish；正式条件不能删除。"
                    "不要为改变来源而重写正确报告，也不要无变化重复 finish 或重跑已通过的计算。"
                    "来源已失效时保留旧文件，回拨时间戳不能恢复来源；仅在任务确有需要且已获授权时生产新结果并核验，"
                    "否则如实交付 partial/failed/blocked，不要求补内部字段。"
                    "只有格式检查不足以证明计算成功；须核对任务要求的阶段状态和实际结果。"
                    "无法补齐时按真实完成程度交付 partial/failed/blocked。"
                ),
            }
        # Preserve formal failures above. A claim lacking its own support
        # can still be delivered once, with the actual evidence and open work.
        coverage = evaluation.get("evidence_scope") or {}
        if coverage.get("claims_unconfirmed"):
            evaluation["success_supported"] = False
        if outcome == "success" and coverage.get("claims_unconfirmed"):
            issue = next(row for row in coverage["concerns"] if row["limits_claim"])
            if "requirement_index" in issue:
                label = evaluation["task_verification"]["requirements"][issue["requirement_index"]]["requirement"]
            elif "skipped_group_index" in issue:
                label = f"核验组 verification[{issue['skipped_group_index']}] 的独立内容核对"
            elif issue.get("target"):
                label = f"原任务中的 {issue['target']} {issue.get('field', '')}，核对目标、内容与原标准"
            elif issue["reason"] == "prior_field_mismatch":
                label = "同一产物在先前修订中读到不符字段，尚未复核"
            elif issue["reason"] == "execution_result_unconfirmed":
                label = "有执行未成功，其他动作的结果不能确认原任务已经完成"
            else:
                label = "仅记录到未成功的执行，未确认任务所需结果"
            detail = issue.get("detail")
            delivery.update(
                outcome="partial",
                result_status=_result_status("partial", delivery["execution_status"], evaluation),
                summary=(f"{detail}。已保留本轮结果。请核对原作业日志与实际进程组，勿将资源申请量当成实测值。"
                         if detail else f"已保存本轮结果，仍有 {coverage['claims_unconfirmed']} 项主张未证实。"
                         f"请复核 {label[:180]}（{issue['reason']}）。"),
                limitations=[*delivery["limitations"],
                             "核对 clean_results 中的 evidence_scope 和对应检查，区分方法错误与实际不符。"
                             "先复用原件，不自动重跑。"],
            )
        elif outcome == "success" and coverage:
            caution = ""
            methods = evaluation["task_verification"]
            if methods.get("issues") or any(c["reason"] != "model_comparison_revised" for c in coverage["concerns"]):
                caution = "有未通过或无法确认的核验项，不可据此宣称相应检查通过。"
            elif coverage["concerns"]:
                caution = "本次修订了模型提出的比较条件。请区分原任务要求与修订后的核验结果。"
            elif coverage.get("model_only_matches"):
                caution = (f"有 {coverage['model_only_matches']} 个字段仅与模型自拟的期望值相符，"
                           "未独立确认这些期望值符合原要求。")
            elif not coverage["content_reads"]:
                # Plain builds retain the identity limitation in the sealed
                # report. They need no new check or follow-up just for that.
                plain_build = (authority.get("category") == "toolchain_build" and coverage["verified_objects"]
                               and evaluation["required_total"] and not methods["checks"] and not delivery["next_step"])
                if coverage["checks_executed"]:
                    if coverage["verified_objects"] or any(c["kind"] == "file" for c in methods["checks"]):
                        caution = "已运行检查命令，仅凭退出状态无法确认读取了哪一版文件或核对了哪些内容。"
                elif not plain_build:
                    caution = "本次收尾未检查具体内容，不能把运行或文件身份核对当成内容验收。"
            if caution:
                # Preserve the author's next action on both first delivery and replay.
                coverage["verification_notice"] = caution
        contents = _triplet_contents(
            state, delivery=delivery, authority=authority, records=records,
            evaluation=evaluation, declared_deliverables=list(deliverables or []),
            finish_request=request,
        )
        proposed = _delivery_transaction.build_manifest(
            state, delivery=delivery, contents=contents, previous=persisted)
        settled = _delivery_transaction.settle_delivery(state, led, proposed, previous=persisted)
        return _adapt_settled_result(settled, proposed, evaluation)
    except _FinishAssemblyError as exc:
        return exc.as_result()
    except _delivery_transaction.DeliveryTransactionError as exc:
        return exc.as_result()


def _sealed_clean_report(
    state: Any, result: dict[str, Any], clean_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Authenticate one report revision, not the external files it describes."""
    ref = (result.get("artifact_identities") or {}).get("clean_results")
    if not ref or not ref.get("content_hash"):
        return None, "report_identity_unavailable"
    version = ref.get("version")
    if (ref.get("id") != clean_id or type(version) is not int or version < 1
            or version != result.get("revision")
            or result.get("closure_id") != _delivery_transaction.delivery_id(state, version)):
        return None, "report_identity_mismatch"
    record = state.artifact_version(clean_id, version)
    if not record or not record.get("content"):
        # Core retains the ledger hash even when historical bytes are gone.
        return None, "report_unavailable"
    metadata = record.get("metadata") or {}
    if (record.get("version") != version or record.get("type") != "clean_results"
            or record.get("name") != _delivery_transaction.deterministic_names(state)["clean_results"]
            or record.get("produced_by_node_type") != "experiment"
            or record.get("produced_by_run_id") != str(state.run_id)
            or not metadata.get("frozen") or metadata.get("delivery_id") != result["closure_id"]
            or metadata.get("frozen_at") != ref.get("frozen_at")
            or metadata.get("envelope_sha256") != result.get("delivery_digest")):
        return None, "report_identity_mismatch"
    if (record.get("content_hash") != ref["content_hash"]
            or _delivery_transaction.content_digest(record["content"]) != ref["content_hash"]):
        return None, "report_hash_mismatch"
    report = json.loads(record["content"])
    if (report.get("delivery") != result["delivery"]
            or _delivery_transaction.canonical_digest(report["delivery"]) != result["delivery_digest"]):
        return None, "report_identity_mismatch"
    return report, None


def _current_claim_visibility(state: Any, result: dict, claims: dict) -> dict:
    """Core reads current log heads, while raw IDs may span many revisions."""
    from core.prereg_commitments import declared_measurements, declared_discharges

    log = result["artifact_identities"]["experiment_log"]
    head = state.artifact_head(log["id"])
    if (not head or not head.frozen or head.version != result["revision"]
            or head.sha256 != log["content_hash"]):
        return {"core_visibility": "not_assessed"}
    raw_id = result["artifact_ids"]["raw_results"]
    conflicts = []
    visible = {}
    for field, read in (("measured_metrics", declared_measurements), ("closure_discharges", declared_discharges)):
        expected = claims.get(field, {})
        actual = read(state) if expected else {}
        differing = [key for key, entry in expected.items()
                     if actual.get(key) != {**entry, "raw_results_artifact_id": raw_id}]
        visible[field] = len(expected) - len(differing)
        conflicts.extend(differing)
    return {
        "measurements_visible_in_core": visible["measured_metrics"],
        "discharges_visible_in_core": visible["closure_discharges"],
        "missing_or_different_in_core": conflicts[:10],
    }


def _model_finish_receipt(result: dict[str, Any], *, state: Any | None = None) -> dict[str, Any]:
    """Return a bounded receipt for the actual sealed C, not the latest request."""
    delivery = result.get("delivery")
    if result.get("status") != "success" or not isinstance(delivery, dict):
        return finish_findings.failure_receipt(state, result)
    summary = str(delivery.get("summary") or "")
    limitations = [str(item) for item in (delivery.get("limitations") or [])]
    next_step = str(delivery.get("next_step") or "")
    blocker = delivery.get("blocker")
    blocker_summary = str(blocker.get("summary") or "") if isinstance(blocker, dict) else ""
    details_truncated = (
        len(summary) > 500 or len(next_step) > 300
        or len(blocker_summary) > 250 or len(limitations) > 4
        or any(len(item) > 220 for item in limitations[:4])
    )
    receipt = {
        "status": "success",
        "outcome": delivery.get("outcome"),
        "closure_id": result.get("closure_id"),
        "revision": result.get("revision"),
        "reused_manifest": bool(result.get("reused_manifest")),
        "delivery_digest": result.get("delivery_digest"),
        "artifact_ids": result.get("artifact_ids"),
        "finish_seq": result.get("finish_seq"),
        "gap_count": len(delivery.get("gaps") or []),
        "contradiction_count": len(delivery.get("contradictions") or []),
        "limitation_count": len(limitations),
        "sealed_summary": summary[:500],
        "sealed_limitations": [item[:220] for item in limitations[:4]],
        "sealed_next_step": next_step[:300],
        "sealed_blocker_summary": blocker_summary[:250],
        "details_truncated": details_truncated,
        "next_action": (
            "交付已冻结，本次调用结束，框架向调用方返回实际封存的结果。"
            "完整证据保存在 artifact_ids 所列记录中。"
        ),
    }
    if result.get("required_satisfied") is not None:
        receipt["required_satisfied"] = result["required_satisfied"]
    if result.get("evidence_counts"):
        receipt["evidence_counts"] = result["evidence_counts"]
    if result.get("report_copy"):
        receipt["report_copy"] = result["report_copy"]
    if result.get("has_evidence_refs"):
        receipt["artifact_identities"] = result["artifact_identities"]
        receipt["next_action"] += "复核时按 artifact_identities 指定的版本和哈希读取。"
    receipt["next_action"] += result.get("verification_followup", "")
    clean_id = (result.get('artifact_ids') or {}).get('clean_results')
    if state is not None and clean_id:
        try:
            clean, reason = _sealed_clean_report(state, result, clean_id)
            if clean is None:
                receipt["verification_observations"] = {
                    "status": "unavailable", "reason": reason, "blocking": False,
                    "details_artifact": clean_id,
                }
                return receipt
            ref = result["artifact_identities"]["clean_results"]
            evaluation = clean.get('evaluation') or {}
            references = evaluation.get("dataset_input_references")
            if references:
                receipt["dataset_inputs"] = {
                    "count": len(references), "examples": references[:2],
                    "details_artifact": clean_id, "details_version": ref["version"],
                    "details_sha256": ref["content_hash"],
                }
            methods = evaluation.get('task_verification') or {}
            names = {c['id'] for c in methods.get('checks', [])}
            receipt['verification_observations'] = {
                **finish_findings.verification_counts(evaluation),
                'not_passed': sum(c.get('name') in names and not c.get('passed') and c.get('applicable', True)
                                  for c in evaluation.get('checks', [])),
                'invalid_methods': len(methods.get('issues') or []),
                'semantic_coverage': methods.get('semantic_coverage', 'not_assessed'),
                'blocking': False,
                'details_artifact': clean_id,
                'details_version': ref['version'],
                'details_sha256': ref['content_hash'],
            }
            if coverage := evaluation.get("evidence_scope"):
                receipt["evidence_scope"] = {
                    **{key: value for key, value in coverage.items() if key != "field_disputes"},
                    "concerns": coverage["concerns"][:3], "concern_count": len(coverage["concerns"]),
                }
            if methods.get("issues"):
                receipt["verification_observations"]["first_issue"] = str(redact(methods["issues"][0]))[:400]
            claims = evaluation.get("claim_evidence")
            if claims:
                receipt["claim_observations"] = {
                    "counts": dict(Counter(row["status"] for row in claims["items"])),
                    "unassessed_commitments": len(claims.get("unassessed_commitments", [])),
                    "details_artifact": clean_id,
                }
                try:
                    receipt["claim_observations"].update(_current_claim_visibility(state, result, claims))
                except (AttributeError, KeyError, TypeError, ValueError, OSError):
                    receipt["claim_observations"]["core_visibility"] = "not_assessed"
        except (AttributeError, KeyError, TypeError, ValueError, OSError,
                _delivery_transaction.DeliveryTransactionError):
            # This optional projection cannot undo an already sealed delivery.
            receipt['verification_observations'] = {
                'status': 'unavailable', 'blocking': False, 'details_artifact': clean_id,
                'reason': 'report_unavailable',
            }
    return receipt


async def _finish_for_model(
    state: Any,
    outcome: str,
    summary: str,
    deliverables: list[dict[str, Any]] | None = None,
    limitations: list[str] | None = None,
    next_step: str = "",
    blocker: dict[str, Any] | None = None,
    verification: list[dict[str, Any]] | None = None,
    comparisons: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    result = await _finish(
        state, outcome, summary, deliverables=deliverables,
        limitations=limitations, next_step=next_step, blocker=blocker,
        verification=verification, comparisons=comparisons, **kwargs,
    )
    return _model_finish_receipt(result, state=state)

def _recover_finish(arguments, *, state=None, tool_call_id=None):
    """A worker may have sealed this dispatch before its tool response reached Core."""
    from core.approvals import invocation_arguments_digest
    anchor = getattr(state, "_tool_dispatches", {}).get(tool_call_id)
    if not anchor:
        return None
    expected = {"call": tool_call_id, "anchor": anchor,
                "arguments_sha256": invocation_arguments_digest(arguments)}
    manifest = _delivery_transaction.read_manifest(state)
    current = manifest
    while manifest:
        _delivery_transaction.validate_manifest(state, manifest)
        raw = json.loads(manifest["artifacts"]["raw_results"]["content"])
        if raw.get("finish_dispatch") == expected:
            led, error = _owner_ledger(state)
            if error:
                return None
            if manifest is not current:
                frozen = {k: spec["frozen"] for k, spec in manifest["artifacts"].items()}
                settled = _delivery_transaction.committed_receipt(led, manifest, frozen)
            elif manifest.get("commit"):
                settled = _delivery_transaction._sealed(state, led, manifest)
            else:
                settled = _delivery_transaction.settle_delivery(state, led, None)
            result = _adapt_settled_result(settled, manifest)
            if manifest is current:
                _record_core_delivery(state, result)
            return {"result": _model_finish_receipt(result, state=state)}
        manifest = _delivery_transaction._previous_manifest(state, manifest)
    return None


register_tool(
    ToolDefinition(
        name="finish",
        interrupted_recovery=_recover_finish,
        description=(
            "交回本次实验报告。运行时继续持有尚未结束的作业，无须重发。给出 outcome（success / partial / failed / blocked / cancelled）、一段如实的摘要、"
            "实际交付了什么（可选）、限制（可选）。三件套自动生成并冻结，不逐个 save_artifact / freeze_artifact。"
            "框架核对交付对象身份、来源（本次产物或已知输入参考）、"
            "明确的任务条件、作业是否都已终态；success 站不住时一次告诉你缺口和可达的诚实 outcome。"
            "verification 是可选观察，省略、方法出错或未通过均不成为新增完成门槛；结果仍如实保存。"
            "已有证据足够时直接交付。存在性检查只支持文件存在的主张。"
            "核验命令只能读取任务文件；临时报告可写入 $TMPDIR（唯一可写 scratch），"
            "不要在核验时覆写输入、源码或交付物。"
            "失败命令与任务失败分别判断：保留原退出码，核对适用的计算状态与结果；报告格式通过不能替代计算验收。"
            "诚实的非 success 收尾永远可达。"
            "已有交付后纠正文件或交付说明，仍用 finish；保留旧版本并重新核验，不重跑实验载荷。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": list(OUTCOMES)},
                "summary": {
                    "type": "string", "minLength": 1,
                    "description": (
                        "这段摘要会直接交回。用读者的语言先说本次问题、实际结果和关键局限。"
                        "给出关键证据位置，说明核实到哪一步。返修后仍概括当前结果，不只列修改记录。"
                        "完整报告按原问题交代实际对照、分母、反例与证据，让下游能独立分析和写作。"
                        "已写长报告时在摘要点出原件和关键限制，可在 deliverables 中随附正文，无需重抄。"
                    ),
                },
                "verification": _task_verification.SCHEMA,
                "comparisons": _comparison_attribution.SCHEMA,
                "deliverables": {"type": "array",
                    "description": "列出本轮生成的交付物。上游数据文件及制备清单在 summary 说明来源，"
                                   "无需再列入此处。已选数据包按产出动作自动引用，不能替代要求的输出。",
                    "items": {"type": "object", "properties": {
                    "path": {"type": "string"}, "obligation_id": {"type": "string"},
                    "note": {"type": "string", "description": "注明对应问题、用途、原表字段或复现入口。"},
                    "preserve_source": {"type": "boolean", "description": (
                        "对支撑结论且可能被后续修订覆盖的本轮可分享表格、脚本或配置设为 true。"
                        "沿用可核实版本，或按原字节保存 UTF-8 文本到同版 raw_results，合计至多 1 MiB。"
                        "收录状态和未保存原因见 clean_results.evaluation.support_files。")},
                    "include_in_log": {"type": "boolean", "description": (
                        "可选。只给一份本轮生成、可对外分享的 UTF-8 .md 报告设为 true。"
                        "身份核对通过且在 1 MiB 内时，将完整正文纳入实验日志。否则注明未收录原因，"
                        "保留原件定位，无需剪短或重写。关键数据表和脚本可另用 preserve_source。")}},
                    "additionalProperties": False}},
                "limitations": {"type": "array", "items": {"type": "string"}},
                "next_step": {"type": "string", "description": "可选。若 summary 中的观察值得追查，给出能改变判断的最小检验，即使本次任务已成功。"},
                "blocker": {"type": "object", "properties": {"blocker_id": {"type": "string"},
                                                              "summary": {"type": "string"}},
                            "additionalProperties": False},
            },
            "required": ["outcome", "summary"],
            "additionalProperties": False,
        },
        allowed_node_types=["experiment"], risk_level="low",
    ),
    _finish_for_model,
)
