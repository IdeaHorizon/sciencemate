"""Canonical Research Session, driver, and membership endpoints."""

import asyncio
import json
import logging
import shutil
from pathlib import Path
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import refusals
from app.services.user_interface import Language, language_on_screen, readable_size, said_of, say
from app.auth import get_current_user
from app.config import settings
from app.core.logging import request_id_var
from app.database import get_db
from app.models.execution import Run, RunStatus, SessionMessage, SessionProjection
from app.services import turn_inputs
from app.services import science_goals
from app.models.user import User
from app.schemas.session import (
    ScienceGoalOut,
    ScienceGoalUpdate,
    SessionArchiveOut,
    SessionCreate,
    SessionForkRequest,
    SessionInterruptRequest,
    SessionMessagesOut,
    SessionNavigationListOut,
    SessionOut,
    SessionPauseRecovery,
    SessionUpdate,
    ResearchWorkspaceCreate,
    ResearchMigrationResolve,
    ResearchProjectDefaults,
)
from app.services.app_events import record_app_event
from app.services.project_repository import ProjectRepositoryError
from app.services.harness_contract import materials_module
from app.services.session_diagnostics import (
    arguments_for_session,
    known_secret_values,
    recent_activity,
)
from app.services import diagnostics_process, diagnostics_progress
from app.services.sse import BinaryDownload
from app.services.session_environment import current_environment
from app.services.sessions import (
    create_session,
    force_delete_session,
    fork_session,
    get_session,
    require_drive_access,
    require_capability,
    resume_stale_session,
    session_is_empty,
    session_navigation,
    session_response,
    set_session_model_backend,
)

router = APIRouter()
logger = logging.getLogger(__name__)


async def _initialize_research_catalogue(db: AsyncSession, project):
    from app.services.project_repository import get_project_repository
    repository = get_project_repository()
    paths = list((await db.scalars(select(SessionProjection.git_worktree_path).where(
        SessionProjection.project_id == str(project.id), SessionProjection.git_worktree_path.is_not(None)
    ))).all())
    await asyncio.to_thread(repository.initialize_project, project_id=str(project.id), name=project.name,
        description=project.description, research_domain=project.research_domain,
        owner_id=project.owner_id, recorded_paths=paths)
    return repository.workspace_catalogue(str(project.id))


@router.get("/{project_id}/workspaces")
async def list_research_workspaces(
    project_id: str, user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await require_capability(db, user, project_id, "view_session")
    from app.services.project_repository import get_project_repository
    repository = get_project_repository()
    root = repository.project_path(project_id)
    if not (root / ".git").exists():
        return {"activeWorkspaceId": "primary", "initialized": False,
                "workspaces": [{"id": "primary", "title": "Current research", "branch": "main"}],
                "migration": {}}
    catalogue = repository.workspace_catalogue(project_id)
    data = catalogue.read()
    return {"activeWorkspaceId": data.get("active", "primary"),
            "workspaces": list(data.get("workspaces", {}).values()),
            "profile": {"modelBackendId": data.get("profile", {}).get("model_backend_id")},
            "migration": data.get("migration", {})}


@router.put("/{project_id}/workspaces/profile")
async def update_research_defaults(
    project_id: str, payload: ResearchProjectDefaults, user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await require_capability(db, user, project_id, "manage_settings")
    from app.services.model_backends import get_visible_backend
    backend = await get_visible_backend(db, user, payload.model_backend_id)
    catalogue = await _initialize_research_catalogue(db, project)
    await asyncio.to_thread(catalogue.update_profile, {"model_backend_id": backend.id})
    return {"modelBackendId": backend.id}


@router.post("/{project_id}/workspaces", status_code=201)
async def create_research_workspace(
    project_id: str, payload: ResearchWorkspaceCreate, user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    project = await require_capability(db, user, project_id, "drive_session")
    try:
        catalogue = await _initialize_research_catalogue(db, project)
        data = await asyncio.to_thread(catalogue.ensure)
        return await asyncio.to_thread(catalogue.create, source_id=payload.source_workspace_id or data["active"],
                                title=payload.title)
    except (KeyError, ValueError, ProjectRepositoryError) as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={"zh": "无法更新研究工作区，请先完成当前写入，或核对保留的研究版本。", "en": "Could not update the workspace. Finish its current write or review the preserved versions."})) from exc


@router.post("/{project_id}/workspaces/{workspace_id}/activate")
async def activate_research_workspace(
    project_id: str, workspace_id: str, user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    await require_capability(db, user, project_id, "drive_session")
    from app.services.project_repository import get_project_repository
    try:
        return await asyncio.to_thread(get_project_repository().workspace_catalogue(project_id).activate, workspace_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=said_of(exc, lang, otherwise={"zh": "无法更新研究工作区，请先完成当前写入，或核对保留的研究版本。", "en": "Could not update the workspace. Finish its current write or review the preserved versions."})) from exc


@router.post("/{project_id}/workspaces/migration/resolve")
async def resolve_workspace_migration(
    project_id: str, payload: ResearchMigrationResolve, user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    await require_capability(db, user, project_id, "drive_session")
    from app.services.project_repository import get_project_repository
    try:
        return await asyncio.to_thread(get_project_repository().workspace_catalogue(project_id).resolve_conflict,
            payload.path, payload.source_workspace_id)
    except (ValueError, StopIteration, ProjectRepositoryError) as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={"zh": "无法更新研究工作区，请先完成当前写入，或核对保留的研究版本。", "en": "Could not update the workspace. Finish its current write or review the preserved versions."})) from exc

#: note 是给人看的一句话，不是正文。它进 `.ref` 指针，别让它变成隐藏正文通道。
_MAX_NOTE_CHARS = 500


def _too_large_detail(size_bytes: int, max_bytes: int, lang: Language) -> dict:
    """契约必须送到调用方：上限多少、超了走哪条路，都在报错里说全。

    前端读同一个 `maxBytes` 做选文件时的预检 —— 一个数字，两处使用，不会
    出现"后端调了上限、前端还按老数字放行"。
    """
    return {
        "code": "material_too_large",
        "message": say({
            "zh": "文件太大（{size}），单个文件不能超过 {limit}。"
                  "更大的数据集无需上传，请联系管理员把数据集挂载到这个项目。",
            "en": "The file is too large ({size}); a single file can be at most {limit}. "
                  "Larger datasets do not need uploading: ask your administrator to mount the "
                  "dataset for this project.",
        }, lang, size=readable_size(size_bytes), limit=readable_size(max_bytes)),
        "sizeBytes": size_bytes,
        "maxBytes": max_bytes,
    }


@router.get("/{project_id}/sessions", response_model=list[SessionOut] | SessionNavigationListOut)
async def list_sessions(
    project_id: str,
    include_archived: bool = Query(default=False, alias="includeArchived"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    view: Literal["full", "navigation"] = "full",
) -> list[dict] | dict:
    project = await require_capability(db, user, project_id, "view_session")
    query = select(SessionProjection).where(SessionProjection.project_id == project_id)
    if not include_archived:
        query = query.where(SessionProjection.lifecycle_status != "archived")
    sessions = list(
        (await db.execute(query.order_by(SessionProjection.updated_at.desc()))).scalars().all()
    )
    if view == "navigation":
        return {"items": await session_navigation(db, user=user, project=project, sessions=sessions)}
    return [
        await session_response(db, user=user, project=project, session=item) for item in sessions
    ]


@router.post("/{project_id}/sessions", response_model=SessionOut, status_code=201)
async def post_session(
    project_id: str,
    data: SessionCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await require_capability(db, user, project_id, "drive_session")
    session = await create_session(
        db,
        user=user,
        project=project,
        title=data.title,
        summary=data.summary,
        model_backend_id=data.model_backend_id,
        research_workspace_id=data.research_workspace_id,
        automatic_workspace=data.automatic_workspace,
    )
    response = await session_response(db, user=user, project=project, session=session)
    # A remote client may switch models as soon as it receives the 201.
    await db.commit()
    return response


@router.get("/{project_id}/sessions/{session_id}", response_model=SessionOut)
async def session_detail(
    project_id: str,
    session_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project, session = await get_session(db, user, project_id, session_id)
    result = await session_response(db, user=user, project=project, session=session)
    # Only an open live session needs samples. Lists and history never scan the process tree.
    view = result["executionView"]
    if view["phase"] == "alive" and view.get("runId") and not view.get("stopping"):
        from app.services.harness_sessions import harness_session_manager
        from app.services.run_observation import live_observation
        from app.services.user_interface import language_for

        view["observation"] = await live_observation(
            db, project_id=project_id, session_id=session_id, run_id=view["runId"]
        )
        view["resourceNotice"] = await harness_session_manager.resource_notice(
            project_id, session_id, view["runId"], language_for(user)
        )
    return {**result, "science_goal": await science_goals.read_goal(session, db=db)}


@router.get("/{project_id}/sessions/{session_id}/science-goal", response_model=ScienceGoalOut)
async def science_goal_detail(
    project_id: str,
    session_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _, session = await get_session(db, user, project_id, session_id)
    return await science_goals.read_goal(session, db=db)


@router.patch("/{project_id}/sessions/{session_id}/science-goal", response_model=ScienceGoalOut)
async def patch_science_goal(
    project_id: str,
    session_id: str,
    data: ScienceGoalUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
):
    project = await require_capability(db, user, project_id, "drive_session")
    session = await require_drive_access(db, user=user, project=project, session_id=session_id)
    return await science_goals.update_goal(
        db, session=session, user=user, project=project, data=data, lang=lang,
    )


@router.patch("/{project_id}/sessions/{session_id}", response_model=SessionOut)
async def patch_session(
    project_id: str,
    session_id: str,
    data: SessionUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await require_capability(db, user, project_id, "drive_session")
    _, session = await get_session(db, user, project_id, session_id)
    fields = data.model_dump(exclude_unset=True)
    # 后端 id 不能跟着 setattr 一起进去：那等于任何字符串都能写进会话，包括
    # 别的机构的后端。它要走 get_visible_backend 的可见性校验。
    backend_id = fields.pop("model_backend_id", None)
    for field, value in fields.items():
        setattr(session, field, value)
    if backend_id is not None:
        await set_session_model_backend(
            db, user=user, session=session, backend_id=backend_id
        )
    await db.flush()
    return await session_response(db, user=user, project=project, session=session)


@router.post("/{project_id}/sessions/{session_id}/archive", response_model=SessionArchiveOut)
async def archive_session(
    project_id: str,
    session_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """收起这个会话。**什么都没发生过的，直接删掉。**

    列表里最碍事的从来不是跑过的研究，是误建、开了没用、或者一开局就失败的
    空壳。归档它们只是把垃圾换个地方堆着。所以这里合成一个动作：有账要算的
    归档（记录一条不少），没账可算的直接消失。

    "空"的判据只有 `session_is_empty` 一处 —— 删除端点用的也是它。前端不
    自己去数消息条数：那等于把判据抄第二份，两份迟早不一样。
    """
    project = await require_capability(db, user, project_id, "drive_session")
    _, session = await get_session(db, user, project_id, session_id)
    if await session_is_empty(db, session_id):
        await db.delete(session)
        await db.flush()
        return {"outcome": "deleted", "session": None}
    session.lifecycle_status = "archived"
    session.archived_at = datetime.now(UTC)
    await db.flush()
    return {
        "outcome": "archived",
        "session": await session_response(db, user=user, project=project, session=session),
    }


@router.post("/{project_id}/sessions/{session_id}/restore", response_model=SessionOut)
async def restore_session(
    project_id: str,
    session_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """恢复已归档会话，使其重新回到活跃列表。"""
    project = await require_capability(db, user, project_id, "drive_session")
    _, session = await get_session(db, user, project_id, session_id)
    session.lifecycle_status = "active"
    session.archived_at = None
    await db.flush()
    return await session_response(db, user=user, project=project, session=session)


@router.post("/{project_id}/sessions/{session_id}/fork", response_model=SessionOut, status_code=201)
async def post_fork_session(
    project_id: str,
    session_id: str,
    data: SessionForkRequest | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """从现有会话分叉出一个独立研究分支与新会话（复制历史消息，原会话保持不变）。"""
    project = await require_capability(db, user, project_id, "drive_session")
    _, source = await get_session(db, user, project_id, session_id)
    req = data or SessionForkRequest()
    forked = await fork_session(
        db,
        user=user,
        project=project,
        source_session=source,
        title=req.title,
        fork_workspace=req.fork_workspace,
    )
    return await session_response(db, user=user, project=project, session=forked)


@router.delete("/{project_id}/sessions/{session_id}", status_code=204)
async def delete_empty_session(
    project_id: str,
    session_id: str,
    force: bool = Query(default=False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> Response:
    await require_capability(db, user, project_id, "drive_session")
    _, session = await get_session(db, user, project_id, session_id)
    if not force:
        if not await session_is_empty(db, session_id):
            raise HTTPException(
                status_code=409,
                detail=say({"zh": "只能删除空会话，其他会话请归档",
                            "en": "Only an empty Session may be deleted; archive it instead"}, lang),
            )
        await db.delete(session)
        await db.flush()
        return Response(status_code=204)
    await force_delete_session(db, project_id=project_id, session=session)
    return Response(status_code=204)


@router.get(
    "/{project_id}/sessions/{session_id}/messages",
    response_model=SessionMessagesOut,
    response_model_exclude_unset=True,
)
async def session_messages(
    project_id: str,
    session_id: str,
    after_sequence: int = Query(default=0, ge=0, alias="afterSequence"),
    limit: int = Query(default=200, ge=1, le=500),
    latest: bool = False,
    before_sequence: int | None = Query(default=None, ge=1, alias="beforeSequence"),
    watch: list[str] | None = Query(default=None, max_length=64),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await get_session(db, user, project_id, session_id)
    backwards = latest or before_sequence is not None
    query = select(SessionMessage).where(
        SessionMessage.session_id == session_id,
        SessionMessage.sequence > after_sequence,
    )
    if before_sequence is not None:
        query = query.where(SessionMessage.sequence < before_sequence)
    order = SessionMessage.sequence.desc() if backwards else SessionMessage.sequence
    items = list((await db.scalars(query.order_by(order).limit(limit + int(backwards)))).all())
    extras = {}
    pending = []
    if backwards:
        extras["hasOlder"] = len(items) > limit
        items = items[:limit][::-1]
        # A queued input can predate the visible transcript. It must still be
        # available for withdrawal, but must not move either pagination cursor.
        if latest and extras["hasOlder"]:
            pending = list((await db.scalars(
                turn_inputs.pending_inputs(session_id)
                .with_only_columns(SessionMessage)
                .where(
                    SessionMessage.session_id == session_id,
                    SessionMessage.sequence < items[0].sequence,
                )
            )).all())

    # Promotions can change both status and sequence. A forward cursor alone
    # cannot observe withdrawal or delivery. Never echo old message bodies here.
    watched = []
    if watch:
        watched = (await db.execute(
            select(SessionMessage.id, SessionMessage.command_id, SessionMessage.sequence, SessionMessage.run_id)
            .where(
                SessionMessage.session_id == session_id,
                SessionMessage.role == "user",
                SessionMessage.command_id.in_(watch),
            )
        )).all()
    visible = [*items, *pending]
    actor_ids = {item.actor_user_id for item in visible if item.actor_user_id}
    actors = {
        actor.id: actor
        for actor in (await db.execute(select(User).where(User.id.in_(actor_ids)))).scalars().all()
    }
    command_ids = {item.command_id for item in visible if item.command_id and item.role == "user"}
    command_ids.update(row.command_id for row in watched)
    statuses, retries = await turn_inputs.message_statuses(db, session_id, command_ids)
    payload = []
    for item in visible:
        actor = actors.get(item.actor_user_id)
        payload.append(
            {
                "id": item.id,
                "sessionId": item.session_id,
                "sequence": item.sequence,
                "role": item.role,
                "content": item.content,
                "actor": ({"id": actor.id, "displayName": actor.display_name} if actor else None),
                "actorUserId": item.actor_user_id,
                "commandId": item.command_id,
                "inputStatus": statuses.get(item.command_id) if item.role == "user" else None,
                **({"routeRetry": retries[item.command_id]} if item.command_id in retries else {}),
                "runId": item.run_id,
                "offerId": item.offer_id,
                "createdAt": item.created_at,
            }
        )
    if pending:
        extras["pendingItems"] = payload[len(items):]
    if watch:
        extras["updates"] = [
            {
                "id": row.id,
                "commandId": row.command_id,
                "sequence": row.sequence,
                "runId": row.run_id,
                "inputStatus": statuses.get(row.command_id),
                **({"routeRetry": retries[row.command_id]} if row.command_id in retries else {}),
            }
            for row in watched
        ]
    return {
        "items": payload[:len(items)],
        "nextAfterSequence": items[-1].sequence if items else after_sequence,
        **extras,
    }


@router.get("/{project_id}/sessions/{session_id}/diagnostics")
async def session_diagnostics(
    project_id: str,
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db), lang: Language = Depends(language_on_screen),
) -> Response:
    """收集指定的会话运行记录、环境状态和关联的后端日志。

    工具输出和对话仅允许有 drive_session 权限的人下载。
    生成和脱敏在独立可终止进程，取消后收敛原进程；同一时间只生成一个。
    未完成脱敏不交付，原进程未确认退出不释放容量。科研执行不依赖诊断导出。
    """
    return await _download_diagnostics(
        db, user, project_id, session_id, request, lang, summary_only=False
    )


@router.get("/{project_id}/sessions/{session_id}/diagnostics/summary")
async def session_diagnostics_summary(
    project_id: str, session_id: str, request: Request,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> Response:
    # A distinct path ensures an older server cannot silently return a full ZIP
    # to someone who asked for metadata only.
    return await _download_diagnostics(
        db, user, project_id, session_id, request, lang, summary_only=True
    )


async def _download_diagnostics(
    db: AsyncSession, user: User, project_id: str, session_id: str,
    request: Request, lang: Language, *, summary_only: bool,
) -> Response:
    # This is a read. Check both permissions, without taking an active-session
    # write lock for the duration of the export or having to restore an archive.
    _, session = await get_session(db, user, project_id, session_id)
    await require_capability(db, user, project_id, "drive_session")
    if request.headers.get("accept") == diagnostics_progress.MEDIA_TYPE:
        return BinaryDownload(
            _diagnostics_stream(db, project_id, session_id, session, lang, summary_only),
            media_type=diagnostics_progress.MEDIA_TYPE,
        )
    return await _build_diagnostics_response(
        db, project_id, session_id, session, request, lang, summary_only=summary_only
    )


# The same existing one-slot API capacity follows the actual physical owner.
_DIAGNOSTICS_SLOT = diagnostics_process.SLOT


class _DiagnosticsFileResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Generation has already ended. Also clean on a disconnected
            # download, where a success-only BackgroundTask would not run.
            shutil.rmtree(Path(self.path).parent, ignore_errors=True)


def _diagnostics_error(code: str, lang: Language, *, summary_only: bool) -> HTTPException:
    logger.warning("Diagnostics export failed code=%s scope=%s",
                   code, "summary" if summary_only else "detailed")
    if code == "diagnostics_storage_full":
        message = say(
            {
                "zh": "生成诊断包的机器磁盘空间不足，请清理空间后重试。",
                "en": "Free up disk space on the machine generating the archive and try again.",
            },
            lang,
        )
    elif code in ("diagnostics_storage_denied", "diagnostics_temp_unavailable"):
        message = say(
            {
                "zh": "无法写入诊断包，请检查临时目录权限。",
                "en": "Could not write the archive. Check temporary folder permissions.",
            },
            lang,
        )
    elif code == "diagnostics_input_limit" and not summary_only:
        message = say(
            {
                "zh": "打包进程收到的诊断信息过大，请改用「下载诊断摘要」。",
                "en": "The diagnostics input is too large. Choose Diagnostics summary.",
            },
            lang,
        )
    elif code == "diagnostics_input_limit":
        message = say(
            {
                "zh": "诊断信息超过打包进程的输入上限，请将错误码反馈给支持人员。",
                "en": "The diagnostics input limit was exceeded. "
                "Share the error code with support.",
            },
            lang,
        )
    else:
        message = say(
            {
                "zh": "打包未完成。请重试，若仍失败请反馈错误码和请求编号。",
                "en": "The export did not finish. "
                "Retry or share the code and request ID with support.",
            },
            lang,
        )
    return HTTPException(
        status_code=503,
        detail={"code": code, "message": message, "request_id": request_id_var.get()},
        headers={"Retry-After": "30"},
    )


async def _diagnostics_stream(db, project_id, session_id, session, lang, summary_only):
    """One request owns the build, progress and ZIP. No resumable download token."""
    latest = ("preparing", 0.0)

    def update(stage, percent):
        nonlocal latest
        latest = (stage, percent)

    def frame(kind, **fields):
        return (json.dumps({"type": kind, **fields}, separators=(",", ":")) + "\n").encode()

    task = asyncio.create_task(_build_diagnostics_response(
        db, project_id, session_id, session, None, lang,
        summary_only=summary_only, on_progress=update,
    ))
    try:
        # A short progress line also keeps forwards alive during a long native
        # compression call. Only a verified completion may start binary data.
        while not task.done():
            yield frame("progress", stage=latest[0], percent=latest[1])
            await asyncio.wait({task}, timeout=0.4)
        try:
            response = task.result()
        except HTTPException as exc:
            yield frame("error", status=exc.status_code, detail=exc.detail)
            return
        except Exception:
            error = _diagnostics_error("diagnostics_worker_failed", lang, summary_only=summary_only)
            yield frame("error", status=error.status_code, detail=error.detail)
            return
        path = Path(response.path)
        with path.open("rb") as archive:
            yield frame("zip", filename=response.filename, size=path.stat().st_size)
            while chunk := await asyncio.to_thread(archive.read, 256 * 1024):
                yield chunk
    finally:
        if not task.done():
            task.cancel()
        # The worker may have finished between our last yield and cancellation.
        # This stream, rather than FileResponse.__call__, owns successful output.
        result, = await asyncio.gather(task, return_exceptions=True)
        if isinstance(result, FileResponse):
            shutil.rmtree(Path(result.path).parent, ignore_errors=True)


async def _build_diagnostics_response(
    db: AsyncSession, project_id: str, session_id: str, session, request: Request | None,
    lang: Language, *, summary_only: bool, on_progress=None,
) -> FileResponse:
    if not diagnostics_process.acquire_slot():
        raise HTTPException(
            status_code=429,
            detail=say({"zh": "正在生成另一个诊断包，请稍后再试。",
                        "en": "Another diagnostics bundle is being prepared; download again once it finishes."},
                       lang),
            headers={"Retry-After": "30"},
        )
    handed_to_owner = False
    bundle = None
    ready_to_deliver = False

    async def listen_for_disconnect():
        # A continuously awaited receive also works through BaseHTTPMiddleware;
        # Request.is_disconnected's immediately-cancelled peek may not.
        while (await request.receive()).get("type") != "http.disconnect":
            pass

    # BinaryDownload owns its receive loop. Direct ZIP clients use this one.
    disconnected = asyncio.create_task(listen_for_disconnect()) if request else None

    async def client_disconnected():
        return disconnected is not None and disconnected.done()

    try:
        secrets = await known_secret_values(db)
        try:
            timeline = await recent_activity(db, session)
        except Exception as exc:
            # A missing projection must not prevent collecting worker files.
            logger.warning("Diagnostics timeline unavailable (%s)", type(exc).__name__)
            timeline = {"unavailable": True}
        facts = {
            "lifecycle_status": session.lifecycle_status,
            "created_at": session.created_at,
            "updated_at": session.updated_at,
            "model_backend_id": session.model_backend_id,
        }
        # 只提取与诊断相关的字段，环境探测失败时仍可导出。
        try:
            environment = await current_environment(db, project_id=project_id, session_id=session_id)
        except Exception as exc:  # noqa: BLE001 —— 环境报告读不出不该让人拿不到诊断包
            environment = {"unavailable": type(exc).__name__}
        arguments = arguments_for_session(
            project_id=project_id,
            session_id=session_id,
            session_facts=facts,
            session_created_at=session.created_at,
            secrets=secrets,
            environment=environment,
            timeline=timeline,
            request_id=request_id_var.get(),
            summary_only=summary_only,
        )
        # Release the read transaction before starting potentially long work.
        await db.close()
        if disconnected is not None and disconnected.done():
            raise diagnostics_process.DiagnosticsUnavailable("diagnostics_client_disconnected")
        handed_to_owner = True
        bundle = await diagnostics_process.build_isolated(
            arguments, is_disconnected=client_disconnected, on_progress=on_progress,
        )
        response = _DiagnosticsFileResponse(
            bundle.path, media_type="application/zip", filename=bundle.filename,
            headers={"Cache-Control": "no-store"},
        )
        ready_to_deliver = True
    except diagnostics_process.DiagnosticsUnavailable as exc:
        raise _diagnostics_error(exc.code, lang, summary_only=summary_only) from None
    finally:
        if not handed_to_owner:
            _DIAGNOSTICS_SLOT.release()
        if bundle is not None and not ready_to_deliver:
            shutil.rmtree(bundle.path.parent, ignore_errors=True)
        if disconnected is not None:
            disconnected.cancel()
            try:
                await asyncio.gather(disconnected, return_exceptions=True)
            except BaseException:
                if bundle is not None:
                    shutil.rmtree(bundle.path.parent, ignore_errors=True)
                raise
    return response


@router.post("/{project_id}/sessions/{session_id}/interrupt", response_model=dict)
async def interrupt_session(
    project_id: str,
    session_id: str,
    data: SessionInterruptRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    project = await require_capability(db, user, project_id, "drive_session")
    _, session = await get_session(db, user, project_id, session_id)
    await require_drive_access(db, user=user, project=project, session_id=session_id)
    text = data.text.strip()
    if not text:
        raise HTTPException(422, "Input is empty")
    target = turn_inputs.InputTarget(mode="steer", run_id=data.run_id) if data.run_id else None
    admitted = await turn_inputs.admit(
        db, session, user, text, steer_only=True, target=target, input_id=data.input_id
    )
    ack = admitted.receipt()
    if ack["status"] == "unconfirmed":
        raise HTTPException(
            504,
            detail={
                "code": "harness_control_timeout",
                "delivery": "unconfirmed",
                "safeToResubmit": False,
                "messageId": admitted.message.id,
            },
        )
    if ack["status"] == "unused":
        raise HTTPException(
            409,
            detail={
                "code": "execution_conflict",
                "messageId": admitted.message.id,
                "message": say(
                    {
                        "zh": "当前没有正在运行的执行可以接收这条补充。",
                        "en": "No current execution can accept this input.",
                    },
                    lang,
                ),
            },
        )
    return {"status": "delivered", "deliveredAt": ack["deliveredAt"], "messageId": ack["messageId"]}


@router.post("/{project_id}/sessions/{session_id}/queued-inputs/{command_id}/interject")
async def interject_queued_input(
    project_id: str,
    session_id: str,
    command_id: str,
    run_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, session = await get_session(db, user, project_id, session_id)
    await require_drive_access(db, user=user, project=project, session_id=session_id)
    return await turn_inputs.interject_queued(db, session, user, command_id, run_id)


@router.delete("/{project_id}/sessions/{session_id}/queued-inputs/{command_id}", status_code=204)
async def withdraw_queued_input(
    project_id: str,
    session_id: str,
    command_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project, session = await get_session(db, user, project_id, session_id)
    await require_drive_access(db, user=user, project=project, session_id=session_id)
    await turn_inputs.withdraw(db, session, user, command_id)
    return Response(status_code=204)


@router.post("/{project_id}/sessions/{session_id}/pause-recovery", response_model=dict)
async def recover_session_pause(
    project_id: str, session_id: str, data: SessionPauseRecovery,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
) -> dict:
    project = await require_capability(db, user, project_id, "drive_session")
    _, abandoned = await resume_stale_session(
        db, user=user, project=project, session_id=session_id, recovery_id=data.recovery_id,
    )
    await db.commit()
    return {"status": "recovered", "runId": abandoned[0]}


@router.post("/{project_id}/sessions/{session_id}/completions/{run_id}/resume", response_model=dict)
async def resume_completion(
    project_id: str, session_id: str, run_id: str,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    from app.services.harness_sessions import HarnessSessionError, harness_session_manager

    project = await require_capability(db, user, project_id, "drive_session")
    await get_session(db, user, project_id, session_id)
    await require_drive_access(db, user=user, project=project, session_id=session_id)
    run = await db.scalar(select(Run).where(
        Run.id == run_id, Run.project_id == project_id, Run.session_id == session_id))
    if run is None:
        raise HTTPException(status_code=404, detail=say({"zh": "此会话中没有该运行。", "en": "Run not found in this Session."}, lang))
    receipt = (run.summary or {}).get("completion") or {}
    if run.status != RunStatus.SUSPENDED.value or not receipt.get("runtimeRunId"):
        raise HTTPException(status_code=409, detail=say({"zh": "该运行目前没有等待恢复的交付。", "en": "This run has no suspended delivery."}, lang))
    try:
        await harness_session_manager.resume_completion(
            project_id=project_id, session_id=session_id, run_id=receipt["runtimeRunId"])
    except (ValueError, HarnessSessionError) as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={
            "zh": "暂时无法继续该运行，请刷新状态或先恢复原运行时。",
            "en": "Could not continue. Refresh the status or restore the original runtime first."})) from exc
    return {"status": "accepted", "runId": run_id}


@router.post("/{project_id}/sessions/{session_id}/files", response_model=dict, status_code=201)
async def add_file_to_session(
    project_id: str,
    session_id: str,
    file: UploadFile = File(...),
    note: str = Form(default=""),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db), lang: Language = Depends(language_on_screen),
) -> dict:
    """把用户交来的一份文件放进**这个会话的工作区**并提交指针。

    这是平台上传文件的**唯一**入口。它取代了两条各自只覆盖一半场景的老路：

      · 会话附件（`.research/runtime/attachments/`，gitignored、只此会话、无
        出处）—— agent 在别的会话里读不到，publish 也带不走。
      · 项目材料（直接 commit canonical main）—— **已存在的会话**读不到，
        因为那些分支早就分出去了。用户在会话里传文件，正好落进这个缺口。

    自动选区会话先将原件暂存到项目字节池，在消息确定目标后写入该研究。
    固定工作区会话的文件直接写入这个 worktree 的 `sources/<名字>`
    这个真实文件，agent 下一轮就能 `read_file`，sandbox 里同路径可见；要跨
    会话复用就 publish，和其它任何改动同一条路。

    字节按内容寻址存在项目的字节池里，Git 只跟踪一份 `.ref` 指针（见
    `core/materials`）—— 所以这里没有"多大的文件走哪条路"的分档，只有一条
    上限 `settings.material_max_bytes`。
    """
    project = await require_capability(db, user, project_id, "drive_session")
    _, session = await get_session(db, user, project_id, session_id)
    await require_drive_access(db, user=user, project=project, session_id=session_id)

    if not file.filename:
        raise HTTPException(status_code=422, detail=say(
            {"zh": "文件缺少文件名，请重新选择文件。",
             "en": "The file has no name. Choose the file again."}, lang))
    staged = bool((session.platform_context_snapshot or {}).get("automaticWorkspace"))
    if not staged and not session.git_worktree_path:
        raise HTTPException(status_code=409, detail=say(
            {"zh": "这个会话还没有工作区，无法上传文件", "en": "This Session has no Git worktree"}, lang))

    # 粗筛在 `RequestBodyCapMiddleware`（读 body 之前，按 Content-Length）；
    # 这里是**精确**判据：流式计数，一个字节都不含 multipart 边界。
    maximum = settings.material_max_bytes

    from app.services.project_repository import (
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    # `core` 走契约取，不写模块顶部的 `from core import ...` —— App Server 进程里
    # `core` 不在 import path 上（部署 cwd 是 platform/backend），而 pytest 会把
    # 仓库根加进去：顶层 import 在测试里全绿、在真部署上进程直接起不来。
    materials = materials_module()
    repository = get_project_repository()
    try:
        reference, receipt = await asyncio.to_thread(
            repository.stage_material if staged else repository.add_session_material,
            project_id,
            session_id,
            filename=file.filename,
            stream=file.file,
            uploaded_by=str(user.id),
            note=note.strip()[:_MAX_NOTE_CHARS],
            max_bytes=maximum,
        )
    except materials.MaterialTooLargeError as exc:
        raise HTTPException(
            status_code=413, detail=_too_large_detail(exc.size_bytes, exc.max_bytes, lang)
        ) from exc
    # 材料的这几种拒绝是 harness `core.materials` 说的，两种语言它自己都写了（`MaterialError.en`）。
    except materials.MaterialNameConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "material_name_conflict", "message": exc.said_in(lang)},
        ) from exc
    except materials.MaterialError as exc:
        raise HTTPException(status_code=422, detail=exc.said_in(lang)) from exc
    except ProjectRepositoryError as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={
            "zh": "文件上传失败，请稍后重试。",
            "en": "Could not upload the file. Try again later."})) from exc

    commit = None if staged else receipt
    if commit is not None:
        session.git_head_commit_sha = commit

    # 上传是时间线上的一件事，不是草稿框里的一行字。老实现把「📎 附件：路径」
    # 塞进用户的输入草稿 —— 用户一删就没人知道这文件存在过，而模型全靠那行字。
    await record_app_event(
        db,
        session_id=session_id,
        kind="material.added",
        payload={
            "name": reference.name,
            "path": reference.path,
            "absolutePath": "" if staged else str(reference.absolute_path),
            "staged": staged,
            "sha256": reference.sha256,
            "sizeBytes": reference.size_bytes,
            "actorId": str(user.id),
            "note": reference.note,
        },
        dedupe_key=f"material:{session_id}:{reference.sha256}:{reference.name}",
    )
    return {
        "name": reference.name,
        "path": reference.path,
        "absolutePath": "" if staged else str(reference.absolute_path),
        "staged": staged,
        **({"uploadId": receipt} if staged else {}),
        "sha256": reference.sha256,
        "sizeBytes": reference.size_bytes,
        "commitSha": commit,
        "committed": commit is not None,
    }


@router.post("/{project_id}/sessions/{session_id}/undo", response_model=dict)
async def undo_last_session_write(
    project_id: str,
    session_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    """撤销本会话最近一次写。

    用 Git revert，不是"从备份恢复那个文件"：一次操作往往同时写产物、索引、
    账本，单独回滚一个文件会造出从未存在过的状态。而且本仓的规矩是"撤销 =
    留痕的反向操作，不是删除" —— revert 生成新 commit，历史完整。

    冻结产物不许回滚（预注册防篡改）。
    """
    from app.services.project_repository import get_project_repository, run_in_repository_thread

    project = await require_capability(db, user, project_id, "drive_session")
    await get_session(db, user, project_id, session_id)
    await require_drive_access(db, user=user, project=project, session_id=session_id)
    try:
        return await run_in_repository_thread(
            get_project_repository().revert_last_session_commit,
            project_id=project_id, session_id=session_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={
            "zh": "撤销失败，请稍后重试。", "en": "Could not undo. Try again later."})) from exc


@router.post("/{project_id}/projects-dreaming/skip", response_model=dict)
async def skip_project_dreaming(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    """跳过本次 dreaming（KB 整理）。下次触发条件满足时会重新 mark。

    这是**项目级**的，不属于某个会话 —— dreaming 整理的是整个项目的 KB。
    """
    from app.services.harness_contract import (
        HarnessContractUnavailable,
        dreaming_scheduler,
    )

    await require_capability(db, user, project_id, "drive_session")
    try:
        dreaming_scheduler().clear_pending(project_id)
    except HarnessContractUnavailable as exc:
        raise HTTPException(status_code=503, detail=said_of(exc, lang, otherwise={
            "zh": "无法跳过本次知识库整理：执行环境不可用。",
            "en": "Could not skip this knowledge base tidy-up: the execution environment is unavailable."},
        )) from exc
    return {"status": "skipped"}


@router.post("/{project_id}/sessions/{session_id}/reset", response_model=dict)
async def reset_session_conversation(
    project_id: str,
    session_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    """清对话历史。**memory / KB / 产物一律不动。**

    只在空闲时可用（和 CLI 同一条约束）：清的是正在被使用的对话，跑轮中清
    等于把 agent 的记忆从它手里抽走。

    用途：上下文被一段跑偏的讨论污染时，重开一段而不丢已经沉淀下来的东西。
    """
    from app.services.harness_sessions import (
        HarnessSessionError,
        harness_session_manager,
    )

    project = await require_capability(db, user, project_id, "drive_session")
    await get_session(db, user, project_id, session_id)
    await require_drive_access(db, user=user, project=project, session_id=session_id)
    try:
        return await harness_session_manager.reset_conversation(project_id, session_id)
    except HarnessSessionError as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={
            "zh": "清空上下文失败，请稍后重试。", "en": "Could not clear the context. Try again later."})) from exc










