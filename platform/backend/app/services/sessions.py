"""Transactional Research Session, driver lease, and membership services."""

from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import set_committed_value

from app.config import settings
from app.services import execution_view as _view
from app.services import run_liveness as _liveness
from app.models.artifact import ArtifactVersion
from app.models.execution import (
    ASSERTS_ACTIVE_WORK,
    AWAITING_HUMAN_RUN_STATUSES,
    PARKED_WAITING_FOR_HUMAN,
    TERMINAL_RUN_STATUSES,
    Command,
    Decision,
    DecisionStatus,
    ExecutionEvent,
    RunAttempt,
    RunStatus,
    Run,
    SessionMessage,
    SessionProjection,
)
from app.models.model_backend import ModelBackendConfig
from app.models.project import Project
from app.models.user import User
from app.services.user_interface import language_for as _language_for
from app.services import refusals as _refusals
from app.services.say import say as _say, said_of
from app.policies import PROJECT_ROLE_CAPABILITIES, has_project_capability
from app.services.model_backends import effective_backend, get_visible_backend
from app.services.research_settings import (
    effective_research_settings,
    research_settings_snapshot,
)

#: 新建会话时的占位标题。前端按界面语言起（`t({ zh: "新的研究", en: "New research" })`），所以两种
#: 语言都得在这里 —— 以前只有英文，中文界面新建的会话标题是「新的研究」，被当成人挑过的名字：
#: 既不换成第一句话，也不自动命名（11-04 点出来的）。`test_session_title_is_a_name_not_a_prefix`
#: 扫前端新建会话用的标题，少一个就红。
PLACEHOLDER_SESSION_TITLES = frozenset(
    {"New conversation", "New research", "New research Session", "新的研究"}
)

# 跨进程线协议：harness 把「这一次呈递」整份挂在 pause 事件的这个键下
# （core/decision_offer.py 的 PAUSE_OFFER_KEY）。backend 不 import harness 包
# （独立进程、独立 venv —— 这里曾直接 import，把整个 backend 弄挂了），所以
# 像 HTTP header 名一样在边界两侧各写一次字面量；两侧一致由
# tests/test_offer_survives_the_whole_pipe.py 机械钉住。
PAUSE_OFFER_KEY = "offer"


MECHANICAL_TITLE_MAX_CHARS = 80


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def build_platform_context_snapshot(
    *, project: Project, session: SessionProjection | None
) -> dict:
    """Build the small authoritative context frozen for one Session."""
    # 基线是**一个 git 提交**。从前这里是 project_revisions 的一行 id ——
    # 而那行自己也只是 git head 的一份拷贝（RFC X1）。
    workspace_context = None
    automatic = False
    base_commit = session.git_head_commit_sha if session is not None else None
    if session is not None:
        from app.services.project_repository import get_project_repository
        repository = get_project_repository()
        if (repository.project_path(str(project.id)) / ".git").is_dir():
            data = repository.workspace_catalogue(str(project.id)).read()
            binding = data.get("sessions", {}).get(session.session_id, {})
            automatic = session.session_id in data.get("automatic", {})
            workspace_id = binding.get("workspace_id") if automatic else binding.get("workspace_id", data.get("active", "primary"))
            workspace_context = None if not workspace_id else {"id": workspace_id, "branch": session.git_branch,
                "currentCommitSha": base_commit, "publishedCommitSha": session.git_base_commit_sha,
                "migrationConflicts": [c["path"] for c in data.get("migration", {}).get("conflicts", [])]}
    return {
        "version": 2,
        "project": {"id": str(project.id), "name": project.name},
        "baseCommitSha": base_commit or None,
        "researchWorkspace": workspace_context,
        **({"automaticWorkspace": True} if automatic else {}),
    }


async def session_is_empty(db: AsyncSession, session_id: str) -> bool:
    """这个会话有没有发生过任何事 —— 归档与删除**共用**的那一个判据。

    两处各写一遍的话，"空"迟早在两边长成两个意思（其中一边还会先漂）。
    """
    for statement in (
        select(func.count()).select_from(SessionMessage).where(
            SessionMessage.session_id == session_id
        ),
        select(func.count()).select_from(Run).where(Run.session_id == session_id),
    ):
        if await db.scalar(statement):
            return False
    return True


async def set_session_model_backend(
    db: AsyncSession,
    *,
    user: User,
    session: SessionProjection,
    backend_id: str,
) -> ModelBackendConfig:
    """Select the model resolved at each subsequent provider request.

    Immutable project context carries no model copy. Request transcripts carry
    the actual binding; a long run may legitimately use several models.
    """
    backend = await get_visible_backend(db, user, backend_id)
    if backend.is_enabled is False:
        raise HTTPException(
            status_code=409,
            detail=_say(
                {"zh": "这个模型连接已停用，请先启用或切换其他模型。",
                 "en": "This model connection is disabled. Enable it or choose another model."},
                _language_for(user),
            ),
        )
    session.model_backend_id = backend.id
    await db.flush()
    return backend


def mechanical_session_title(message: str) -> str:
    """把第一条消息机械截成一个标题。

    只有这一个定义。此前有两份：这里截 80 带省略号，`chat.py` 建会话时截 300
    原样存 —— 于是"这个标题是不是机器起的"没有可判的依据，两边各自演化。
    """
    title = " ".join(message.split())
    if not title:
        return ""
    if len(title) <= MECHANICAL_TITLE_MAX_CHARS:
        return title
    return f"{title[: MECHANICAL_TITLE_MAX_CHARS - 3].rstrip()}..."


def machine_made_title_forms(first_message: str) -> set[str]:
    """平台**已知会产出**的标题形态，逐字。

    两种，不是一种：`mechanical_session_title`（收敛空白、80 字符、带省略号），
    以及建会话时那条更老的路径留下的裸截断（`message.strip()[:300]`，既不收敛
    空白也不加省略号）。库里两种都大量存在 —— 只认一种，另一种就会被当成"人
    挑的标题"永远不动，而那恰好是绝大多数存量会话的样子。
    """
    stripped = first_message.strip()
    return {
        form
        for form in (mechanical_session_title(first_message), stripped[:300])
        if form
    }


def session_title_is_machine_made(session: SessionProjection, first_message: str) -> bool:
    """这个标题是平台自己起的，还是人挑的？

    **现算，不落字段**。存一个 `title_source` 就是把判决写进库里：规则一改
    （比如截断长度变了），库里那份标记立刻和事实对不上，而且不报错。判据本身
    是机械可判的 —— 标题要么还是占位符，要么逐字等于平台某条路径产出的截断，
    两者都只可能是平台写的；除此之外一律当人挑过，不碰。

    自动命名写进去之后，标题不再等于任何一种机械形态，这个函数自然返回
    False ——"只命名一次"不需要额外的标记来保证。反过来，命名失败留下的仍是
    机械标题，下一轮会自己再试。
    """
    current = (session.title or "").strip()
    if current in PLACEHOLDER_SESSION_TITLES:
        return True
    return bool(current) and current in machine_made_title_forms(first_message)


def set_session_title_from_first_message(session: SessionProjection, message: str) -> bool:
    """Replace only known placeholder titles with a bounded first-message title."""
    if session.title not in PLACEHOLDER_SESSION_TITLES:
        return False
    title = mechanical_session_title(message)
    if not title:
        return False
    session.title = title
    return True


async def require_capability(
    db: AsyncSession, user: User, project_id: str, capability: str
) -> Project:
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail=_say(_refusals.PROJECT_NOT_FOUND, _language_for(user)))
    if not await has_project_capability(db, user, project, capability):
        raise HTTPException(status_code=403, detail=_say(_refusals.missing_capability(capability),
                                                         _language_for(user)))
    return project


async def get_session(
    db: AsyncSession, user: User, project_id: str, session_id: str
) -> tuple[Project, SessionProjection]:
    project = await require_capability(db, user, project_id, "view_session")
    session = await db.scalar(
        select(SessionProjection).where(
            SessionProjection.session_id == session_id,
            SessionProjection.project_id == project_id,
        )
    )
    if not session:
        raise HTTPException(status_code=404, detail=_say(_refusals.SESSION_NOT_FOUND, _language_for(user)))
    return project, session


async def effective_capabilities(
    db: AsyncSession, user: User, project: Project, *, api_names: bool = False
) -> list[str]:
    capabilities = [
        capability
        for capability in sorted(
            {item for capabilities in PROJECT_ROLE_CAPABILITIES.values() for item in capabilities}
        )
        if await has_project_capability(db, user, project, capability)
    ]
    if not api_names:
        return capabilities
    aliases = {
        "view_session": "view",
        "drive_session": "drive",
        "publish_changes": "publish",
        "review_decision": "resolve",
        "manage_members": "manage_members",
        "manage_resources": "manage_resources",
        "manage_settings": "manage_settings",
    }
    return [aliases[item] for item in capabilities]


async def create_session(
    db: AsyncSession,
    *,
    user: User,
    project: Project,
    title: str,
    summary: str | None,
    model_backend_id: str | None,
    research_workspace_id: str | None = None,
    automatic_workspace: bool = False,
) -> SessionProjection:
    if not await has_project_capability(db, user, project, "drive_session"):
        raise HTTPException(status_code=403, detail=_say(_refusals.missing_capability("drive_session"), _language_for(user)))
    from app.services.project_repository import get_project_repository, ProjectRepositoryError, run_in_repository_thread
    repository = get_project_repository()
    previous = list((await db.scalars(select(SessionProjection).where(
        SessionProjection.project_id == str(project.id)
    ))).all())
    previous_paths = [session.git_worktree_path for session in previous if session.git_worktree_path]
    try:
        repository_status = await run_in_repository_thread(repository.initialize_project,
            project_id=str(project.id), name=project.name, description=project.description,
            research_domain=project.research_domain, owner_id=project.owner_id, recorded_paths=previous_paths,
        )
    except ProjectRepositoryError as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, _language_for(user), otherwise={"zh": "无法接续研究，请检查项目位置和保留的研究版本。", "en": "Could not continue research. Check the project location and preserved versions."})) from exc
    catalogue = repository.workspace_catalogue(str(project.id))
    if not catalogue.read():
        from app.services.harness_sessions import harness_session_manager
        for existing in previous:
            await harness_session_manager.retire_idle_for_workspace_migration(
                str(project.id), existing.session_id, existing.created_by_user_id or user.id)
    try:
        profile = await run_in_repository_thread(catalogue.profile)
    except (ValueError, ProjectRepositoryError) as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, _language_for(user), otherwise={"zh": "无法接续研究，请检查项目位置和保留的研究版本。", "en": "Could not continue research. Check the project location and preserved versions."})) from exc
    async def _resolve_fallback_backend(candidate_id: str | None) -> ModelBackendConfig:
        if candidate_id:
            try:
                found = await get_visible_backend(db, user, candidate_id)
                if found.is_enabled is not False:
                    return found
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
        return await effective_backend(db, user)

    if not profile.get("model_backend_id"):
        previous_models = {s.model_backend_id for s in previous if s.model_backend_id}
        default_id = next(iter(previous_models)) if len(previous_models) == 1 else None
        if model_backend_id:
            initial_backend = await get_visible_backend(db, user, model_backend_id)
        else:
            initial_backend = await _resolve_fallback_backend(default_id)
        profile = await run_in_repository_thread(catalogue.profile, {"model_backend_id": initial_backend.id})
    if model_backend_id:
        backend = await get_visible_backend(db, user, model_backend_id)
    else:
        backend = await _resolve_fallback_backend(profile.get("model_backend_id"))
        if backend.id != profile.get("model_backend_id"):
            profile = await run_in_repository_thread(catalogue.profile, {"model_backend_id": backend.id})
    # Personal instructions are actor-owned. Scientific continuation comes from
    # the project workspace, not another member's private preference snapshot.
    personal_settings = research_settings_snapshot(await effective_research_settings(db, user=user))
    now = _now()
    session = SessionProjection(
        tenant_id=settings.runtime_tenant_id,
        workspace_id=user.group_id or user.institution_id,
        project_id=str(project.id),
        session_id=str(uuid4()),
        initiating_user_id=user.id,
        title=title.strip(),
        summary=summary,
        created_by_user_id=user.id,
        lifecycle_status="active",
        model_backend_id=backend.id,
        platform_context_snapshot=build_platform_context_snapshot(
            project=project, session=None
        ),
        policy_snapshot_id="local-runtime-v1",
        research_settings_snapshot_id=personal_settings["snapshot_id"],
        research_settings_snapshot=personal_settings,
        knowledge_read_watermark={},
    )
    db.add(session)
    await db.flush()
    if automatic_workspace:
        await run_in_repository_thread(catalogue.register_automatic, session.session_id)
    if automatic_workspace and not research_workspace_id:
        session.platform_context_snapshot = build_platform_context_snapshot(project=project, session=session)
        await db.flush()
        await db.refresh(session)
        return session
    # Conversation creation only attaches a stable project workspace. Its
    # original Git columns remain historical projections, never write authority.
    base_commit = repository_status.head_commit
    try:
        workspace = await run_in_repository_thread(repository.ensure_session_workspace,
            project_id=str(project.id),
            session_id=session.session_id,
            base_commit=base_commit,
            title=session.title,
            created_by=user.id,
            workspace_id=research_workspace_id,
        )
    except (ValueError, ProjectRepositoryError) as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, _language_for(user), otherwise={"zh": "无法接续研究，请检查项目位置和保留的研究版本。", "en": "Could not continue research. Check the project location and preserved versions."})) from exc

    session.git_branch = workspace.branch
    session.git_base_commit_sha = workspace.base_commit
    session.git_head_commit_sha = workspace.head_commit
    session.git_worktree_path = workspace.path
    # 基线要等工作区真的建出来才知道 —— 快照在那之前拼好，里面的 baseCommitSha
    # 还是空的。重拼一次，别让送给 harness 的那份说"没有基线"。
    session.platform_context_snapshot = build_platform_context_snapshot(
        project=project, session=session
    )
    await db.flush()
    # The final flush updates ``updated_at`` through the database-side
    # ``onupdate`` expression.  Refresh here so async response serialization
    # never attempts an implicit (and therefore invalid) lazy load.
    await db.refresh(session)
    return session


async def fork_session(
    db: AsyncSession,
    *,
    user: User,
    project: Project,
    source_session: SessionProjection,
    title: str | None = None,
    fork_workspace: bool = True,
) -> SessionProjection:
    """从已有会话分叉出一个新会话：复制对话记录并可选分叉独立的研究分支。

    - 原会话的对话、文件与执行历史完全不动。
    - `fork_workspace=True`（默认）会在 Git 研究工作区目录中基于原会话当前分支创建独立分支，
      新会话里的文件修改不会污染原会话。
    - 仅复制非空的 user / assistant 对话正文，不搬运旧 run 锁与旧 offer 暂停态。
    """
    if not await has_project_capability(db, user, project, "drive_session"):
        raise HTTPException(
            status_code=403,
            detail=_say(_refusals.missing_capability("drive_session"), _language_for(user)),
        )
    from app.services.project_repository import (
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    fork_title = (title or "").strip() or f"{source_session.title} (Fork)"
    if len(fork_title) > 300:
        fork_title = fork_title[:299].rstrip() + "…"

    target_workspace_id: str | None = None
    repository = get_project_repository()
    previous_paths = [
        path
        for path in (
            await db.scalars(
                select(SessionProjection.git_worktree_path).where(
                    SessionProjection.project_id == str(project.id),
                    SessionProjection.git_worktree_path.is_not(None),
                )
            )
        ).all()
        if path
    ]
    try:
        await run_in_repository_thread(
            repository.initialize_project,
            project_id=str(project.id),
            name=project.name,
            description=project.description,
            research_domain=project.research_domain,
            owner_id=project.owner_id,
            recorded_paths=previous_paths,
        )
        catalogue = repository.workspace_catalogue(str(project.id))
        data = await run_in_repository_thread(catalogue.ensure)
        source_binding = data.get("sessions", {}).get(source_session.session_id, {})
        if catalogue.pending(data, source_session.session_id):
            raise ProjectRepositoryError("This conversation has no research to fork yet")
        source_ws_id = source_binding.get("workspace_id") or data.get("active") or "primary"
        if fork_workspace:
            workspace = await run_in_repository_thread(
                catalogue.create,
                source_id=source_ws_id,
                title=fork_title,
            )
            target_workspace_id = workspace["id"]
        else:
            target_workspace_id = source_ws_id
    except (KeyError, ValueError, OSError, ProjectRepositoryError) as exc:
        raise HTTPException(
            status_code=409,
            detail=said_of(
                exc,
                _language_for(user),
                otherwise={
                    "zh": "无法分叉会话，请检查工作区目录、权限和 Git 状态。",
                    "en": "Could not fork this session. Check the workspace, permissions and Git status.",
                },
            ),
        ) from exc

    forked = await create_session(
        db,
        user=user,
        project=project,
        title=fork_title,
        summary=source_session.summary,
        model_backend_id=source_session.model_backend_id,
        research_workspace_id=target_workspace_id,
        automatic_workspace=source_session.session_id in data.get("automatic", {}),
    )

    source_messages = list(
        (
            await db.scalars(
                select(SessionMessage)
                .where(
                    SessionMessage.session_id == source_session.session_id,
                    SessionMessage.role.in_(("user", "assistant")),
                )
                .order_by(SessionMessage.sequence.asc())
            )
        ).all()
    )
    for message in source_messages:
        if not (message.content or "").strip():
            continue
        seq = await allocate_session_sequence(db, forked)
        db.add(
            SessionMessage(
                session_id=forked.session_id,
                sequence=seq,
                actor_user_id=message.actor_user_id if message.role == "user" else None,
                role=message.role,
                content=message.content,
                command_id=None,
                run_id=None,
                offer_id=None,
            )
        )
    await db.flush()
    await db.refresh(forked)
    return forked


async def force_delete_session(
    db: AsyncSession,
    *,
    project_id: str,
    session: SessionProjection,
) -> None:
    """显式强制删除会话及其下属运行记录；不触碰同项目其他会话与已沉淀的产物引用。"""
    import asyncio
    from app.services import harness_sessions

    session_id = session.session_id
    await harness_sessions.harness_session_manager.terminate_session(project_id, session_id)
    await asyncio.to_thread(
        harness_sessions.reap_orphaned_session_worker, project_id, session_id
    )
    # 解除跨表弱引用（provenance SET NULL），避免外键阻塞或误删产出记录。
    await db.execute(
        update(ArtifactVersion)
        .where(ArtifactVersion.session_id == session_id)
        .values(session_id=None)
    )
    await db.execute(
        update(SessionProjection)
        .where(SessionProjection.recovered_from_session_id == session_id)
        .values(recovered_from_session_id=None)
    )
    for model in (Decision, Command, ExecutionEvent, RunAttempt, Run, SessionMessage):
        await db.execute(delete(model).where(model.session_id == session_id))
    await db.execute(delete(SessionProjection).where(SessionProjection.session_id == session_id))
    await db.flush()



#: 「这个挂起的询问已经作废，人知道了」。带上它的 run 不再阻塞本会话。
#:
#: 为什么需要一个显式标记：光把 run 标成 `stale_unknown` 没用 —— 活性闸的
#: 拦截名单里本来就有 `STALE_UNKNOWN`。而拦截是对的：worker 没了的时候，
#: 用户在 UI 上看到的那个问题也没了，他那句"批准"要是被当成新一轮的开场白
#: 发给一个全新的 worker，就是**在一个不知道批什么的地方按了同意**。
#:
#: 所以解除的条件不是"标记成死的"，是"人确认过它死了"。
PAUSE_ABANDONED = "pauseAbandonedAt"
_PAUSE_CLOSING_STATUSES = TERMINAL_RUN_STATUSES - {RunStatus.FAILED}

PAUSE_RECOVERY_MESSAGE = {
    "zh": "原执行已失联，旧问题无法提交答复。继续此会话会保留已有记录和产出。",
    "en": "The original execution is unavailable, so its question can no longer be answered. Continuing preserves the session history and outputs.",
}
PAUSE_WORKER_UNREACHABLE = {
    "zh": "原执行仍在运行，但暂时无法连接。请刷新会话重试连接。",
    "en": "The original worker is still running and temporarily unreachable. Refresh the session to reconnect.",
}


def _session_root_runs(project_id: str, session_id: str):
    return select(Run).where(
        Run.project_id == project_id, Run.session_id == session_id, Run.parent_run_id.is_(None),
    )


async def latest_root_run(db: AsyncSession, project_id: str, session_id: str) -> Run | None:
    return await db.scalar(_session_root_runs(project_id, session_id)
        .order_by(Run.started_at.desc().nullslast(), Run.id.desc()).limit(1)
        .execution_options(populate_existing=True))


async def _pending_decision_receipt(db: AsyncSession, run: Run) -> ExecutionEvent | None:
    scope = (
        ExecutionEvent.run_id == run.id, ExecutionEvent.tenant_id == run.tenant_id,
        ExecutionEvent.session_id == run.session_id, ExecutionEvent.project_id == run.project_id,
    )
    last_transition = select(func.coalesce(func.max(ExecutionEvent.sequence), 0)).where(
        *scope, ExecutionEvent.kind.in_(("run.resumed", "run.completed", "run.cancelled")),
    ).correlate(None).scalar_subquery()
    paused = aliased(ExecutionEvent)
    has_active_pause = select(paused.id).where(
        paused.run_id == run.id, paused.tenant_id == run.tenant_id,
        paused.session_id == run.session_id, paused.project_id == run.project_id,
        paused.kind == "run.paused", paused.sequence > last_transition,
    ).exists()
    resolved = aliased(ExecutionEvent)
    terminal_resolution = select(resolved.id).where(
        resolved.run_id == run.id, resolved.tenant_id == run.tenant_id,
        resolved.session_id == run.session_id, resolved.project_id == run.project_id,
        resolved.kind == "decision.resolved",
        resolved.payload["decisionId"].as_string() == Decision.id,
        resolved.payload["terminal"].as_boolean().is_(True),
    ).exists()
    return await db.scalar(select(ExecutionEvent).join(
        Decision, Decision.id == ExecutionEvent.payload["decisionId"].as_string(),
    ).where(
        *scope, ExecutionEvent.kind == "decision.required", ExecutionEvent.sequence > last_transition,
        ~has_active_pause, ~terminal_resolution,
        Decision.tenant_id == run.tenant_id, Decision.workspace_id == run.workspace_id,
        Decision.session_id == run.session_id, Decision.project_id == run.project_id, Decision.run_id == run.id,
        Decision.status.in_((DecisionStatus.PENDING, DecisionStatus.PARTIALLY_APPROVED)),
    ).order_by(ExecutionEvent.sequence.desc()).limit(1))


async def lost_session_pause(db: AsyncSession, *, project_id: str, session_id: str) -> dict | None:
    """An outstanding question remains recoverable even if its Run projection failed."""
    from app.services.harness_sessions import harness_session_manager

    key = (project_id, session_id)
    if harness_session_manager.paused_binding(*key) or harness_session_manager.is_occupied(*key):
        return None
    recorded = select(ExecutionEvent.id).where(
        ExecutionEvent.run_id == Run.id, ExecutionEvent.tenant_id == Run.tenant_id,
        ExecutionEvent.session_id == Run.session_id, ExecutionEvent.project_id == Run.project_id,
        ExecutionEvent.kind.in_(("run.paused", "decision.required")),
    ).exists()
    # Newer failed admission attempts may have no pause of their own. An actual
    # terminal result closes the window for recovering older work.
    candidates = (await db.execute(_session_root_runs(*key).add_columns(recorded).where(or_(
        Run.status.in_((*PARKED_WAITING_FOR_HUMAN, *_PAUSE_CLOSING_STATUSES)),
        Run.status.in_((RunStatus.FAILED, RunStatus.STALE_UNKNOWN)) & recorded,
    )).order_by(Run.started_at.desc().nullslast(), Run.id.desc()))).all()
    for run, has_receipt in candidates:
        if run.status in _PAUSE_CLOSING_STATUSES:
            break
        summary = run.summary if isinstance(run.summary, dict) else {}
        if summary.get(PAUSE_ABANDONED) or summary.get("executionKernel") != "formal_harness":
            continue
        card = await _pending_approval(db, run=run, consult_history=True)
        decision_receipt = None
        if not card and has_receipt:
            decision_receipt = await _pending_decision_receipt(db, run)
            if decision_receipt is None:
                continue
        if harness_session_manager.paused_binding(*key) or harness_session_manager.is_occupied(*key):
            return None
        if card:
            return {"id": card["offerId"] or card["eventId"], "runId": run.id,
                    "decisionId": card.get("decisionId"), "recorded": True}
        if decision_receipt:
            return {"id": decision_receipt.id, "runId": run.id,
                    "decisionId": decision_receipt.payload["decisionId"], "recorded": True}
        return {"id": f"legacy:{run.id}", "runId": run.id, "recorded": False}
    return None


async def resume_stale_session(
    db: AsyncSession,
    *,
    user: User,
    project: Project,
    session_id: str,
    recovery_id: str | None = None,
) -> tuple[SessionProjection, list[str]]:
    """Abandon the observed lost question and preserve the original session."""
    session = await db.scalar(
        select(SessionProjection).where(
            SessionProjection.session_id == session_id,
            SessionProjection.project_id == str(project.id),
        )
    )
    if not session:
        raise HTTPException(status_code=404, detail=_say(_refusals.SESSION_NOT_FOUND, _language_for(user)))

    from app.services.harness_sessions import (
        HarnessSessionStaleError,
        assert_conversation_runtime_available,
        harness_session_manager,
    )
    from app.services.execution_ingest import lock_session_projection
    from app.services.restart_resume import worker_presence

    await require_drive_access(db, user=user, project=project, session_id=session_id)
    project_id = str(project.id)
    if not harness_session_manager.has_live_runtime(project_id, session_id):
        await harness_session_manager.adopt_live_worker(project_id, session_id, owner_user_id=user.id)
        if (not harness_session_manager.has_live_runtime(project_id, session_id)
                and worker_presence(project_id, session_id) == "live"):
            raise HTTPException(409, detail={
                "code": "pause_worker_unreachable",
                "message": _say(PAUSE_WORKER_UNREACHABLE, _language_for(user)),
            })
    locked = await lock_session_projection(
        db, tenant_id=session.tenant_id, workspace_id=session.workspace_id,
        project_id=project_id, session_id=session_id,
    )
    if locked is None:
        raise HTTPException(404, detail=_say(_refusals.SESSION_NOT_FOUND, _language_for(user)))
    try:
        await assert_conversation_runtime_available(
            db, project_id=project_id, conversation_id=session_id, user_id=user.id,
        )
    except HarnessSessionStaleError as error:
        target = error.details.get("pauseRecovery")
    else:
        target = None
    if not target or (recovery_id is not None and target["id"] != recovery_id):
        raise HTTPException(409, detail={
            "code": "pause_recovery_changed",
            "message": _say({"zh": "待恢复的事项已变化，请刷新会话。",
                             "en": "The item to recover has changed. Refresh the session."},
                            _language_for(user)),
        })

    run = await db.scalar(_session_root_runs(project_id, session_id).where(Run.id == target["runId"]))
    if (run is None or harness_session_manager.paused_binding(project_id, session_id)
            or harness_session_manager.is_occupied(project_id, session_id)):
        raise HTTPException(409, detail={"code": "pause_recovery_changed"})
    at = _now()
    summary = dict(run.summary or {})
    reason = summary.get("staleReason") or "runtime_lost"
    run.summary = _liveness.witness(run, reason=reason, detected_at=at.isoformat()) | summary | {
        PAUSE_ABANDONED: at.isoformat(), "staleReason": reason,
    }
    if target.get("decisionId"):
        await db.execute(update(Decision).where(
            Decision.id == target["decisionId"], Decision.tenant_id == run.tenant_id,
            Decision.workspace_id == run.workspace_id,
            Decision.project_id == run.project_id, Decision.session_id == run.session_id,
            Decision.status.in_((DecisionStatus.PENDING, DecisionStatus.PARTIALLY_APPROVED)),
        ).values(status=DecisionStatus.CANCELLED, resolved_at=at))
    await db.flush()
    return locked, [run.id]


async def current_driver_id(db: AsyncSession, session: SessionProjection) -> str | None:
    """谁在开这个会话 —— 现算，不存。

    ## 为什么不是一个字段（2026-09-05 删租约）

    从前它是 `sessions.primary_driver_user_id` + `driver_lease_until`：拿、续、
    放、到期四个动作，三个端点，一台状态机。它要防的是「两个人同时对一个会话
    动手」，可那件事真正被挡住的地方在跑轮那一刻（会话被占用），不在这台
    状态机上。个人档更是从头到尾只有一个人 —— 一台永远只有一个参与者的
    状态机，剩下的只有它自己出错的可能（租约到期没人续、转移给已退出的成员、
    成员删除被一条过期租约挡住）。

    现算的答案是「最近一条用户消息的作者」：它不会过期、不需要维护、也不可能
    和事实分叉。没有人说过话就退回发起者、创建者。
    """
    latest = await db.scalar(
        select(SessionMessage.actor_user_id)
        .where(
            SessionMessage.session_id == session.session_id,
            SessionMessage.role == "user",
            SessionMessage.actor_user_id.is_not(None),
        )
        .order_by(SessionMessage.sequence.desc())
        .limit(1)
    )
    return latest or session.initiating_user_id or session.created_by_user_id


async def require_drive_access(
    db: AsyncSession,
    *,
    user: User,
    project: Project,
    session_id: str,
) -> SessionProjection:
    if not await has_project_capability(db, user, project, "drive_session"):
        raise HTTPException(status_code=403, detail=_say(_refusals.missing_capability("drive_session"),
                                                         _language_for(user)))
    session = await db.scalar(
        select(SessionProjection)
        .where(
            SessionProjection.session_id == session_id,
            SessionProjection.project_id == str(project.id),
        )
        .with_for_update()
    )
    if not session:
        raise HTTPException(status_code=404, detail=_say(_refusals.SESSION_NOT_FOUND, _language_for(user)))
    if session.lifecycle_status != "active":
        raise HTTPException(
            status_code=409, detail=_say({"zh": "这个会话已归档或已结束，无法继续操作",
                                          "en": "Archived or completed Session cannot be driven"},
                                         _language_for(user))
        )
    return session


async def allocate_session_sequence(
    db: AsyncSession, session: SessionProjection
) -> int:
    """从会话**唯一**的序号发生器领一个号。

    消息和执行事件都走这里（事件侧的入口是
    `execution_ingest.EventIngestor._next_sequence`，同一条 SQL）。号在两者之间
    是全局递增且互不重复的 —— 那正是"这段活动发生在哪两条消息之间"这个问题
    有答案的前提。

    返回的是**刚分配出去的那个号**（`RETURNING` 拿的是自增后的值），所以
    `sessions.next_sequence` 的语义是"最后发出去的号"。
    """
    value = await db.scalar(
        update(SessionProjection)
        .where(SessionProjection.session_id == session.session_id)
        .values(next_sequence=SessionProjection.next_sequence + 1)
        .returning(SessionProjection.next_sequence)
        .execution_options(synchronize_session=False)
    )
    if value is None:  # 行不见了 —— 与其发一个猜的号，不如当场吵
        raise HTTPException(status_code=404, detail="Session not found")
    # 让内存里的实例跟上真值，但不标记为脏：真相在库里，这里只是抄一份给同一
    # 事务里后续代码看，不能反过来把它写回去。
    set_committed_value(session, "next_sequence", int(value))
    return int(value)


async def append_session_message(
    db: AsyncSession,
    *,
    session_id: str,
    role: str,
    content: str,
    actor_user_id: str | None,
    command_id: str | None = None,
    run_id: str | None = None,
    offer_id: str | None = None,
) -> SessionMessage:
    if command_id:
        existing = await db.scalar(
            select(SessionMessage).where(
                SessionMessage.command_id == command_id,
                SessionMessage.role == role,
            )
        )
        if existing:
            return existing
    if role == "assistant" and offer_id:
        existing_offer = await db.scalar(
            select(SessionMessage).where(
                SessionMessage.session_id == session_id,
                SessionMessage.role == "assistant",
                SessionMessage.offer_id == offer_id,
            )
        )
        if existing_offer:
            return existing_offer
    session = await db.scalar(
        select(SessionProjection)
        .where(SessionProjection.session_id == session_id)
        .with_for_update()
    )
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    # 序号由**数据库**自己加，不在内存里加，而且全会话只有**一个**发生器。
    #
    # 上面的 `with_for_update()` 确实在库里锁了这一行，但 SQLAlchemy 对已经在
    # identity map 里的对象不会用 SELECT 回来的列值覆盖已加载的属性，而
    # `expire_on_commit=False`（`app/database.py:43`）让对象 commit 之后继续留在
    # map 里。于是**锁是数据库的锁，加的却是内存里的值** —— 两件事被当成了一件。
    # `UPDATE … SET n = n + 1 RETURNING n` 一条语句完成加锁、自增、读回，中间没有
    # 内存副本可以走岔（同一份实现在 `execution_ingest._next_sequence`）。
    #
    # 这个病 2026-08-11 在**事件**序号上确诊过一次（会话 bc1c7343 撞
    # `uq_events_sequence`，实测 8 次并发分配发出 [1,2,2,2,2,2,2,3]），修法只修了
    # 一个计数器，同一种写法在**消息**序号上原样留着，2026-08-20 会话 4adbea62
    # 又栽一次。而"两处同样的写法"其实是"两个计数器"这个更深问题的症状 ——
    # 现在两者领的是同一个号（见 `SessionProjection.next_sequence`）。
    next_sequence = await allocate_session_sequence(db, session)
    message = SessionMessage(
        session_id=session_id,
        sequence=next_sequence,
        actor_user_id=actor_user_id,
        role=role,
        content=content,
        command_id=command_id,
        run_id=run_id,
        offer_id=offer_id,
    )
    db.add(message)
    await db.flush()
    return message


# 会话"在不在忙"的判据：**顶层** run 的未终态。子节点 run 的状态永远停在
# queued（生命周期由父 run 驱动），拿它们判忙会恒为真 —— 见
# tests/test_a_child_run_never_blocks_the_session.py 记录的那次永久卡死。
ACTIVE_OWNING_RUN_STATUSES = (
    "queued",
    "dispatching",
    "running",
    "waiting_compute",
    "retrying",
)


async def active_owning_run(db: AsyncSession, *, session: SessionProjection) -> Run | None:
    return await db.scalar(
        select(Run)
        .where(
            Run.tenant_id == session.tenant_id,
            Run.project_id == session.project_id,
            Run.session_id == session.session_id,
            Run.parent_run_id.is_(None),
            Run.status.in_(list(ACTIVE_OWNING_RUN_STATUSES)),
        )
        .order_by(Run.created_at.desc())
    )


def pause_presentation_kind(reason: str | None, pause_kind: str | None, offer: object) -> str:
    """Live and restored permission prompts must never get research shortcuts."""
    # Older workers can report waiting_human or omit pauseKind in transcript
    # events. The canonical offer still identifies the operation.
    offer_kind = offer.get("kind") if isinstance(offer, dict) else None
    kinds = (pause_kind, offer_kind)
    if reason == RunStatus.WAITING_PERMISSION.value or any(
        kind in ("highrisk_confirm", "permission", "capability_grant") for kind in kinds
    ):
        return "permission"
    if any(kind in ("decision_package", "decision") for kind in kinds):
        return "decision"
    return "human_input"


async def _pending_approval(
    db: AsyncSession, *, run: Run | None, consult_history: bool = False, live_offer_id: str | None = None,
) -> dict | None:
    """这个 run 此刻在等人回答什么 —— **现算，不落第二份**。

    ## 为什么是推导而不是存一列

    "待审批"是一个由事件序推出来的事实：最近一条 `run.paused` 之后没有
    `run.resumed`。存成一列就是第二个真相源，而它一定会和事件日志分叉 ——
    分叉时两边都不报错，且没人清得干净（谁在 resume 的每条路径上都记得清空
    这一列？）。推导版本自动随 resume 消失。

    ## 这里在补的洞（2026-08-10，静默死锁 2 小时）

    harness 早就把完整问题送进来了：prompt、options、optionDetails（带
    description 和 recommended）、askingNodeType，连逐字的待执行命令都在
    `context` 里。这些**一直存在 execution_events 表里**。丢掉它们的是
    `_apply_event` —— 它只取 `reason` 改了 run.status，其余全扔；于是 API
    不暴露、UI 画不出来，人对着一个 `waiting_permission` 的转圈无从下手。

    证据不缺，是取证据的那一步没人写。
    """
    if run is None or (not consult_history and run.status not in AWAITING_HUMAN_RUN_STATUSES):
        return None
    # ── 按**平台自己的单调序**排，不按墙钟（#887）──────────────────────────
    #
    # `sequence` 是会话级自增计数器，在摄取那一刻由 `UPDATE … RETURNING` 原子分配，
    # 库里有唯一约束 —— 它就是这条事件流的因果次序。`occurred_at` 是 worker 写
    # transcript 时的墙钟：父子两份 transcript 各由一个进程写，应用重启后还会从
    # 字节偏移重新接着读。拿它当主序，"哪条最新"就成了一个依赖运行环境的答案，
    # 而它答错的样子正是 #887 —— **已经批准过的第一张权限卡又被摆回人面前**。
    #
    # occurred_at 留作并列时的次序（同一时刻落的几条归并要稳定）。
    recent = list(
        (
            await db.scalars(
                select(ExecutionEvent)
                .where(
                    ExecutionEvent.run_id == run.id, ExecutionEvent.tenant_id == run.tenant_id,
                    ExecutionEvent.session_id == run.session_id, ExecutionEvent.project_id == run.project_id,
                    ExecutionEvent.kind.in_(("run.paused", "run.resumed", "run.cancelled", "run.completed")),
                )
                .order_by(
                    ExecutionEvent.sequence.desc(), ExecutionEvent.occurred_at.desc()
                )
                .limit(8)
            )
        ).all()
    )
    def _offer_id_of(payload: dict) -> str | None:
        offer = payload.get(PAUSE_OFFER_KEY)
        if isinstance(offer, dict) and offer.get("offer_id"):
            return str(offer["offer_id"])
        # 老事件把身份平铺在外层；两种形状都认，但**只认这两处**，不再猜。
        for key in ("offer_id", "offerId"):
            if payload.get(key):
                return str(payload[key])
        return None

    # ── 同一次暂停会落好几条 `run.paused`，把它们**归并**成一份 ─────────────
    #
    # 一个暂停时刻，ingest 侧有三个分支会各落一条，几十毫秒之内：
    #
    #   human_input_requested  {"reason", "prompt", "detailsUnavailable": true}
    #   loop_pause             {"reason", "prompt"}                  ← agent_loop 冒泡的简版
    #   run_paused             {"reason", "prompt", "context", "options",
    #                           "offer": {...}, "pauseKind", "resumable", …}
    #
    # 这里原来写的是 `max(open_pauses, key=lambda e: len(payload))` ——
    # **拿"哪份抄件字段多"当权威**。现在按**呈递身份**归并：三条讲的是同一次呈递，
    # 那就把它们合成一份，后到的补齐先到的。
    #
    # 最新的是 resumed → 正常情况下表示已经答过了，状态还没追上（事件先到、状态后写）。
    # 宁可少报一次也不要报一个已经答过的问题：后者会让人重复批准。
    #
    # 唯一例外：活体 worker 亲自报告 `live_offer_id` 仍挂在现场等待作答（consult_history=True）。
    # 当一次答复尝试在 worker 侧被拒绝（例如模式变更触发 sandbox_authorization_mismatch），
    # 平台在发 RPC 之前已经记了一条 `run.resumed`，但 worker 里的那个 pause 根本没被消费。
    # 此时按 `live_offer_id` 精确找回那次呈递的 `run.paused` 事件，不让活卡片降级成
    # `pause_body_unavailable`（2026-12-10 现场 52faf45d）。
    open_pauses: list[ExecutionEvent] = []
    if recent and recent[0].kind == "run.paused":
        for item in recent:
            if item.kind != "run.paused":
                break
            open_pauses.append(item)
    elif consult_history and live_offer_id:
        paused_rows = list(
            (
                await db.scalars(
                    select(ExecutionEvent)
                    .where(
                        ExecutionEvent.run_id == run.id,
                        ExecutionEvent.tenant_id == run.tenant_id,
                        ExecutionEvent.session_id == run.session_id,
                        ExecutionEvent.project_id == run.project_id,
                        ExecutionEvent.kind == "run.paused",
                    )
                    .order_by(
                        ExecutionEvent.sequence.desc(), ExecutionEvent.occurred_at.desc()
                    )
                    .limit(12)
                )
            ).all()
        )
        open_pauses = [
            e for e in paused_rows
            if _offer_id_of(dict(e.payload or {})) == live_offer_id
        ]
    else:
        return None

    if not open_pauses:
        # 事件里找不到（或历史被截断），但活体 worker 点名 `live_offer_id` 时，
        # 核对 `run.summary["pause"]` 是否正是同一张呈递；身份对得上才用，绝不猜。
        summary_pause = (
            dict(run.summary.get("pause"))
            if consult_history
            and live_offer_id
            and isinstance(run.summary, dict)
            and isinstance(run.summary.get("pause"), dict)
            else None
        )
        if summary_pause and _offer_id_of(summary_pause) == live_offer_id:
            offer = summary_pause.get(PAUSE_OFFER_KEY)
            decision_id = (
                (offer.get("decision_id") if isinstance(offer, dict) else None)
                or summary_pause.get("decision_id")
                or summary_pause.get("decisionId")
            )
            pause_kind = summary_pause.get("pauseKind") or summary_pause.get("kind")
            reason = summary_pause.get("reason") or RunStatus.WAITING_HUMAN.value
            return {
                "runId": run.id,
                "eventId": None,
                "offerId": live_offer_id,
                "decisionId": decision_id,
                "reason": reason,
                "kind": pause_presentation_kind(reason, pause_kind, offer),
                "prompt": summary_pause.get("question") or summary_pause.get("prompt"),
                "context": summary_pause.get("context"),
                "options": summary_pause.get("options") or [],
                "optionDetails": summary_pause.get("optionDetails") or summary_pause.get("option_details") or [],
                "recommendedOptionIndex": (
                    summary_pause.get("recommendedOptionIndex")
                    if summary_pause.get("recommendedOptionIndex") is not None
                    else summary_pause.get("recommended_option_index")
                ),
                PAUSE_OFFER_KEY: offer,
                "askingNodeType": summary_pause.get("askingNodeType") or summary_pause.get("asking_node_type"),
                "pauseKind": pause_kind,
                "askedAt": None,
            }
        return None

    newest_offer_id = next(
        (oid for oid in (_offer_id_of(dict(e.payload or {})) for e in open_pauses) if oid),
        None,
    )
    if live_offer_id is not None and newest_offer_id != live_offer_id:
        return None
    if newest_offer_id is not None:
        open_pauses = [
            e for e in open_pauses
            if _offer_id_of(dict(e.payload or {})) in (newest_offer_id, None)
        ]

    #: 这几个键说的是**那一条事件自己**的处境，不是那次呈递的处境。归并之后
    #: 它们会张冠李戴：`detailsUnavailable` 出自最简的那条，而合起来的这份
    #: 恰恰是有细节的。
    _PER_EVENT_KEYS = {"detailsUnavailable", "submissionId", "stepId"}
    # ── 子 run 已经走完了，父这边那张卡就不该还在（#887 第 2/3 条）──────────
    #
    # 父 run 的 `run.paused` 有一支是从 `subagent_call_paused` 投影来的：子节点停下
    # 问人，父这边跟着显示成"在等人"。它带着 `stepId`，而**那一步的结束由子
    # transcript 自己声明**（`step.completed` / `step.failed`，同一个 stepId）。
    #
    # 此前这里只看本 run 自己有没有 `run.resumed`。子 run 恢复并跑完、而父这边那条
    # resume 因为应用重启丢了的时候，这张卡就一直挂着 —— 人再点一次，批准的是一个
    # 早就过去的暂停（#887 现场：父 run 重放第一张权限卡，而子 run 两次批准都已生效）。
    #
    # 判据是**那一步结没结束**，不是"过了多久"：步骤结束事件是durable 的，重启也在。
    _step_ids = {
        str(dict(item.payload or {}).get("stepId") or "")
        for item in open_pauses
    } - {""}
    if _step_ids:
        _later_steps = list(
            (
                await db.scalars(
                    select(ExecutionEvent)
                    .where(
                        ExecutionEvent.session_id == run.session_id, ExecutionEvent.tenant_id == run.tenant_id,
                        ExecutionEvent.project_id == run.project_id,
                        ExecutionEvent.kind.in_(("step.completed", "step.failed")),
                        ExecutionEvent.sequence > int(open_pauses[0].sequence or 0),
                    )
                    .order_by(ExecutionEvent.sequence.desc())
                    .limit(50)
                )
            ).all()
        )
        if any(str(dict(e.payload or {}).get("stepId") or "") in _step_ids
               for e in _later_steps):
            return None

    payload: dict = {}
    for item in reversed(open_pauses):  # 旧 → 新：后到的补齐、覆盖先到的
        for key, value in dict(item.payload or {}).items():
            if key in _PER_EVENT_KEYS:
                continue
            # 空值不许覆盖已有的实值 —— 削过字段的那条不该把完整的那条盖掉。
            if value in (None, "", [], {}):
                continue
            payload[key] = value
    event = open_pauses[0]
    offer = payload.get(PAUSE_OFFER_KEY)
    decision_id = offer.get("decision_id") if isinstance(offer, dict) else None
    if decision_id:
        resolved = select(ExecutionEvent.id).where(
            ExecutionEvent.run_id == run.id, ExecutionEvent.tenant_id == run.tenant_id,
            ExecutionEvent.session_id == run.session_id, ExecutionEvent.project_id == run.project_id,
            ExecutionEvent.kind == "decision.resolved",
            ExecutionEvent.payload["decisionId"].as_string() == decision_id,
            ExecutionEvent.payload["terminal"].as_boolean().is_(True),
        ).exists()
        if await db.scalar(select(resolved)):
            return None
    reason = payload.get("reason") or (run.status if run.status in AWAITING_HUMAN_RUN_STATUSES
                                       else RunStatus.WAITING_HUMAN.value)
    return {
        "runId": run.id,
        "eventId": event.id,
        "offerId": newest_offer_id,
        "decisionId": decision_id,
        "reason": reason,
        # ── 这次呈递是哪一类，**由后端说**（2026-09-01）────────────────────
        #
        # 前端此前是拿 `reason == "waiting_permission"` 去猜的 —— 那是 run
        # 状态词表的一个取值，于是"前端不该有 run 状态词表"这条纪律在这里
        # 破了个口子；而破口处的判据漏了一支（decision_package），审批卡就会
        # 按普通提问渲染，把逐字命令折叠起来没人看见。
        "kind": pause_presentation_kind(reason, payload.get("pauseKind"), offer),
        "prompt": payload.get("prompt"),
        # `context` 里是逐字的待执行内容（命令、workdir、命中类别）。审批一个
        # 看不见内容的高危操作没有意义 —— 这一段必须原样送到人面前。
        "context": payload.get("context"),
        "options": payload.get("options") or [],
        "optionDetails": payload.get("optionDetails") or [],
        "recommendedOptionIndex": payload.get("recommendedOptionIndex"),
        # 这一次呈递整份带上（含 choice id / offer_id / decision_id / facts）。
        # 上面那两个是既有前端读的兼容视图，取自同一份呈递。
        PAUSE_OFFER_KEY: offer,
        "askingNodeType": payload.get("askingNodeType"),
        "pauseKind": payload.get("pauseKind"),
        "askedAt": event.occurred_at,
    }



def _iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class DriveAccess(NamedTuple):
    """「这个人此刻能不能驱动这个会话」—— **一个答案**，后端算，前端不重算。

    此前这是两半：后端 `may_drive` 只看能力与归档，前端 `sessionComposerAccess`
    另外看驾驶权租约。两半的交集才是真的"能不能"，而没有任何一层持有那个交集
    —— 于是 `canSend=true` 与前端灰着的输入框可以同时成立，反过来也可以。

    `until` 是这个判断**会自己过期**的时刻（别人的驾驶权租约到点）。前端拿它
    去安排一次重新查询，而不是自己把租约再算一遍 —— 客户端可以决定"什么时候
    再问一次"，不可以决定"答案是什么"。
    """

    may_drive: bool
    #: 显示在锁住的输入框上，两种语言并排写；`build_session_view` 按这一屏的语言说。
    reason: dict[str, str] | None = None
    until: datetime | None = None


async def drive_access_for(
    db: AsyncSession, *, user: User, project: Project, session: SessionProjection
) -> DriveAccess:
    """按拒绝的**结构性**程度从强到弱地判：归档 → 无能力 → 别人正在开。

    顺序是有意的：一个归档会话不该显示"等 X 释放驾驶权"，那会让人去等一件
    永远不会改变局面的事。
    """
    if session.archived_at is not None or session.lifecycle_status == "archived":
        return DriveAccess(False, {"zh": "已归档的会话只能查看。", "en": "Archived Sessions are read-only."})
    # 问能力源本身，不比对**别名**列表（api_names=True 会把 `drive_session`
    # 改写成 `drive`，比对内部名就永远为假，而那种错法没有任何红色）。
    if not await has_project_capability(db, user, project, "drive_session"):
        return DriveAccess(False, {
            "zh": "你可以查看这个会话，但没有权限在其中操作。",
            "en": "You can view this Session but do not have permission to work in it.",
        })
    # 「别人正在开」这一条随租约一起删了（2026-09-05）。有能力就能开：说话的
    # 那个人就成为当前驾驶者（current_driver_id 现算）。真正会互相踩到的是
    # **同一轮在飞时另一个人再发一条**，那由占用判据在跑轮那一刻挡住 ——
    # 它看得见现场，一台会过期的租约看不见。
    return DriveAccess(True)


async def session_execution_view(
    db: AsyncSession, *, user: User, project: Project, session: SessionProjection
) -> tuple[Run | None, str, dict]:
    """**会话局面的唯一生产者**。返回 (当前这一轮, 原始状态投影, view)。

    抽成一个函数是这次修复的一半：局面此前由 REST payload 自己拼一遍，而流式
    终帧（`done`）另发一套 `status` / `resumable` / `pause` 三个平铺字段 ——
    同一件事两种形状，前端于是被迫写两套解析、两套判据（`chat.terminal` 与
    `session.execution`），再写第三段代码决定谁赢。三份会各自演化，而分叉时
    没有任何一层报错。

    现在两条路送的是**同一个对象**。前端只认一种形状，也就没有"谁赢"这个问题。
    """
    # ── "会话在等人吗" 只能问**顶层** run（2026-08-22）──────────────────────
    #
    # 会话级待审批的语义是"这个会话此刻卡在一个问题上，不回答就不往下走"。
    # 能卡住会话的只有顶层 run —— 它是会话的当前一轮。子节点 run 是那一轮
    # **内部**的步骤，它的暂停由父 run 自己消化。
    #
    # 这里原来传 `latest_run`（全会话按 updated_at 最新的一条，含子 run）。
    # 现场：顶层 run 正跑着新一轮，而上一轮遗留的子 run 停在 waiting_human
    # 且刚好是最新更新的那条 —— 于是会话级 pendingApproval 拿到了它的旧提问，
    # UI 上「进行中」和「等你输入」同屏并存，人点了也没人听（那个 worker 早
    # 没了）。实测：同一时刻按 latest_run 判有卡片、按顶层 run 判没有。
    #
    # "最新更新的" 和 "当前这一轮" 是两个问题。前者答不了后者。
    #
    # 第一次修只把子 run 排除掉了，判据仍是 `updated_at` —— 于是同一个 bug 在
    # **顶层与顶层之间**原样复现。2026-08-23 会话 e46448f0 现场：
    #
    #   run_cedea504…  waiting_human  updated_at 14:20:58.342   ← 12 分钟前答过了
    #   run_378b00c9…  running        updated_at 14:20:58.240   ← 真正在跑的这一轮
    #
    # 那条被顶掉的旧 run 每次被触碰都比在跑的那条晚零点几秒，于是它稳定地赢下
    # "最新更新"，会话级 pendingApproval 一直拿它那个已经答过的提问 —— 连续
    # 模式下用户面前反复复活同一张决策卡，输入框还被锁成"先回答上面的问题"。
    #
    # `updated_at` 回答的是"谁最近被写过"，它会被活性回填、租约续期、任何一次
    # 触碰改写。"当前这一轮"只能问**谁最后开始** —— `started_at` 在 run.started
    # 时写一次，此后没有任何路径会改它。
    from app.services.harness_sessions import harness_session_manager
    from app.services.restart_resume import worker_presence

    worker_key = (str(session.project_id), str(session.session_id))
    root_runs = _session_root_runs(*worker_key)
    current_run = await latest_root_run(db, *worker_key)
    disconnected = False
    owner_id = session.initiating_user_id or session.created_by_user_id
    possibly_paused = current_run is not None and current_run.status not in _PAUSE_CLOSING_STATUSES
    if (possibly_paused and owner_id and not harness_session_manager.has_live_runtime(*worker_key)
            and worker_presence(*worker_key) == "live"):
        await harness_session_manager.adopt_live_worker(*worker_key, owner_user_id=owner_id)
        disconnected = not harness_session_manager.has_live_runtime(*worker_key)
    binding = harness_session_manager.paused_binding(*worker_key)
    bound_run = None
    if binding is not None and binding.session_id == str(session.session_id):
        candidate = await db.scalar(root_runs.where(Run.id == binding.run_id))
        if (candidate is not None and candidate.status not in _PAUSE_CLOSING_STATUSES
                and harness_session_manager.paused_binding(*worker_key) == binding):
            bound_run = candidate
    if bound_run is not None:
        current_run = bound_run
    elif current_run is not None and current_run.status == RunStatus.FAILED.value:
        # A newer failed launch did not displace an earlier in-flight RPC.
        # Keep both historical facts intact, but display the actual owner.
        live = harness_session_manager.live_binding(*worker_key)
        if live and live.session_id == session.session_id and live.run_id != current_run.id:
            candidate = await db.scalar(root_runs.where(Run.id == live.run_id))
            if (candidate and candidate.status in {s.value for s in ASSERTS_ACTIVE_WORK}
                    and harness_session_manager.live_binding(*worker_key) == live
                    and harness_session_manager.is_occupied(*worker_key)):
                current_run = candidate
    observed = await _liveness.observed_status_map(db, [current_run] if current_run else [])
    pending_approval = await _pending_approval(
        db, run=current_run, consult_history=bound_run is not None,
        live_offer_id=harness_session_manager.paused_offer_id(*worker_key) if bound_run else None,
    )
    if bound_run is not None:
        # The same worker ownership that accepts the answer decides which Run
        # can present its question, even after a projection failure.
        observed[bound_run.id] = (
            RunStatus.WAITING_PERMISSION.value
            if pending_approval and pending_approval["kind"] == "permission"
            else RunStatus.WAITING_HUMAN.value
        )
    drive_access = await drive_access_for(db, user=user, project=project, session=session)
    completion_runs = list((await db.scalars(select(Run).where(
        Run.session_id == session.session_id,
        Run.project_id == session.project_id,
        Run.status == RunStatus.SUSPENDED.value,
        (Run.parent_run_id == current_run.id) | (Run.id == current_run.id),
    ))).all()) if current_run else []
    live_owner = bool(current_run and _view.has_live_runtime(*worker_key, current_run.id))
    # Earlier workers could persist a cancelled loop before releasing its
    # conversation. Keep the session in the stop phase only while that exact
    # owner still holds it. A parked process or an external job is insufficient.
    from app.services.turn_stop import active_after_cancellation

    contradicted = live_owner and active_after_cancellation(current_run)
    draining = bool(
        live_owner and not contradicted and current_run.status == RunStatus.CANCELLED.value
        and harness_session_manager.is_occupied(*worker_key)
    )
    if draining or contradicted:
        observed[current_run.id] = RunStatus.RUNNING.value
    view = _view.build_session_view(
        current_run,
        lang=_language_for(user),
        observed_status=(observed.get(current_run.id) if current_run else None),
        # ── 卡片本体随局面一起下发（2026-09-01）──────────────────────────
        #
        # 它此前是 payload 顶层一个**平级**的 `pendingApproval`，与 `canSend`
        # 各走各的。两个字段回答同一个问题的两半，中间没有任何东西保证它们
        # 说得一致 —— 而它们确实不一致过 6 小时（见 execution_view 模块头）。
        # 现在卡片装在 `answer` 里：说了走卡片就一定带着卡片。
        pause=pending_approval,
        completion_runs=completion_runs,
        failure=(current_run.summary or {}).get("failure")
        if current_run and isinstance(current_run.summary, dict)
        else None,
        live_runtime=live_owner and not draining,
        draining=draining,
        may_drive=drive_access.may_drive,
        readonly_reason=drive_access.reason,
        readonly_until=_iso_or_none(drive_access.until),
    )
    if not bound_run and possibly_paused and drive_access.may_drive:
        recovery = await lost_session_pause(db, project_id=worker_key[0], session_id=worker_key[1])
        if recovery:
            message = _say(PAUSE_WORKER_UNREACHABLE if disconnected else PAUSE_RECOVERY_MESSAGE,
                           _language_for(user))
            view["answer"] = {"via": "none", "reason": message}
            if not disconnected:
                view["pauseRecovery"] = {"id": recovery["id"], "message": message}
    # 呈现的是**现算**的状态，不是库里那一行（2026-08-23）：D11 之后没人再把
    # `run.status` 改成 stale_unknown，原样透传 = 后端每重启一次就多一条永远
    # 「运行中」的会话，而停止按钮同时回 409。见 `run_liveness.observed_status`。
    state = observed.get(current_run.id, current_run.status) if current_run else "idle"
    return current_run, state, view


async def _routing_usage(db: AsyncSession, project_id: str, sessions) -> dict[str, int]:
    """Include the one-shot request exactly once, even when no worker was started."""
    ids = [s.session_id for s in sessions
           if (getattr(s, "platform_context_snapshot", None) or {}).get("automaticWorkspace")]
    if not ids:
        return {}
    rows = await db.execute(
        select(Command.session_id, func.sum(Command.payload["routeTokens"].as_integer()))
        .where(Command.project_id == project_id, Command.session_id.in_(ids),
               Command.idempotency_key.startswith("input:"))
        .group_by(Command.session_id)
    )
    return {sid: int(count or 0) for sid, count in rows}


async def session_navigation(
    db: AsyncSession, *, user: User, project: Project, sessions: list[SessionProjection]
) -> list[dict]:
    """Share the live execution/approval view without reading Git or context history."""
    if not sessions:
        return []
    capabilities = await effective_capabilities(db, user, project, api_names=True)
    tokens = dict((await db.execute(
        select(Run.session_id, func.sum(Run.total_tokens))
        .where(Run.project_id == str(project.id))
        .group_by(Run.session_id)
    )).all())
    routing = await _routing_usage(db, str(project.id), sessions)
    items = []
    for session in sessions:
        _, _, view = await session_execution_view(db, user=user, project=project, session=session)
        items.append({
            "id": session.session_id,
            "projectId": session.project_id,
            "title": session.title,
            "lifecycleStatus": session.lifecycle_status,
            "capabilities": capabilities,
            "updatedAt": session.updated_at,
            "executionView": view,
            "usage": {"totalTokens": int(tokens.get(session.session_id) or 0) + routing.get(session.session_id, 0)},
        })
    return items


async def latest_context_window(db: AsyncSession, *, tenant_id: str, session_id: str) -> dict | None:
    """这个会话的调度器上一次请求把窗口占到了哪里。

    只认**顶层** run 的报告（`parent_run_id IS NULL`）：子节点各有各的
    context，它们的占用说的不是"这个会话"。事件本身由 harness 每次 LLM
    响应后自报（`context.updated`），这里不算，只取最新的那一条 ——
    一个问题一个出处。
    """
    row = await db.scalar(
        select(ExecutionEvent)
        .where(
            ExecutionEvent.tenant_id == tenant_id,
            ExecutionEvent.session_id == session_id,
            ExecutionEvent.kind == "context.updated",
            ExecutionEvent.parent_run_id.is_(None),
        )
        .order_by(ExecutionEvent.occurred_at.desc(), ExecutionEvent.sequence.desc())
        .limit(1)
    )
    if row is None:
        return None
    return {**dict(row.payload or {}), "at": row.occurred_at, "runId": row.run_id}


async def session_response(
    db: AsyncSession, *, user: User, project: Project, session: SessionProjection
) -> dict:
    await db.refresh(session)
    creator = await db.get(User, session.created_by_user_id) if session.created_by_user_id else None
    driver_id = await current_driver_id(db, session)
    driver = await db.get(User, driver_id) if driver_id else None
    backend = (
        await db.get(ModelBackendConfig, session.model_backend_id)
        if session.model_backend_id
        else None
    )
    run_stats = (
        await db.execute(
            select(
                func.count(Run.id),
                func.coalesce(func.sum(Run.total_tokens), 0),
                func.sum(Run.cost),
                func.coalesce(func.sum(Run.retry_count), 0),
                func.count(Run.id).filter(Run.usage_coverage == "complete"),
                # 成本未知的 run 有几条。SQL 的 SUM **跳过 NULL** —— 29 个 run
                # 里 28 个 cost 是 NULL（真模型没配价格）、1 个是 demo stub 的
                # 0.000000，SUM 出来就是 0.000000，界面于是说"这个会话花了 0 块"。
                # 那不是"零"，是"不知道"。（2026-08-31 实测：5900 万 token 的
                # 会话显示 US$0.00。）
                func.count(Run.id).filter(
                    Run.cost.is_(None), Run.total_tokens > 0
                ),
            ).where(Run.session_id == session.session_id)
        )
    ).one()
    current_run, execution_state, execution_view = await session_execution_view(
        db, user=user, project=project, session=session
    )
    if current_run:
        from app.services.network_reviews import candidates, prompt

        execution_view["networkReviews"] = [
            {key: item[key] for key in (
                "eventId", "blockerId", "node", "host", "scope", "target",
                "reason", "whatFor", "ready",
            )} | {"prompt": prompt(item, _language_for(user))}
            for item in await candidates(db, session, current_run)
        ]
    # 「有多少没发布的改动」「有没有冲突」现算自 git（RFC X1）。从前它们是
    # change_items / merge_conflicts 两张表的计数 —— 而那两张表是 git 的投影，
    # 投影和事实分叉时不报错，只是把一个错的数字画在界面上。
    from app.services.session_changes import read_session_changes

    changes = await read_session_changes(str(project.id), session)
    unpublished = changes.files_changed
    from app.services.project_repository import get_project_repository
    repository = get_project_repository()
    workspace_data = (repository.workspace_catalogue(str(project.id)).read()
                      if (repository.project_path(str(project.id)) / ".git").exists() else {})
    binding = workspace_data.get("sessions", {}).get(session.session_id, {})
    pending = not binding and session.session_id in workspace_data.get("automatic", {})
    workspace_id = None if pending else binding.get("workspace_id", workspace_data.get("active", "primary"))
    workspace_info = workspace_data.get("workspaces", {}).get(workspace_id, {})
    migration_conflicts = workspace_data.get("migration", {}).get("conflicts", [])
    conflicts = len(changes.conflicting_paths) + len(migration_conflicts)
    run_count = int(run_stats[0] or 0)
    # 有任何一条**真跑过**的 run 成本未知，整个会话的成本就是未知 ——
    # 报一个把未知当零加出来的数，比不报更糟：它看起来像事实。
    # 前端已经会把 null 渲染成 "cost unavailable"（SessionIndex.tsx），
    # 这里只要别替它编一个数出来。
    unknown_cost_runs = int(run_stats[5] or 0)
    routing_tokens = (await _routing_usage(db, str(project.id), [session])).get(session.session_id, 0)
    cost_value = None if unknown_cost_runs or routing_tokens else run_stats[2]
    capabilities = await effective_capabilities(db, user, project, api_names=True)
    return {
        "id": session.session_id,
        "projectId": session.project_id,
        "title": session.title,
        "summary": session.summary,
        "lifecycleStatus": session.lifecycle_status,
        "recoveredFromSessionId": session.recovered_from_session_id,
        "recoverySourceRunId": session.recovery_source_run_id,
        "createdByUserId": session.created_by_user_id,
        "primaryDriverUserId": driver_id,
        "modelBackendId": session.model_backend_id,
        "researchSettingsSnapshotId": session.research_settings_snapshot_id,
        "researchSettingsContextHash": (
            session.research_settings_snapshot.get("context_hash")
            if isinstance(session.research_settings_snapshot, dict)
            else None
        ),
        "creator": ({"id": creator.id, "displayName": creator.display_name} if creator else None),
        "primaryDriver": (
            {"id": driver.id, "displayName": driver.display_name} if driver else None
        ),
        "primaryDriverName": driver.display_name if driver else None,
        "createdByName": creator.display_name if creator else None,
        # 版本 = git 提交。界面上那个自增的 r3 随第二份版本账一起走了 ——
        # 取代它的是一个**能拿去 git show 的**短 sha。
        "baseCommitSha": changes.base_commit,
        "headCommitSha": changes.head_commit,
        "projectAdvanced": changes.behind_by > 0,
        "behindBy": changes.behind_by,
        "aheadBy": changes.ahead_by,
        "gitBranch": changes.branch,
        "gitBaseCommitSha": changes.base_commit,
        "gitHeadCommitSha": changes.head_commit,
        "researchWorkspace": None if pending else {"id": workspace_id, "title": workspace_info.get("title", "Current research"),
                              "shared": workspace_id == "primary", "migrationConflicts": migration_conflicts},
        "modelBackend": (
            {
                "id": backend.id,
                "displayName": backend.display_name,
                "provider": backend.provider,
                "model": backend.model,
            }
            if backend
            else None
        ),
        "modelBackendName": backend.display_name if backend else None,
        "effectiveCapabilities": capabilities,
        "capabilities": capabilities,
        # 同上：会话状态 = **当前这一轮**的状态，不是"最新被更新的那条 run"。
        # 子 run 的 updated_at 天然晚于父 run，用 latest_run 会让会话顶部标签
        # 显示成子节点的状态（例如上一轮遗留子 run 的 "Needs input"）。
        # ── 呈现的是**现算**的状态，不是库里那一行（2026-08-23）─────────────
        #
        # D11 之后没人再把 `run.status` 改成 stale_unknown（判决不落盘）。于是
        # 这里原样透传 = 后端每重启一次就多一条永远「运行中」的会话，而停止
        # 按钮同时回 409「没有当前轮可停」。见 `run_liveness.observed_status`。
        "executionState": execution_state,
        # ── 前端唯一该读的那个答案 ──────────────────────────────────────────
        #
        # 上面那个 executionState 是 13 值枚举的原始投影，留给还没迁完的读点；
        # `executionView` 是同一份事实的**成品**：三态 + 在等什么 + 结局 +
        # 能不能停 / 能不能发。前端从此不再自己从 runs 列表推导 —— 那条路
        # 在 2026-08-27 让「Queued + 转圈 + 停不掉的停止按钮」三个说法同屏并存。
        "executionView": execution_view,
        "runCount": run_count,
        # 上传上限由后端说，前端照它做选文件时的预检 —— 一个数字一处出处。
        # 前端自己写一个常量的话，调上限那天它会继续按老数字放行，然后用户
        # 传完 3 GiB 才收到 413。
        "materialMaxBytes": settings.material_max_bytes,
        "unpublishedChangeCount": int(unpublished),
        "conflictCount": int(conflicts),
        "usage": {
            "totalTokens": int(run_stats[1] or 0) + routing_tokens,
            "cost": float(cost_value) if isinstance(cost_value, Decimal) else cost_value,
            "currency": "USD" if cost_value is not None else None,
            "coverage": "complete"
            if run_count and not routing_tokens and int(run_stats[4] or 0) == run_count
            else "partial",
        },
        # 上一次请求的窗口占用（顶层 run 的 `context.updated` 最新一条）。
        # 在飞的那一轮由事件流实时补，这里给的是"此刻已知的最新"。
        "contextWindow": await latest_context_window(
            db, tenant_id=session.tenant_id, session_id=session.session_id,
        ),
        "retryCount": int(run_stats[3] or 0),
        "createdAt": session.created_at,
        "updatedAt": session.updated_at,
        "archivedAt": session.archived_at,
    }
