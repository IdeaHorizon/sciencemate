"""Resolve a research destination before granting a worker any workspace access."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.config import settings
from app.models.execution import Command, SessionMessage
from app.models.project import ProjectStatus
from app.services import harness_bridge_once, research_context, research_references, turn_inputs
from app.services import research_recovery as recovery
from app.services.harness_imports import harness_module
from app.services.harness_runtime import (
    _provider_base_url,
    harness_bridge_supported,
    harness_subprocess_env,
    the_interpreter_that_runs_the_harness,
)
from app.services.model_backends import resolve_session_role_bindings, resolved_api_key
from app.services.model_role_catalog import REASONING_ROLE
from app.services.project_repository import get_project_repository, run_in_repository_thread
from app.services.research_permissions import (
    ScopeError,
    attachment_selection,
    declined_only,
    version_preference,
)
from app.services.research_permissions import check_permissions as _check_permissions
from app.services.research_permissions import older_version as _older_version
from app.services.say import SaidToAPerson
from app.services.sessions import (
    append_session_message,
    build_platform_context_snapshot,
    require_drive_access,
)
from app.services.user_interface import language_for, say

logger = logging.getLogger(__name__)

# A short-lived bridge shares admission slots with long-running research workers.
# Let it queue in addition to the normal 65s network window. A lookup can need
# two sequential calls, but neither can outlive the user's own closeout point.
_BRIDGE_SECONDS = 145
_COMMIT_SECONDS = 30
_CLAIM_SECONDS = 2 * _BRIDGE_SECONDS + _COMMIT_SECONDS
_CAN_RESUBMIT = {
    "MODEL_UNAVAILABLE",
    "MODEL_RATE_LIMITED",
    "MODEL_REQUEST_REJECTED",
    "timeout",
    "runtime_error",
    "upstream_unavailable",
    "ConnectionError",
    "SaidToAPerson",
}
_CONTINUE = {"继续", "continue", "resume"}
_RETRY = {"重试", "重试上次请求", "再试一次", "retry", "try again"}


class Material(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_id: str
    name: str


class Transfer(Material):
    as_name: str | None = Field(default=None, max_length=180)


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["use", "create", "fork", "inspect", "reply", "clarify", "read"]
    workspace_id: str | None = None
    title: str = Field(default="", max_length=180)
    text: str = Field(default="", max_length=8000)
    answers_clarification: bool = False
    objective: str = Field(default="", max_length=360)
    direction_change: str = Field(default="", max_length=180)
    evidence_task: Literal["quote", "extract", "compare", "verify"] = "extract"
    _citations: list[dict] = []
    excluded_uploads: list[str] = Field(default_factory=list, max_length=32)
    excluded_references: list[str] = Field(default_factory=list, max_length=32)
    references: list[Material] = Field(default_factory=list, max_length=12)
    excluded_attachments: list[str] = Field(default_factory=list, max_length=32)
    attachment_reads: list[str] = Field(default_factory=list, max_length=12)
    attachment_names: dict[str, str] = Field(default_factory=dict, max_length=32)
    materials: list[Transfer | Material] = Field(default_factory=list, max_length=32)


def inventory(catalogue, sid, upload_ids, request_text=""):
    """Disclose study identity and eligible file names, never the file contents."""
    data = catalogue._checked(catalogue.read())
    auto = data["automatic"][sid]
    current = data["sessions"].get(sid, {}).get("workspace_id")
    reader = harness_module("core.research_state_reader")
    materials = harness_module("core.materials")
    candidates = []
    originals = {}
    for key, ws in data["workspaces"].items():
        root = Path(ws["path"])
        if ws.get("unavailable") or not root.is_dir():
            continue
        if key == "primary" and data["migration"]["conflicts"]:
            continue
        row = {"id": key, "title": ws["title"][:180]}
        try:
            if ws.get("objective"):
                row["objective"] = ws["objective"][:360]
            if ws.get("direction_changes"):
                row["direction_changes"] = ws["direction_changes"]
            if ws.get("source_workspace_id"):
                row["derived_from"] = ws["source_workspace_id"]
            row["files"] = research_references.filenames(root, request_text)
            state = reader.latest(root)
            if state:
                version, record = state
                meta = reader.metadata_of(record)
                row.update(
                    question=str(meta.get("research_question") or "")[:280],
                    revision=version,
                    verdict=str(meta.get("verdict") or "")[:60],
                )
            refs = materials.inventory(root)
            row["uploads"] = (
                [ref.name for ref in refs if ref.present and _named(ref.name, request_text)]
                if request_text
                else [ref.name for ref in refs if ref.present][:24]
            )
            originals.update(
                {(key, ref.name): ref.sha256 for ref in refs if ref.name in row["uploads"]}
            )
        except (ValueError, RuntimeError, OSError):
            logger.warning("Unusable research summary for workspace %s", key)
            continue
        candidates.append(row)
    uploads = {
        item["id"]: dict(item, name=item.get("name", name))
        for name, item in auto.get("uploads", {}).items()
        if item["id"] in upload_ids
    }
    return current, candidates, originals, uploads


def _named(name, message, *, relative=False):
    # A sentence-ending period is punctuation, while .bak is part of another name.
    boundary = r"(?<![A-Za-z0-9_./-])" if relative else r"(?<![A-Za-z0-9_.-])"
    return re.search(boundary + re.escape(name) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])", message)


def _aliases(brief):
    """Opaque per-request handles. Never let a generated path or unknown ID through."""
    ids = {row["id"]: f"w{i}" for i, row in enumerate(brief["candidates"], 1)}
    candidates = []
    request = brief["message"] + "\n" + (brief.get("pending_request") or "")
    for item in brief["candidates"]:
        row = dict(item, id=ids[item["id"]])
        # An independent replication does not imply permission to copy inputs.
        # An unnamed upload is not a selectable transfer, even if it is the only one.
        # Staged bytes already belong to this request. An older namesake cannot
        # also occupy the same slot. Exclude it before offering the model a choice.
        row["uploads"] = [
            name
            for name in row.get("uploads", [])
            if _named(name, request)
            and (
                (
                    name not in brief["attachments"]
                    and name not in brief.get("pending_attachments", [])
                )
                or _older_version(name, request)
            )
        ]
        # Outputs can have the same basename as a fresh attachment, too.
        fresh = set(brief["attachments"]) | set(brief.get("pending_attachments", []))
        row["files"] = [
            name
            for name in row.get("files", [])
            if Path(name).name not in fresh
            or _named(name, request, relative=True)
            or _older_version(Path(name).name, request)
        ]
        if "derived_from" in row:
            row["derived_from"] = ids.get(row["derived_from"])
        candidates.append(row)
    mapped = dict(brief, current=ids.get(brief["current"]), candidates=candidates)
    if "previous_studies" in brief:
        mapped["previous_studies"] = [ids.get(k) for k in brief["previous_studies"]]
    if "resolved_mention" in brief:
        mapped["resolved_mention"] = ids[brief["resolved_mention"]]
    return mapped, {alias: key for key, alias in ids.items()}


def _reference_names(candidates, text):
    # A destination like project/notes/report.md does not name an old document.
    files = {name for item in candidates for name in item.get("files", ())}
    return {
        name
        for name in files
        if _named(name, text, relative=True) or _named(Path(name).name, text, relative=True)
    }


async def choose(backend, brief):
    message = brief["message"].strip()
    if not brief["attachments"] and message.rstrip("!！.。").casefold() in {
        "hi",
        "hello",
        "你好",
        "您好",
    }:
        return Choice(
            action="reply",
            text="你好！有什么我可以帮你的？" if message[0] in "你您" else "Hello! How can I help?",
        ), 0
    if (
        brief["current"]
        and not brief.get("pending_request")
        and not brief["attachments"]
        and message.rstrip("。.!！").casefold() in _CONTINUE
    ):
        return Choice(action="use", workspace_id=brief["current"]), 0
    if backend.provider == "demo":
        if brief["current"]:
            return Choice(action="use", workspace_id=brief["current"]), 0
        return Choice(action="create", title=message[:100]), 0
    request, ids = _aliases(brief)
    request["review_external_access"] = True
    # Before a worker can be bound, verify ambiguous destinations independently.
    # A normal continuation with no competing studies needs no second call.
    if len(request["candidates"]) > 1 and message.rstrip("。.!！").casefold() not in _CONTINUE:
        request["review_destination"] = True
    offered = {(r["id"], name) for r in request["candidates"] for name in r["uploads"]}
    if offered:
        request["named_uploads"] = sorted({name for _, name in offered})
    request_text = brief["message"] + "\n" + (brief.get("pending_request") or "")
    named_refs = _reference_names(request["candidates"], request_text)
    if named_refs:
        request["named_references"] = sorted(named_refs)
    choice, tokens = await _infer(backend, request)
    try:
        return _resolve_handles(brief, request, ids, offered, named_refs, choice), tokens
    except (ValueError, KeyError) as exc:
        exc.route_tokens = tokens
        raise


def _resolve_handles(brief, request, ids, offered, named_refs, choice):
    files = {(row["id"], name) for row in request["candidates"] for name in row["files"]}
    if any((r.workspace_id, r.name) not in files for r in choice.references):
        raise ValueError("Unrequested study reference")
    if not choice.answers_clarification:
        offered = {(key, name) for key, name in offered if _named(name, brief["message"])}
        if brief.get("pending_request"):
            named_refs = _reference_names(request["candidates"], brief["message"])
    if choice.action == "create":
        # A matching topic, metric or method is not permission to load old files.
        selected = {ref.name for ref in choice.references}
        omitted = set(choice.excluded_references)
        if selected - named_refs:
            raise ValueError("Unrequested study reference")
        if selected & omitted or selected | omitted != named_refs:
            raise ValueError("Unresolved study reference")
    if choice.action in {"create", "use"} and (offered or choice.excluded_uploads):
        if not choice.answers_clarification:
            rejected = {n for _, n in offered if declined_only(n, brief["message"])}
            choice.excluded_uploads = sorted(set(choice.excluded_uploads) | rejected)
        # Never silently create a study that omitted an explicitly named input.
        included = {ref.name for ref in choice.materials}
        excluded = set(choice.excluded_uploads)
        if (
            len(included) != len(choice.materials)
            or included & excluded
            or included | excluded != {name for _, name in offered}
        ):
            raise ValueError("Unresolved input selection")
    if any((ref.workspace_id, ref.name) not in offered for ref in choice.materials):
        raise ValueError("Unrequested transfer")
    if choice.workspace_id is not None:
        choice.workspace_id = ids[choice.workspace_id]
    for ref in choice.references + choice.materials:
        ref.workspace_id = ids[ref.workspace_id]
    effective = brief["message"]
    if choice.answers_clarification:
        effective = (brief.get("pending_request") or "") + "\n" + effective
    _check_permissions(choice, effective, brief)
    return choice


async def _infer(backend, brief):
    # A source mentioned solely to forbid a transfer does not require the
    # model to select between old copies or guess how to encode the denial.
    if brief.get("named_uploads") and not brief.get("pending_request"):
        declined = {n for n in brief["named_uploads"] if declined_only(n, brief["message"])}
        if declined:
            brief = {
                **brief,
                "named_uploads": sorted(set(brief["named_uploads"]) - declined),
                "candidates": [
                    {**row, "uploads": [n for n in row["uploads"] if n not in declined]}
                    for row in brief["candidates"]
                ],
            }
    if not harness_bridge_supported(backend):
        raise ValueError("No research routing provider")
    secret = resolved_api_key(backend) or ""
    root = Path(settings.harness_root).expanduser().resolve()
    env = harness_subprocess_env(
        root,
        extra={
            "LLM_API_KEY": secret,
            "LLM_BASE_URL": _provider_base_url(backend) or "",
            "LLM_MODEL": backend.model,
            "LLM_TIMEOUT": "65",
            # No worker is bound yet. One transient retry is side-effect free,
            # bounded by the RPC timeout and the user's earlier deadline.
            "LLM_MAX_RETRIES": "1",
        },
    )
    event = await harness_bridge_once.ask_once(
        {
            "op": "route_research",
            "request_id": f"route-{uuid4().hex}",
            "brief": brief,
            "report_route_errors": True,
        },
        expect="research_route",
        error=SaidToAPerson,
        root=root,
        python=the_interpreter_that_runs_the_harness(),
        child_env=env,
        timeout_s=_BRIDGE_SECONDS,
        secret=secret or None,
    )
    usage = max(0, int(event.get("tokens") or 0))
    if event.get("recovered"):
        logger.info("Recovered routing model calls in %s", event["recovered"])
    try:
        if event.get("route_error"):
            error = ScopeError(event["route_error"])
            error.route_stage = event.get("failed_stage")
            raise error
        result = Choice.model_validate(event["decision"])
        if brief.get("context_version") == 2 and "excerpts" in brief:
            result._citations = event.get("citations", [])
            if not result._citations:
                raise ScopeError("EVIDENCE_INCOMPLETE")
        return result, usage
    except (ValidationError, ScopeError) as exc:
        exc.route_tokens = usage
        raise


def validate(choice, candidates, originals):
    if choice.action in {"use", "fork", "inspect"}:
        if choice.workspace_id not in {row["id"] for row in candidates}:
            raise ValueError("Unknown candidate")
    elif choice.workspace_id is not None:
        raise ValueError("Unexpected target")
    if choice.action in {"clarify", "reply"} and not choice.text.strip():
        raise ValueError("Missing response")
    if (choice.excluded_uploads and choice.action not in {"create", "use"}) or (
        choice.excluded_references and choice.action != "create"
    ):
        raise ValueError("Unexpected input exclusion")
    if choice.attachment_reads and choice.action != "read":
        raise ValueError("Unexpected preview")
    if choice.action == "read" and not (choice.references or choice.attachment_reads):
        raise ValueError("A file lookup requires actual evidence")
    if choice.references:
        files = {(row["id"], name) for row in candidates for name in row.get("files", [])}
        if choice.action not in {"read", "use", "create"} or any(
            (ref.workspace_id, ref.name) not in files for ref in choice.references
        ):
            raise ValueError("Unknown reference")
    if choice.materials and (
        choice.action not in {"create", "use"}
        or any((m.workspace_id, m.name) not in originals for m in choice.materials)
    ):
        raise ValueError("Unknown input")


def apply_choice(catalogue, sid, selection, decision, owner_id, lang, title):
    common = dict(
        title=title, request_id=selection["command_id"], session_id=sid, selection=selection
    )
    if decision.action == "create":
        catalogue.create_empty(owner_id=owner_id, lang=lang, **common)
    elif decision.action == "fork":
        catalogue.create(source_id=decision.workspace_id, **common)
    else:
        catalogue.bind(sid, decision.workspace_id, selection=selection)
    return catalogue.repository.session_status(catalogue.project_id, sid)


async def finish_dialogue(db, session, command, reply, *, status="completed"):
    await append_session_message(
        db,
        session_id=session.session_id,
        command_id=command.id,
        role="assistant",
        actor_user_id=None,
        content=reply,
    )
    command.kind = turn_inputs.CLOSED
    command.result = {"status": status, "dialogue_only": True}
    await db.commit()
    return {
        "reply": reply,
        "status": status,
        "command_id": command.id,
        "session_id": session.session_id,
        "run_id": None,
        "dialogue_only": True,
    }


async def _close_expired(db, session, command, lang):
    # A later bare "continue" cannot authorize work in the previous study.
    payload = {**command.payload, "routeFailure": "RESEARCH_DEADLINE_EXPIRED"}
    payload.pop("routeWaiting", None)
    payload.pop("routeRecovery", None)
    command.payload = payload
    return await finish_dialogue(
        db,
        session,
        command,
        say(
            {
                "zh": "研究时限已到，未启动新任务。",
                "en": "Research time expired before dispatch.",
            },
            lang,
        ),
        status="incomplete",
    )


def _failure_message(code, stage, lang):
    if code == "ROUTE_CONTEXT_CHANGED":
        reason = {
            "zh": "等待模型恢复期间研究或材料已变化。未启动任务，请核对后重新发送指令。",
            "en": "The study or materials changed during recovery. Check and resend the request.",
        }
    elif code == "PREVIEW_UNSUPPORTED":
        reason = {
            "zh": "无法安全预览该附件。请使用不含敏感信息、最多 64,000 字节的 UTF-8 文本文件。",
            "en": "For preview, use non-sensitive UTF-8 text up to 64,000 bytes.",
        }
    elif code in {
        "SOURCE_FORBIDDEN",
        "SOURCE_MISMATCH",
        "DESTINATION_MISMATCH",
        "DESTINATION_FORBIDDEN",
    }:
        reason = {
            "zh": "未修改文件。请分别指定允许查阅的来源和允许写入的研究。",
            "en": "No changes made. Please identify the allowed source and the study to edit.",
        }
    elif code == "MODEL_REQUEST_REJECTED":
        reason = {
            "zh": "模型服务拒绝了请求。请检查模型和服务配置。未切换研究或修改文件。",
            "en": "Model request rejected. Check service settings. No study or file changes.",
        }
    elif code == "MODEL_REFUSED":
        reason = {
            "zh": "模型未接受本次请求。未切换研究或修改文件。",
            "en": "The model declined this request. No study or file changes.",
        }
    elif code == "MODEL_RATE_LIMITED":
        reason = {
            "zh": "模型服务已限流。未切换研究或修改文件，请稍后重试。",
            "en": "Model rate limit reached. No study or file changes. Retry later.",
        }
    elif stage == "evidence":
        reason = {
            "zh": "未能完成文件查证。未切换研究或修改文件，请重试原请求。",
            "en": "File verification failed. No study or file changes. Retry the original request.",
        }
    else:
        reason = {
            "zh": "暂时无法核实本次研究请求。未切换研究或修改文件，请重试原请求。",
            "en": "Verification failed. No study or file changes. Retry the original request.",
        }
    return say(reason, lang)


async def resolve(db, user, project, session, command, message):
    """Caller holds the input lock. Release it for inference, then revalidate the head."""
    from app.services.harness_sessions import harness_session_manager as runtime

    sid, pid = session.session_id, session.project_id
    catalogue = get_project_repository().workspace_catalogue(pid)
    lang = language_for(user)
    waiting = command.payload.get("routeWaiting") or {}
    if command.payload.get("routeUntil", 0) > time.time() and not (
        waiting
        and not command.payload.get("routeClaim")
        and turn_inputs.deadline_expired(command.payload.get("researchDeadline"))
    ):
        return None
    claim = uuid4().hex
    if turn_inputs.deadline_expired(command.payload.get("researchDeadline")):
        return await _close_expired(db, session, command, lang)
    primary = backend = (await resolve_session_role_bindings(db, user, session))[REASONING_ROLE]
    fallback = command.payload.get("routeFallback")
    if not waiting and not command.payload.get("researchDecision") and not fallback:
        backend, fallback = await recovery.recent_standby(db, user, message, primary)
    recent = (
        await db.scalars(
            select(SessionMessage)
            .where(
                SessionMessage.session_id == sid,
                SessionMessage.sequence < message.sequence,
                SessionMessage.role.in_(("user", "assistant")),
            )
            .order_by(SessionMessage.sequence.desc())
            .limit(4)
        )
    ).all()
    # A clarification has no worker history. Only carry its original user request
    # if the next message actually answers it, never copy unrelated prior turns.
    original = None
    text = message.content
    retry = None
    pending_ids = []
    discussion = {}
    # A queued follow-up may precede the assistant's failure notice in the
    # transcript. Check the predecessor command even when its user row is last.
    if recent and recent[0].command_id:
        previous = await db.get(Command, recent[0].command_id)
        if (
            previous
            and previous.session_id == sid
            and previous.actor_user_id == user.id
            and (previous.result or {}).get("status") == "completed"
        ):
            discussion = (previous.payload.get("researchContext") or {}).get("discussion", {})
        shortcut = text.strip().rstrip("。.!！").casefold()
        if (
            previous
            and previous.actor_user_id == user.id
            and previous.session_id == sid
            and previous.kind == turn_inputs.CLOSED
            and previous.payload.get("routeFailure")
            and not command.payload.get("target")
            and shortcut in _RETRY | _CONTINUE
        ):
            # A failed switch leaves the *old* study bound. Never turn a bare
            # follow-up into permission to write there. A new explicit retry
            # re-routes the original instruction, never a cached grant.
            retry = previous.payload.get("routeRecovery")
            same_files = command.payload.get("uploadIds", []) == previous.payload.get(
                "uploadIds", []
            )
            if shortcut in _CONTINUE or not retry or not same_files:
                command.payload = {**command.payload, "routeFailure": "REQUIRES_EXPLICIT_REQUEST"}
                return await finish_dialogue(
                    db,
                    session,
                    command,
                    say(
                        {
                            "zh": "上次请求尚未执行。请重新发送完整指令，如有附件请重新选择。",
                            "en": "Resend the original request and select any attachments.",
                        },
                        lang,
                    ),
                    status="incomplete",
                )
            text = retry["text"]
        if (
            previous
            and recent[0].role == "assistant"
            and previous.actor_user_id == user.id
            and previous.kind == turn_inputs.CLOSED
            and not previous.payload.get("routeFailure")
            and (previous.payload.get("researchDecision") or {}).get("action") == "clarify"
        ):
            original = previous.payload.get("clarificationRequest") or next(
                (m.content for m in recent if m.role == "user" and m.command_id == previous.id),
                None,
            )
            pending_ids = previous.payload.get(
                "clarificationUploads", previous.payload.get("uploadIds", [])
            )
    ids = command.payload.get("uploadIds", [])
    if command.payload.get("retryOf"):
        # Only the admission layer can link an explicit, same-actor retry.
        pending_ids = []
        original = None
    started = waiting.get("started", time.time())
    command.payload = {
        **command.payload,
        "routeClaim": claim,
        "routeUntil": time.time() + _CLAIM_SECONDS,
    }
    await db.commit()
    current, candidates, originals, receipts = await run_in_repository_thread(
        inventory, catalogue, sid, [*pending_ids, *ids], text + "\n" + (original or "")
    )
    brief = {
        "context_version": 2,
        "current": current,
        "candidates": candidates,
        "attachments": [receipts[k]["name"] for k in ids if k in receipts],
        "pending_attachments": [receipts[k]["name"] for k in pending_ids if k in receipts],
        "history": [{"role": row.role, "text": row.content[:500]} for row in reversed(recent)],
        "pending_request": original,
        "message": text,
    }
    mention, ambiguous = research_context.resolve_mention(text, discussion, candidates)
    if discussion:
        brief["previous_studies"] = discussion["order"]
    if mention and not ambiguous:
        brief["resolved_mention"] = mention
        eligible = next(c["files"] for c in candidates if c["id"] == mention)
        brief["resolved_files"] = [
            name for name in discussion.get("names", {}).get(mention, []) if name in eligible
        ]
    deadline = (command.payload.get("researchDeadline") or {}).get("closeout_at")
    # Pin the routing inputs across a restart. Never cache excerpts or grant
    # access to new studies, changed files, or an intervening session binding.
    scope = recovery.fingerprint(
        [
            brief,
            sorted(originals.items()),
            sorted((k, r["sha256"]) for k, r in receipts.items()),
            recovery.identity(primary),
        ]
    )
    evidence = None
    checkpoint = waiting.get("selection")

    def remaining():
        # Retries share the original claim. Leave time for lock revalidation.
        budget = command.payload["routeUntil"] - time.time() - _COMMIT_SECONDS
        budget = min(budget, started + recovery.WINDOW - time.time())
        if deadline:
            budget = min(
                budget, (datetime.fromisoformat(deadline) - datetime.now(UTC)).total_seconds()
            )
        return max(0, budget)

    async def still_pending():
        await turn_inputs.lock_inputs(db, session)
        await db.refresh(command)
        if command.kind != turn_inputs.PENDING or command.payload.get("routeClaim") != claim:
            await db.commit()
            return False
        await db.refresh(user)
        await db.refresh(project)
        await require_drive_access(db, user=user, project=project, session_id=sid)
        if (
            not user.is_active
            or project.deletion_requested_at
            or project.status == ProjectStatus.ARCHIVED
        ):
            raise HTTPException(409, "Research no longer active")
        await db.commit()
        return True

    async def infer(operation, request):
        nonlocal backend, fallback, tokens
        # Only replay a failed, tool-free RPC. A permission denial, invalid
        # selection or rejected model request must never get a second grant.
        budget = remaining()
        if budget <= 0:
            raise TimeoutError
        async with asyncio.timeout(budget):
            if fallback and stage == "evidence":
                if not await still_pending():
                    return None
                backend = await recovery.authorized(db, user, primary, fallback)
                await db.commit()
                if backend is None:
                    raise ScopeError("ROUTE_CONTEXT_CHANGED")
            try:
                return await operation(backend, request)
            except (ScopeError, SaidToAPerson, ConnectionError, TimeoutError) as exc:
                code = getattr(exc, "code", None)
                if code not in {None, "runtime_error", *recovery.TRANSIENT}:
                    raise
                if remaining() <= 1:
                    raise
                # Model errors have already exhausted the bridge's own retries.
                # An interrupted bridge can also get one short transport retry.
                transport = not isinstance(exc, ScopeError)
                if transport:
                    await asyncio.sleep(1)
                if not await still_pending():
                    return None
                standby = await recovery.standby(db, user) if backend is primary else None
                await db.commit()
                if fallback and fallback["stage"] == "cooldown" and code != "runtime_error":
                    backend, fallback = primary, None
                elif standby and standby.id != primary.id and code != "runtime_error":
                    backend = standby
                    fallback = {
                        "primary": recovery.identity(primary),
                        "standby": recovery.identity(standby),
                        "stage": stage,
                        "probeAt": time.time() + recovery.COOLDOWN,
                    }
                elif not transport:
                    raise
                if remaining() <= 0:
                    raise
                tokens += getattr(exc, "route_tokens", 0)
                retries.append(stage)
                return await operation(backend, request)

    decision = command.payload.get("researchDecision")
    context = command.payload.get("researchContext") or {}
    failure = command.payload.get("routeFailure")
    stage = command.payload.get("routeFailureStage", "selection")
    retries = list(command.payload.get("routeRetries", []))
    tokens = command.payload.get("routeTokens", 0)
    applied_ids = []
    aliases = {}
    try:
        if failure:
            # An interrupted closeout must not run an unsuccessful request again.
            raise ScopeError(failure)
        if waiting and waiting["scope"] != scope:
            raise ScopeError("ROUTE_CONTEXT_CHANGED")
        if waiting and remaining() <= 0:
            raise ScopeError(waiting["code"])
        if retry and retry["current"] != current:
            raise ScopeError("DESTINATION_MISMATCH")
        if decision:
            choice = Choice.model_validate(decision)
        elif ambiguous:
            choice = Choice(
                action="clarify",
                text=say(
                    {
                        "zh": "请指定要查阅或修改的研究名称，以免选错。",
                        "en": "Which study do you want to read or change?",
                    },
                    lang,
                ),
            )
        elif checkpoint:
            choice = Choice.model_validate(checkpoint)
            _check_permissions(
                choice,
                text if not choice.answers_clarification else original + "\n\n" + text,
                brief,
            )
        elif (command.payload.get("target") or {}).get("mode") == "continue" and current:
            choice = Choice(action="use", workspace_id=current)
        else:
            result = await infer(choose, brief)
            if result is None:
                return None
            choice, used = result
            tokens += used
        validate(choice, candidates, originals)
        if not decision and mention and not ambiguous and choice.action not in {"reply", "clarify"}:
            if choice.workspace_id != mention and not any(
                ref.workspace_id == mention for ref in choice.references + choice.materials
            ):
                raise ScopeError("SOURCE_MISMATCH")
        if choice.answers_clarification and not original:
            raise ValueError("Unexpected clarification")
        enquiry = text
        if choice.answers_clarification:
            enquiry = original + "\n\n" + enquiry
            ids = list(dict.fromkeys([*pending_ids, *ids]))
        stage = "attachments"
        if not decision:
            if not set(ids).issubset(receipts):
                raise ScopeError("ATTACHMENT_NOT_OWNED")
            uploads = {receipts[k]["name"]: receipts[k] for k in ids}
            if len(uploads) != len(ids):
                # Resolve this as a normal clarification. Grouping namesakes into
                # one failed retry would make it impossible to pick either later.
                preference = version_preference(text)
                if preference == "old":
                    uploads = {receipts[k]["name"]: receipts[k] for k in reversed(ids)}
                if not preference:
                    choice = Choice(
                        action="clarify",
                        answers_clarification=True,
                        text=say(
                            {
                                "zh": "前后两次上传有同名文件。要只用新版本，还是只用旧版本？",
                                "en": "Two uploads share a name. Use the new or old version?",
                            },
                            lang,
                        ),
                    )
                    applied_ids = ids
                else:
                    applied_ids, aliases = attachment_selection(choice, uploads, enquiry)
            else:
                applied_ids, aliases = attachment_selection(choice, uploads, enquiry)
        else:
            uploads = {}
        if not decision:
            update = research_context.direction_update(choice, text)
            context = research_context.build(brief, choice, [], discussion)
            context["instruction_message_id"] = message.id
        if (choice.references or choice.attachment_reads) and not context.get("sources"):
            stage = "evidence"
            choice.references = research_context.ordered_refs(
                choice.references, candidates, enquiry
            )
            rows = (
                await run_in_repository_thread(
                    research_references.excerpts, catalogue, choice.references
                )
                if choice.references
                else []
            )
            if choice.attachment_reads:
                rows.extend(
                    await run_in_repository_thread(
                        research_references.attachment_excerpts,
                        catalogue,
                        uploads,
                        choice.attachment_reads,
                    )
                )
            if sum(len(row["content"].encode()) for row in rows) > 192_000:
                raise ScopeError("REFERENCE_BUDGET_EXCEEDED")
            evidence = recovery.fingerprint(rows)
            if checkpoint and waiting["evidence"] != evidence:
                raise ScopeError("ROUTE_CONTEXT_CHANGED")
            checkpoint = choice.model_dump()
            # A second, tool-free call sees only the exact selected files. It cannot
            # change the destination, mutate a checkout, or dispatch a worker.
            context.update(research_context.build(brief, choice, rows, discussion))
            literal = research_context.literal_line(context, enquiry, rows)
            if literal is not None:
                context["reference"] = literal
            else:
                result = await infer(
                    _infer, research_context.evidence_request(context, rows, enquiry)
                )
                if result is None:
                    return None
                response, extra = result
                tokens += extra
                if response.action != "reply" or not response.text.strip():
                    raise ValueError("Missing evidence answer")
                context.update(
                    reference=research_context.reference_text(
                        response.text, response._citations, rows, choice.action != "read"
                    ),
                    citations=response._citations,
                )
        if choice.action in {"use", "fork", "create"} and not decision:
            if update:
                context["direction_changes"] = [*context["direction_changes"], update][-8:]
                context["direction_update"] = update
            context["inputs"] = [
                {
                    "name": aliases.get(item["id"], name),
                    "sha256": item["sha256"],
                    "origin": "submission",
                }
                for name, item in uploads.items()
                if item["id"] in applied_ids
            ] + [
                {
                    "name": getattr(ref, "as_name", None) or ref.name,
                    "origin": ref.workspace_id,
                    "label": next(c["title"] for c in candidates if c["id"] == ref.workspace_id),
                    "sha256": originals[(ref.workspace_id, ref.name)],
                }
                for ref in choice.materials
            ]
            target = next((r for r in candidates if r["id"] == choice.workspace_id), {})
            context.update(
                action=choice.action,
                title=target.get("title") if choice.action == "use" else choice.title,
                objective=(target.get("objective") or target.get("question") or "")
                if choice.action == "use"
                else choice.objective,
            )
    except (ValidationError, ValueError, KeyError, SaidToAPerson, OSError) as exc:
        tokens += getattr(exc, "route_tokens", 0)
        stage = getattr(exc, "route_stage", None) or stage
        failure = getattr(exc, "code", None) or {
            "Unrequested transfer": "SOURCE_NOT_OFFERED",
            "Unrequested study reference": "REFERENCE_NOT_OFFERED",
            "Unresolved input selection": "SOURCE_UNRESOLVED",
            "Unknown reference": "REFERENCE_UNKNOWN",
            "Unexpected clarification": "UNEXPECTED_CONTINUATION",
            "Unexpected input exclusion": "UNEXPECTED_EXCLUSION",
            "Unexpected target": "UNEXPECTED_TARGET",
            "Missing evidence answer": "EVIDENCE_INCOMPLETE",
            "Unreadable or sensitive attachment": "PREVIEW_UNSUPPORTED",
            "Unsupported preview": "PREVIEW_UNSUPPORTED",
        }.get(str(exc), type(exc).__name__)
        if isinstance(exc, TimeoutError) or isinstance(exc.__cause__, TimeoutError):
            failure = "timeout"
        elif isinstance(exc, ConnectionError):
            failure = "ConnectionError"
        logger.warning(
            "Research routing failed for command %s at %s (%s)", command.id, stage, failure
        )
        choice = None
    selected = command.payload.get("researchSelection")
    if not decision and not command.payload.get("routeFailure"):
        # Persist the exact decision before a side effect. A concurrent withdrawal
        # must not be overwritten by the inference result.
        await turn_inputs.lock_inputs(db, session)
        await db.refresh(command)
        if command.kind != turn_inputs.PENDING or command.payload.get("routeClaim") != claim:
            return None
        receipt = {**command.payload, "routeTokens": tokens}
        receipt.pop("routeWaiting", None)
        if retries:
            receipt["routeRetries"] = retries
        if pending_ids and set(pending_ids).issubset(ids):
            receipt["clarificationUploads"] = ids
        if failure:
            if recovery.defer(
                receipt,
                started=started,
                attempt=waiting.get("attempt", 0),
                deadline=deadline,
                code=failure,
                stage=stage,
                scope=scope,
                selection=checkpoint,
                evidence=evidence,
            ):
                command.payload = receipt
                await db.commit()
                logger.info("Deferred research routing %s at %s", command.id, stage)
                return None
            receipt.update(routeFailure=failure, routeFailureStage=stage)
            if failure in _CAN_RESUBMIT and not original and not receipt.get("target"):
                receipt["routeRecovery"] = {"text": text, "current": current}
        else:
            if fallback:
                receipt["routeFallback"] = fallback
            selected = {
                **(
                    {
                        "direction_changes": context["direction_changes"],
                        "previous_direction": target.get("direction_changes", []),
                    }
                    if context.get("direction_update")
                    else {}
                ),
                "objective": choice.objective if choice.action in {"create", "fork"} else "",
                "command_id": command.id,
                "actor_id": user.id,
                "current": current,
                "uploads": applied_ids,
                "upload_aliases": aliases,
                "reused": [
                    [m.name, m.workspace_id, originals[(m.workspace_id, m.name)]]
                    + ([m.as_name] if getattr(m, "as_name", None) else [])
                    for m in choice.materials
                ],
            }
            receipt.update(
                researchDecision=choice.model_dump(),
                researchSelection=selected,
                researchContext=context,
            )
            if choice.action == "clarify":
                receipt.update(clarificationRequest=enquiry, clarificationUploads=applied_ids)
        command.payload = receipt
        await db.commit()
    await turn_inputs.lock_inputs(db, session)
    await db.refresh(command)
    await db.refresh(session)
    await db.refresh(project)
    head = (await db.execute(turn_inputs.pending_inputs(sid).limit(1))).first()
    if not head or head[0].id != command.id or command.payload.get("routeClaim") != claim:
        return None
    await db.refresh(user)
    if not user.is_active:
        raise HTTPException(403, "Account is no longer active")
    await require_drive_access(db, user=user, project=project, session_id=sid)
    if (
        project.deletion_requested_at
        or session.archived_at
        or project.status == ProjectStatus.ARCHIVED
    ):
        raise HTTPException(409, "Research no longer active")
    if runtime.is_occupied(pid, sid) or runtime.paused_binding(pid, sid):
        command.payload = {**command.payload, "routeUntil": 0}
        await db.commit()
        return None
    if turn_inputs.deadline_expired(command.payload.get("researchDeadline")):
        return await _close_expired(db, session, command, lang)
    data = catalogue.read()
    if data["sessions"].get(sid, {}).get("workspace_id") != current:
        raise HTTPException(409, "Workspace changed during selection")
    if failure:
        return await finish_dialogue(
            db, session, command, _failure_message(failure, stage, lang), status="incomplete"
        )
    if fallback:
        active = (await resolve_session_role_bindings(db, user, session))[REASONING_ROLE]
        if not await recovery.authorized(db, user, active, fallback):
            command.payload = {**command.payload, "routeFailure": "ROUTE_CONTEXT_CHANGED"}
            return await finish_dialogue(
                db,
                session,
                command,
                _failure_message("ROUTE_CONTEXT_CHANGED", stage, lang),
                status="incomplete",
            )
    if choice.action in {"reply", "clarify"}:
        answer = (
            research_context.clarify(choice.text, candidates)
            if choice.action == "clarify"
            else choice.text
        )
        return await finish_dialogue(db, session, command, answer)
    if choice.action == "read":
        return await finish_dialogue(
            db,
            session,
            command,
            research_context.attribution(context, context["reference"], lang, enquiry),
        )
    if choice.action == "inspect":
        row = next(row for row in candidates if row["id"] == choice.workspace_id)
        return await finish_dialogue(
            db,
            session,
            command,
            say(
                {
                    "zh": "最近登记的研究信息（未核验实时作业）",
                    "en": "Last recorded study (live jobs not checked)",
                },
                lang,
            )
            + "\n"
            + " · ".join(
                str(row[k]) for k in ("title", "question", "revision", "verdict") if row.get(k)
            ),
        )
    switching = current and (choice.action != "use" or choice.workspace_id != current)
    if switching and (session.science_goal or {}).get("enabled"):
        return await finish_dialogue(
            db,
            session,
            command,
            say(
                {
                    "zh": "当前研究目标仍在执行，请先结束或暂停目标再切换。",
                    "en": "End or pause the current research goal before switching.",
                },
                lang,
            ),
        )
    try:
        workspace = await run_in_repository_thread(
            apply_choice,
            catalogue,
            sid,
            selected,
            choice,
            project.owner_id,
            lang,
            choice.title.strip() or text[:100],
        )
    except (SaidToAPerson, harness_module("core.materials").MaterialError) as exc:
        return await finish_dialogue(db, session, command, exc.said_in(lang), status="incomplete")
    session.git_branch = workspace.branch
    session.git_base_commit_sha = workspace.base_commit
    session.git_head_commit_sha = workspace.head_commit
    session.git_worktree_path = workspace.path
    session.platform_context_snapshot = build_platform_context_snapshot(
        project=project, session=session
    )
    if context.get("version") == 2:
        bound = session.platform_context_snapshot.get("researchWorkspace") or {}
        command.payload = {
            **command.payload,
            "researchContext": {**context, "destination": bound.get("id")},
        }
    await db.flush()
    return enquiry
