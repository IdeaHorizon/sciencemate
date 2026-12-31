"""Agent-facing Project Resources and managed SSH operations."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from functools import partial
from time import time
from typing import Any

from core.remote_resources import (
    ACTIVE_STATES,
    TERMINAL_STATES,
    call,
    matches_submission,
    submission_id,
)
from core.research_isolation import active, held_names
from core.tool_registry import ToolDefinition, register_tool


async def resource(state, action: str, **params: Any):
    if params.get("password"):
        from core.secrets import register_secret

        register_secret(params["password"])
    if action == "probe" and not params.get("resource_id"):
        return dict(status="error", error="probe requires resource_id")
    if action == "connect" and not params.get("host"):
        return dict(status="error", error="connect requires host")
    return await call(state, action, **params)


def _exec_key(state, tool_call_id, anchor):
    # A provider can reuse a call ID. Only its host-recorded dispatch anchor
    # distinguishes two otherwise identical commands in the same run.
    if not tool_call_id or not anchor:
        return None
    identity = ("remote_exec", state.project_id, state.run_id, tool_call_id, anchor)
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _uncertain(result):
    return (
        result.get("retryable") is True
        or result.get("status") == "unknown"
        or result.get("outcome") == "unknown"
        or result.get("state") in ("unknown", "lost")
    )


def _unconfirmed(resource_id):
    return dict(
        status="unknown", outcome="unknown", execution_outcome="unconfirmed",
        error_code="unconfirmed_tool_outcome", do_not_resubmit=True, safe_to_retry=False,
        resource_id=resource_id,
        error="Remote outcome is unconfirmed. Verify the original without resubmitting.",
    )


async def remote_exec(state, resource_id: str, command: str, **params: Any):
    if not active(state):
        return await call(state, "exec", resource_id=resource_id, command=command, **params)
    from core.approvals import current_operation

    operation = current_operation(state) or {}
    if operation.get("tool") == "remote_exec" and not params.get("idempotency_key"):
        key = _exec_key(state, operation.get("tool_call_id"), operation.get("dispatch_anchor"))
        if key:
            params["idempotency_key"] = key
    # The supervisor defaults to 60 seconds for exec but a day for lookup.
    params.setdefault("timeout", 60)
    result = await call(state, "exec", resource_id=resource_id, command=command, **params)
    if _uncertain(result) or result.get("state") in ACTIVE_STATES:
        return _unconfirmed(resource_id)
    if (result.get("status") == "success" and params.get("idempotency_key")
            and not matches_submission(state, resource_id, params, result)):
        return _unconfirmed(resource_id)
    return result


_OBSERVATION_TIMEOUT_S = 5


def _with_wait(result, resource_id):
    if result.get("state") in ACTIVE_STATES:
        result["next_action"] = dict(
            tool="remote_job", action="wait", resource_id=resource_id, job_id=result["job_id"]
        )
    return result


async def remote_job(state, action: str, resource_id: str, **params: Any):
    from core import resource_budget as _resource_budget

    if action in ("status", "cancel", "wait") and not params.get("job_id"):
        return dict(status="error", error="status/cancel/wait requires job_id")
    if action == "wait":
        from core.remote_resources import wait

        waited = await wait(
            state,
            resource_id,
            params["job_id"],
            poll_interval_s=params.get("poll_interval_s"),
            max_wait_s=params.get("max_wait_s"),
        )
        if waited.get("state") in TERMINAL_STATES:
            _resource_budget.release(state, job_key=f"remote:{resource_id}:{params['job_id']}")
        return waited
    submit_budget_key = None
    researching = action == "submit" and active(state)
    if action == "submit":
        if researching:
            raw_key = submission_id(resource_id, params)
            command = params.get("command")
            if not raw_key or not isinstance(command, str) or not command.strip():
                return dict(status="error", executed=False,
                            error="submit requires command and idempotency_key")
        else:
            raw_key = str(params.get("idempotency_key") or "").strip()
            if not raw_key:
                encoded = json.dumps(params, sort_keys=True, default=str).encode()
                raw_key = hashlib.sha256(encoded).hexdigest()[:16]
        submit_budget_key = f"remote:{resource_id}:{raw_key}"
        usage = _resource_budget.usage(state) if researching else None
        already_reserved = submit_budget_key in (usage or {}).get("active_job_keys", ())
        timeout_s = float(params.get("timeout_s") or params.get("timeout") or 0)
        exhausted = _resource_budget.reserve(
            state,
            job_key=submit_budget_key,
            cores=float(params.get("cores") or 1.0),
            walltime_hours=timeout_s / 3600.0 if timeout_s > 0 else 0.0,
            disk_bytes=int(params.get("disk_bytes") or 0),
            source="remote_job.submit",
        )
        if exhausted is not None:
            return exhausted
    result = await call(
        state, "jobs" if action == "list" else action, resource_id=resource_id, **params
    )
    cancel = action == "cancel"
    if researching or (cancel and active(state)):
        if (_uncertain(result)
                or (cancel and result.get("state") in ACTIVE_STATES)
                or (result.get("status") == "success"
                    and not matches_submission(state, resource_id, params, result, cancel=cancel))):
            # A lost ACK can follow a real launch. Keep its reservation until
            # the original remote identity has been positively reconciled.
            return _unconfirmed(resource_id)
    if action == "submit" and submit_budget_key:
        if result.get("status") != "success":
            if not already_reserved:
                _resource_budget.release(state, job_key=submit_budget_key, aborted=True)
        else:
            job_id = result.get("job_id")
            if result.get("state") in TERMINAL_STATES:
                _resource_budget.release(state, job_key=submit_budget_key)
            elif job_id:
                canonical_key = f"remote:{resource_id}:{job_id}"
                if canonical_key != submit_budget_key:
                    _resource_budget.release(state, job_key=submit_budget_key, aborted=True)
                    timeout_s = float(params.get("timeout_s") or params.get("timeout") or 0)
                    _resource_budget.reserve(
                        state,
                        job_key=canonical_key,
                        cores=float(params.get("cores") or 1.0),
                        walltime_hours=timeout_s / 3600.0 if timeout_s > 0 else 0.0,
                        disk_bytes=int(params.get("disk_bytes") or 0),
                        source="remote_job.submit",
                    )
    elif action in ("status", "cancel") and result.get("state") in TERMINAL_STATES:
        _resource_budget.release(state, job_key=f"remote:{resource_id}:{params['job_id']}")
    return _with_wait(result, resource_id) if action in ("submit", "status") else result


async def remote_file(
    state, action: str, resource_id: str, remote_path: str, local_path: str, **params: Any
):
    from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
    from core.sandbox import model_tool_roots
    from core.secrets import is_sensitive_path

    try:
        local = resolve_tool_path(state, local_path, write=action == "download").resolve()
        sensitive = is_sensitive_path(local)
        if sensitive:
            raise ValueError(sensitive)
        if action == "download":
            roots, readonly = model_tool_roots(state)
            from core.isolation._native import write_layers

            layers = write_layers(roots, readonly)

            if not layers.grants_write(local):
                raise ValueError("Download destination is outside this node writable scope")
        request = dict(resource_id=resource_id, path=remote_path, **params)
        if action == "upload":
            if local.stat().st_size > 8 * 1024 * 1024:
                raise ValueError("File exceeds 8 MiB transfer limit")
            uploaded = local.read_bytes()
            request["content_base64"] = base64.b64encode(uploaded).decode()
        result = await call(state, "put" if action == "upload" else "get", **request)
        if action == "upload" and active(state):
            if _uncertain(result) or (result.get("status") == "success"
                    and result.get("sha256") != hashlib.sha256(uploaded).hexdigest()):
                # put has no durable operation handle. A later matching file
                # cannot prove the original writer has finished.
                return _unconfirmed(resource_id)
        if result["status"] != "success":
            return result
        if action == "download":
            content = base64.b64decode(result.pop("content_base64"), validate=True)
            if hashlib.sha256(content).hexdigest() != result["sha256"]:
                raise ValueError("Downloaded content failed SHA-256 verification")
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(content)
        return dict(**result, local_path=str(local))
    except (ValueError, OSError, ProjectWorkspaceError) as exc:
        return dict(status="error", error=str(exc))


async def _recover_remote(tool, arguments, *, state, tool_call_id):
    from core import research_deadline, resource_budget

    resource_id = arguments.get("resource_id")
    action = "exec" if tool == "remote_exec" else arguments.get("action")
    if action not in ("exec", "submit", "cancel") or not resource_id:
        return None
    if not active(state) and tool_call_id not in held_names(state):
        # Preserve the ordinary adapter's idempotent submit policy.
        return action == "submit" and bool(submission_id(resource_id, arguments))

    cancel = action == "cancel"
    if cancel:
        if not arguments.get("job_id"):
            return None
        params = {"job_id": arguments["job_id"]}
    else:
        if not isinstance(arguments.get("command"), str) or not arguments["command"].strip():
            return None
        params = {key: arguments[key] for key in (
            "command", "cwd", "timeout", "environment", "idempotency_key", "input_manifest_sha256",
        ) if key in arguments}
        if action == "exec":
            anchor = getattr(state, "_tool_dispatches", {}).get(tool_call_id)
            params.setdefault("idempotency_key", _exec_key(state, tool_call_id, anchor))
            params.setdefault("timeout", 60)
        if not submission_id(resource_id, params):
            return None

    # Failed observations must neither monopolize a research turn nor spin.
    # Keep the next probe time on the same durable hold, never sleep in Core.
    hold = getattr(state, "_research_holds", {}).get(tool_call_id)
    if hold and hold.get("remote_probe_after", 0) > time():
        return None
    try:
        async with research_deadline.wall_window(state), asyncio.timeout(_OBSERVATION_TIMEOUT_S):
            result = await call(state, "status" if cancel else "lookup",
                                resource_id=resource_id, **params)
    except research_deadline.ResearchTimeExpired:
        return None
    except TimeoutError:
        result = None
    if (not result or not matches_submission(state, resource_id, params, result, cancel=cancel)
            or (action != "submit" and result["state"] not in TERMINAL_STATES)):
        if hold is not None:
            # The read-only SSH transport may still be unwinding a timed-out probe.
            minimum = 40 if result is None else 5
            delay = min(300, max(minimum, 2 * hold.get("remote_probe_delay", 0)))
            hold.update(remote_probe_delay=delay, remote_probe_after=time() + delay)
        return None
    if action != "exec" and result["state"] in TERMINAL_STATES:
        resource_budget.release(state, job_key=f"remote:{resource_id}:{result['job_id']}")
    # A recovered result enters the transcript directly. Do not import raw
    # commands, environment variables or remote logs through this path.
    receipt = {key: result[key] for key in (
        "status", "project_id", "resource_id", "job_id", "request_digest", "input_manifest_sha256",
        "state", "exit_code", "started_at", "finished_at", "analysis_eligible",
    ) if key in result}
    if action == "exec" and receipt["state"] != "succeeded":
        receipt.update(status="error", error="The original remote command did not succeed.")
    if cancel:
        receipt["cancellation_confirmed"] = receipt["state"] == "cancelled"
    return {"result": _with_wait(receipt, resource_id)}


def _compact_job_result(content: str) -> str:
    """The job owner chooses the lifecycle facts that survive log eviction."""
    try:
        result = json.loads(content)
    except (ValueError, TypeError):
        return ""  # ContextView supplies a lossless receipt reference.
    if not isinstance(result, dict):
        return ""
    fields = ("status", "resource_id", "job_id", "state", "exit_code", "reason",
              "created_at", "started_at", "ended_at", "updated_at", "error", "next_action")
    keep = {key: result[key] for key in fields if key in result}
    if isinstance(result.get("jobs"), list):
        keep["jobs"] = [{key: row[key] for key in fields if key in row}
                        for row in result["jobs"] if isinstance(row, dict)]
    return "[远程作业历史回执；status 是调用结果，state/exit_code 是当时的作业状态]\n" + json.dumps(
        keep, ensure_ascii=False)


def register(name, description, properties, required, executor, *, interrupted_recovery=None,
             result_compactor=None, replayable_read=False):
    register_tool(
        ToolDefinition(
            name=name,
            description=description,
            risk_level="medium",
            interrupted_recovery=interrupted_recovery,
            result_compactor=result_compactor,
            replayable_read=replayable_read,
            parameters_schema=dict(
                type="object", properties=properties, required=required, additionalProperties=False
            ),
        ),
        executor,
    )


S = {"type": "string"}
COMMAND = dict(
    resource_id=S,
    command=S,
    cwd=S,
    timeout={"type": "number", "exclusiveMinimum": 0, "maximum": 604800},
    environment={"type": "object", "additionalProperties": S},
)
register(
    "resource",
    "登记和使用项目计算资源。用户给 SSH 地址/账号/密码即调用 connect，"
    "失败只适用于本次账号和连接方式。用户更换账号后核对同一目标的绑定，必要时用新账号重新 connect。"
    "需要用户交互输入凭据时请其在项目资源中登记，不要用普通命令尝试远端连接。"
    "成功后自动出现在 Resources；"
    "省略密码使用已有密钥/SSH 配置。list 查已登记资源，probe 刷新硬件现状。"
    "SSH 资源可由 remote_exec、remote_file、remote_job 直接使用；"
    "本机 shell 断网不代表服务器不可达。",
    dict(
        action={"type": "string", "enum": ["connect", "list", "probe"]},
        resource_id=S,
        host=S,
        user_name=S,
        port={"type": "integer", "minimum": 1, "maximum": 65535},
        password=S,
        jump=S,
        name=S,
    ),
    ["action"],
    resource,
    replayable_read=lambda arguments: arguments.get("action") == "list",
)
register(
    "remote_exec",
    "在已登记 SSH 资源上按远程账户权限执行同步命令，支持查看文件、安装依赖、编译和环境操作。"
    "cwd 默认项目专属远程目录。timeout 最多 300 秒；长任务使用 remote_job submit，"
    "以便断线恢复和取消。返回真实退出状态及有界日志；执行回执本身不是科学结论。",
    {**COMMAND, "timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 300}},
    ["resource_id", "command"],
    remote_exec,
    interrupted_recovery=partial(_recover_remote, "remote_exec"),
)
register(
    "remote_job",
    "受管 SSH 长任务：submit 启动后立即返回，可先提交多个独立任务；status 查询（含日志），"
    "wait 等待指定 job_id。持续科研定期交回仍在运行的作业状态，先做独立工作，再按原编号复查。"
    "等待已有任务用 wait，不要用 shell sleep/进程名轮询。list 列出持久任务，cancel 终止进程组。"
    "submit 必须给稳定 idempotency_key。持续科研遇到不确定回执会自动只读核查，禁止重复提交。"
    "任务由远端监督器守护，平台重启和 SSH 断线后仍可跟踪。timeout 为强制墙钟上限，默认一天。"
    "status=success 仅表示调用成功；作业完成与否看 state/exit_code。"
    "command 是 Bash 程序，管道按 Bash 规则返回状态；不要用 tail/head 装饰提交的计算命令，"
    "日志已有有界返回。需要管道任一步失败即失败时在自己的程序中显式设置 pipefail。"
    "运行记录 analysis_eligible=false；正式研究证据仍须走节点的审计与交付流程。",
    {
        **COMMAND,
        "action": {"type": "string", "enum": ["submit", "status", "wait", "cancel", "list"]},
        "poll_interval_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
        "max_wait_s": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": (
                "Optional observation budget. In continuous research, "
                "a running job may return for a check-in."
            ),
        },
        "idempotency_key": S,
        "input_manifest_sha256": {
            "type": "string",
            "pattern": "^[a-f0-9]{64}$",
            "description": (
                "Optional on submit. SHA-256 of the immutable input manifest declared for this job."
            ),
        },
        "job_id": {
            "type": "string",
            "pattern": "^[a-f0-9]{32}$",
            "description": "Persistent SSH job ID returned by the remote service.",
        },
    },
    ["action", "resource_id"],
    remote_job,
    interrupted_recovery=partial(_recover_remote, "remote_job"),
    result_compactor=_compact_job_result,
    replayable_read=lambda arguments: arguments.get("action") in {"list", "status", "wait"},
)
register(
    "remote_file",
    "在项目工作区和 SSH 资源之间传输文件（每文件最多 8 MiB），验证 SHA-256。"
    "upload/download；本机下载仍遵守节点写入边界。"
    "remote_path 相对远程项目目录，或指定远程账户可访问的绝对路径。",
    dict(
        action={"type": "string", "enum": ["upload", "download"]},
        resource_id=S,
        remote_path=S,
        local_path=S,
        cwd=S,
    ),
    ["action", "resource_id", "remote_path", "local_path"],
    remote_file,
)
