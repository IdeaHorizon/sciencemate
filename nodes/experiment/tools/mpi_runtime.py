"""Diagnose observed MPI failures without launching or resubmitting a job."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
from typing import Any


_UCX_RE = re.compile(
    r"\b(?:ucx|ucp_|uct_|ucs_|failed to receive ucx worker address|"
    r"destination is unreachable)\b", re.IGNORECASE)
_HCOLL_RE = re.compile(r"\b(?:hcoll|coll_hcoll)\b", re.IGNORECASE)
_OPENMPI_RE = re.compile(r"\b(?:open mpi|openrte|ompi_|orted|prterun)\b", re.IGNORECASE)
_LAUNCHER_RE = re.compile(r"(?<![\w.-])(mpirun|mpiexec)(?![\w.-])")
_MCA_PML_RE = re.compile(r"(?:--mca\s+pml\s+\S+|OMPI_MCA_pml=\S+)")
_MCA_BTL_RE = re.compile(r"(?:--mca\s+btl\s+\S+|OMPI_MCA_btl=\S+)")
_MCA_HCOLL_RE = re.compile(r"(?:--mca\s+coll_hcoll_enable\s+\S+|OMPI_MCA_coll_hcoll_enable=\S+)")

_TCP_NO_HCOLL_ARGS = "--mca pml ob1 --mca btl tcp,self --mca coll_hcoll_enable 0"

# Accept rank/size pairs on the same line. PMI_RANK and unrelated counters
# (iteration, mesh size, etc.) do not establish an MPI world.
_WORLD_RE = re.compile(
    r'\brank"?[ \t:=]+(\d+)[ \t,/:]+(?:of[ \t]+|"?(?:world_)?size"?[ \t:=]+)(\d+)\b',
    re.IGNORECASE,
)

# Narrow, line-oriented application evidence. The loose rank/size matcher
# above is diagnostic only (a rank can also belong to a subgroup).
_ROW = re.compile(rb"MPI_CHECK rank=([0-9]{1,9}) size=([0-9]{1,9}) allreduce=([0-9]{1,9})(?:[ \t].*)?")


def world_observation(stdout: bytes) -> dict[str, Any]:
    """One bounded payload stream. Never join rank fragments across launches."""
    if len(stdout) > 1024 * 1024 or b"MPI_CHECK" not in stdout:
        return {}
    digest = hashlib.sha256(stdout).hexdigest()
    rows = [line.strip() for line in stdout.splitlines() if b"MPI_CHECK" in line]
    samples = [tuple(map(int, match.groups())) for line in rows if (match := _ROW.fullmatch(line))]
    fact = {"stdout_sha256": digest, "row_count": len(rows)}
    if b"MPI probe:" in stdout or b"Launcher exit:" in stdout:
        return {**fact, "status": "probe_only"}
    if len(samples) != len(rows) or stdout.count(b"MPI_CHECK") != len(rows):
        return {**fact, "status": "incomplete"}
    if len(rows) > 1 and all(row == (0, 1, 1) for row in samples):
        return {**fact, "status": "singleton_reports"}
    size = len(rows)
    if (any(n != size or total != size or rank >= size for rank, n, total in samples)
            or len({rank for rank, _, _ in samples}) != size):
        return {**fact, "status": "inconsistent"}
    return {**fact, "status": "observed", "world_size": size, "allreduce": size}


def job_world(record, observation):
    """Read only fresh local scheduler stdout from this terminal capture."""
    path = record.get("stdout_path")
    resources = record.get("requested_resources") or {}
    if resources.get("mpi_ranks", 1) in (None, 1) and "mpi" not in str(record.get("command")).lower():
        return {}
    if (record.get("scheduler") != "local" or not path or record.get("slurm_target")
            or not Path(path).is_absolute() or observation.get("overlapping_actions")):
        return {}
    pair = (observation.get("identities") or {}).get(str(path)) or {}
    before, after = pair.get("before"), pair.get("after") or {}
    fresh = (path in observation.get("created", []) or
             (path in observation.get("modified", []) and (before or {}).get("size") == 0))
    if not fresh or not after.get("sha256") or not after.get("size"):
        return {}
    from .content_verification import observe
    try:
        current, payload = observe(Path(path))
    except (OSError, ValueError):
        return {}
    if payload is None or current != after:
        return {}
    return world_observation(payload)


def rank_notice(fact, requested):
    """A resource request is useful context, never a task acceptance condition."""
    size = fact.get("world_size")
    if type(requested) is int and size and size != requested:
        return (f"申请了 {requested} 个 MPI 进程，作业报告的通信组为 {size} 个。"
                "核对原题规定的是实际规模还是资源上限，勿将申请量作为实测值。")


def _formal_sizes(checks, methods, owner):
    """Reuse a verified original output field. A proposed assertion is not a measurement."""
    sizes = set()
    fields = {"/world_size", "/mpi_world_size", "/MPI_COMM_WORLD/size"}
    by_name = {m["id"]: m for m in methods if m.get("required") and m.get("kind") == "file"}
    for check in checks:
        evidence = check["evidence"]
        method = by_name.get(check.get("name"))
        if (not method or not check.get("passed") or not check.get("required")
                or evidence.get("producers") != [owner]):
            continue
        observed = evidence.get("content_verification") or {}
        if observed.get("json_pointer") in fields and type(observed.get("json_value")) is int:
            sizes.add(observed["json_value"])
        for field in fields.intersection(observed.get("matched_pointers", [])):
            value = method["json_equals"][field]
            if type(value) is int:
                sizes.add(value)
    return sizes


def assess_world(condition, records, checks=(), methods=()):
    """Match an original directive to one payload, not to a successful probe or retry by order."""
    if not condition:
        return None
    candidates = {}
    requested = {row.get("nonce") for row in records if row.get("kind") == "intent"
                 and (row.get("requested_resources") or {}).get("mpi_ranks") not in (None, 1)}
    actions = {row.get("action_id") for row in records if row.get("kind") == "action_started"
               and row.get("effect_class") == "experiment" and row.get("tool") != "finish.check"}
    for row in records:
        world = row.get("mpi_world") or {}
        if world.get("status") == "probe_only":
            continue
        if row.get("kind") == "job_terminal" and (world or row.get("nonce") in requested):
            if row.get("derived_state") != "COMPLETED":
                continue
            owner = row.get("output_observation")
        elif (row.get("kind") == "action_settled" and row.get("state", "settled") == "settled"
              and world and row.get("action_id") in actions):
            owner = row["action_id"]
        else:
            continue
        if owner and row.get("exit_code") == 0:
            candidates[owner] = world
    # Only a frozen deliverable can disambiguate multiple attempts. A model
    # cannot select a favourable run by adding or dropping an optional check.
    def producers(declared):
        return {p for check in checks if check.get("required") and check.get("passed")
                and (check.get("assessment_kind") == "delivery_object") == declared
                for p in check["evidence"].get("producers", [])}

    formal = producers(False)
    selected = formal if formal else candidates.keys()
    # A declared object can contradict a proposed binding, but cannot
    # establish which of several otherwise ambiguous attempts to accept.
    if not selected <= candidates.keys() or producers(True) - selected:
        selected = set()
    fact = {**condition, "status": "unverified", "candidates": len(selected)}
    if len(selected) == 1:
        owner = next(iter(selected))
        world = candidates[owner]
        fact.update(producer=owner, observation=world.get("status", "missing"))
        sizes = _formal_sizes(checks, methods, owner) if methods else set()
        if world.get("status") == "observed":
            sizes.add(world["world_size"])
        if len(sizes) > 1:
            fact["observation"] = "conflicting_reports"
        elif sizes and min(sizes) > 0 and fact["observation"] in {"observed", "missing"}:
            actual, expected = sizes.pop(), condition["value"]
            if fact["observation"] == "missing":
                fact["observation"] = "formal_output"
            passed = {"==": actual == expected, ">=": actual >= expected,
                      "<=": actual <= expected}[condition["operator"]]
            fact.update(actual=actual, status="matched" if passed else "mismatch")
    finding = (f"实际通信组为 {fact['actual']} 个进程" if "actual" in fact else
               "反复报告单进程，未证实并行通信" if fact.get("observation") == "singleton_reports" else
               "无法从同一次应用执行核实通信组规模")
    fact["detail"] = f"原要求为「{condition['clause']}」，{finding}"
    return fact


def singleton_diagnosis(text: str, requested_ranks: int) -> dict[str, Any] | None:
    """Repeated singleton reports are a warning, never a scheduler verdict."""
    if type(requested_ranks) is not int or requested_ranks < 2 or "rank" not in text.lower():
        return None
    evidence = []
    for match in _WORLD_RE.finditer(text):
        if match.groups() != ("0", "1"):
            # Mixed logs may contain a successful retry or a subcommunicator.
            return None
        if len(evidence) < 2:
            evidence.append(match.group())
    if len(evidence) < 2:
        return None
    return {
        "kind": "mpi_singleton_worlds",
        "status": "check_launcher",
        "requested_ranks": requested_ranks,
        "evidence": evidence,
        "reason": (
            "多进程任务反复报告 rank 0 / size 1，未证实并行通信。"
            "先排除重复日志或子通信组，再核对实际加载的 MPI 库与启动器的 PMI/PMIx 接口。"
        ),
        "next_action": (
            "核实原作业已结束。缺少通信证据时用 hpc-build 的 validation/mpi_probe.py "
            "在原环境验证，按授权仅更换一次兼容启动器。验证后用同一应用和输入复验。"
        ),
    }


def _evidence(text: str, limit: int = 3) -> list[str]:
    matches = []
    for line in text.splitlines():
        if _UCX_RE.search(line) or _HCOLL_RE.search(line):
            matches.append(line.strip()[:240])
        if len(matches) >= limit:
            break
    return matches


def mpi_runtime_remediation(command: str, log_text: str) -> dict[str, Any] | None:
    """Return one safe retry recipe for a confirmed Open MPI UCX/HCOLL failure.

    The fallback deliberately applies only when both the log and command make
    the diagnosis specific enough. It does not overwrite caller-provided MCA
    settings and it never produces a second recipe after the fallback is in
    the command already.
    """
    text = str(log_text or "")
    command = str(command or "")
    has_ucx = bool(_UCX_RE.search(text))
    has_hcoll = bool(_HCOLL_RE.search(text))
    if not (has_ucx or has_hcoll):
        return None
    launcher = _LAUNCHER_RE.search(command)
    openmpi_evidence = bool(_OPENMPI_RE.search(text)) or has_hcoll
    if not launcher or not openmpi_evidence:
        return {
            "kind": "openmpi_ucx_hcoll_runtime_failure",
            "confidence": "high" if openmpi_evidence else "medium",
            "evidence": _evidence(text),
            "status": "manual_retry_required",
            "reason": (
                "日志命中 UCX/HCOLL，但原作业命令没有可安全改写的 mpirun/mpiexec "
                "launcher；请先确认实际 MPI launcher 与模块环境。"
            ),
        }
    if (_MCA_PML_RE.search(command) or _MCA_BTL_RE.search(command)
            or _MCA_HCOLL_RE.search(command)):
        return {
            "kind": "openmpi_ucx_hcoll_runtime_failure",
            "confidence": "high",
            "evidence": _evidence(text),
            "status": "already_configured_or_conflicting",
            "reason": (
                "作业命令已显式设置 Open MPI MCA 参数；框架不会覆盖它们。"
                "请比较现有参数与节点/集群管理员建议。"
            ),
        }
    retry_command = (
        command[:launcher.end()] + " " + _TCP_NO_HCOLL_ARGS + command[launcher.end():])
    return {
        "kind": "openmpi_ucx_hcoll_runtime_failure",
        "confidence": "high",
        "evidence": _evidence(text),
        "status": "retry_recipe_ready",
        "retry_limit": 1,
        "retry_command": retry_command,
        "added_launcher_args": _TCP_NO_HCOLL_ARGS,
        "reason": (
            "UCX/HCOLL 初始化或通信失败：本次仅切换到 Open MPI 的 ob1 + tcp,self "
            "并禁用 HCOLL，避免 UCX/HCOLL 通信栈；不改变科学输入、MPI ranks 或线程布局。"
        ),
        "submission_policy": (
            "这是新的真实作业提交，必须使用新的 output_paths，并经 submit_job 的人工确认；"
            "框架不会自动重投。"
        ),
    }
