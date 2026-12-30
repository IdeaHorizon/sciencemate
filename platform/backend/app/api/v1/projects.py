"""Project management API endpoints."""

import hashlib
import json
import logging
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models.execution import BLOCKER_RESOLVED_RUN_STATUSES, SessionProjection
from app.models.project import (
    EntryType,
    Project,
    ProjectConfig,
    ProjectMembership,
    ProjectStatus,
)
from app.models.user import User
from app.policies import can_access_project, has_project_capability, my_project_ids
from app.schemas.project import (
    ProjectConfigUpdate,
    ProjectCreate,
    ProjectDetailResponse,
    ProjectResponse,
    ProjectUpdate,
)
from app.services import refusals
from app.services.user_interface import Language, language_for, language_on_screen, said_of, say

router = APIRouter()


def _personal_deletion_maintenance():
    from app.assembly import can_choose_project_folders
    if not can_choose_project_folders() or settings.remote_runtime_token:
        raise HTTPException(403, "Deletion residue maintenance is available on your personal desktop")


@router.get("/deletion-residue")
async def deletion_residue(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _personal_deletion_maintenance()
    from app.services.project_deletion import find_deletion_residue
    return {"items": await find_deletion_residue(db)}


@router.post("/deletion-residue/{project_id}/cleanup", status_code=204)
async def clean_deletion_residue(project_id: str, user: User = Depends(get_current_user),
                                  db: AsyncSession = Depends(get_db),
                                  lang: Language = Depends(language_on_screen)):
    _personal_deletion_maintenance()
    from app.services.project_deletion import OpenProjectJobs, delete_residue
    try:
        await delete_residue(db, project_id)
    except (OSError, ValueError, RuntimeError, OpenProjectJobs) as exc:
        await db.rollback()
        logging.getLogger(__name__).exception("Project residue cleanup failed for %s", project_id)
        raise HTTPException(409, detail={"code": "project_cleanup_incomplete", "message": said_of(
            exc, lang, otherwise={"zh": "清理尚未完成，请检查应用日志，修复后可重试。",
                                  "en": "Cleanup is incomplete. Check the application logs, fix the error and retry."})}) from exc


async def _project_response(db: AsyncSession, user: User, project: Project) -> dict:
    from app.services.sessions import effective_capabilities

    member_count = await db.scalar(
        select(func.count())
        .select_from(ProjectMembership)
        .where(
            ProjectMembership.project_id == project.id,
            ProjectMembership.removed_at.is_(None),
        )
    )
    active_session_count = await db.scalar(
        select(func.count())
        .select_from(SessionProjection)
        .where(
            SessionProjection.project_id == str(project.id),
            SessionProjection.lifecycle_status == "active",
        )
    )
    capabilities = await effective_capabilities(db, user, project, api_names=True)
    # 上面那几个计数/能力查询会 autoflush，server-side onupdate 让 updated_at
    # 过期。在异步边界内显式 refresh，别让 Pydantic 触发隐式 async IO。
    await db.refresh(project)
    from app.services import other_homes

    mine = project.owner_id == user.id or bool(await db.scalar(
        select(ProjectMembership.id).where(
            ProjectMembership.project_id == project.id,
            ProjectMembership.user_id == user.id,
            ProjectMembership.removed_at.is_(None),
        )))
    from app.policies import stewards_it
    from app.services.project_repository import get_project_repository, run_in_repository_thread

    from app.services.project_locations import ProjectLocationError
    try:
        root_folder = await run_in_repository_thread(get_project_repository().project_path, str(project.id))
    except ProjectLocationError:
        # A replaced folder must not take unrelated projects out of the list.
        root_folder = None

    return {
        **ProjectResponse.model_validate(project).model_dump(),
        "root_folder": str(root_folder) if root_folder else None,
        "mine": mine,
        "can_archive": await stewards_it(db, user, project),
        "capabilities": capabilities,
        "member_count": int(member_count or 0),
        "active_session_count": int(active_session_count or 0),
        # 这个函数只画**本机库里**那些行，所以家永远是"这台机器"。桌面把别处的
        # 项目并进清单时会按那条连接重写这个字段 —— 组织服务器自己答这一句时也
        # 是对的：项目确实住在它身上。
        "home": other_homes.at_home_here(),
    }


@router.get("/folders")
async def project_folders(
    path: str | None = Query(None, max_length=4096),
    user: User = Depends(get_current_user),
    lang: Language = Depends(language_on_screen),
) -> dict:
    from app.assembly import can_choose_project_folders
    from app.services.project_locations import ProjectLocationError, list_project_folders
    from app.services.project_repository import get_project_repository, run_in_repository_thread

    if not can_choose_project_folders():
        return {"available": False}
    try:
        return await run_in_repository_thread(
            list_project_folders, get_project_repository().repository_root, path,
        )
    except ProjectLocationError as exc:
        raise HTTPException(status_code=422, detail=exc.said_in(lang)) from exc


@router.post("/", response_model=ProjectResponse, status_code=201)
async def create_project(
    data: ProjectCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    """建一个项目 —— 在本机，或者在某个组织里。

    家在**出生这一刻**挑，默认本机。挑了组织的话，项目是那台服务器建的：它的
    记录、仓库、会话从出生起就只有一份在那儿（`RFC_ORGANISATION_IS_A_PROJECT_HOME`
    A2）。不是"本机建完同步过去"—— 两处各一份就是两个真相源。
    """
    from app.assembly import can_choose_project_folders
    from app.services.remote_servers import PREFIX as REMOTE_PREFIX

    if data.root_folder is not None and (
        (data.home and not data.home.startswith(REMOTE_PREFIX)) or not can_choose_project_folders()
    ):
        raise HTTPException(status_code=422, detail=say({
            "zh": "组织项目的存储位置由服务器管理。请为本机项目选择根文件夹。",
            "en": "Organisation project storage is managed by the server. Choose a root folder for a local project.",
        }, lang))

    if data.home:
        from app.services import other_homes

        try:
            return await other_homes.create_it_elsewhere(
                data.home, data.model_dump(exclude={"home"}, mode="json"), lang=lang)
        except other_homes.ThereIsNoSuchHomeError as refused:
            raise HTTPException(
                status_code=refused.desktop_status, detail=refused.said_in(lang)
            ) from refused

    from app.services.project_locations import ProjectLocationError
    from app.services.project_repository import ProjectRepositoryError
    from app.services.project_service import create_project

    try:
        result = await create_project(
            db=db,
            owner_id=user.id,
            name=data.name,
            description=data.description,
            research_domain=data.research_domain,
            entry_type=data.entry_type or EntryType.FUZZY_IDEA,
            operation_mode=data.operation_mode,
            reporting_level=data.reporting_level,
            preferred_model=data.preferred_model,
            lang=lang,
            root_folder=data.root_folder,
            deliverable_target=(
                data.deliverable_target.model_dump(exclude_none=True)
                if data.deliverable_target is not None
                else None
            ),
        )
    except ProjectLocationError as exc:
        raise HTTPException(status_code=422, detail=exc.said_in(lang)) from exc
    except (OSError, ProjectRepositoryError) as exc:
        raise HTTPException(status_code=422, detail=said_of(exc, lang, otherwise={
            "zh": "无法在这个位置创建项目，请检查文件夹权限和磁盘空间后重试。",
            "en": "Could not create the project here. Check folder permissions and free disk space, then try again.",
        })) from exc
    response = await _project_response(db, user, result["project"])
    # A remote client can read this project as soon as it receives the 201.
    await db.commit()
    return response


@router.get("/", response_model=list[ProjectResponse])
async def list_projects(
    status: ProjectStatus | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """这个人看得见的项目 —— 本机的，加上每个组织里的。

    一份清单，按家分组（侧栏就是这么画的）。连不上的那台机器用上一次问到的名字，
    标着 `reachable: false` 灰着摆 —— 用户的项目不该因为一台机器关着就消失一半。

    **一台没连过任何组织的桌面上，这个函数和从前逐字一样**：没有连接就没有要问
    的人（`other_homes.the_ones_that_live_elsewhere` 返回空）。组织服务器自己也一样 ——
    它的数据根里没有连接清单。
    """
    from app.services import other_homes

    # 「我的项目」—— 管理员也一样；组里别的项目在组织页（`/organisation/projects`）。
    query = select(Project).where(Project.id.in_(my_project_ids(user)))
    if status:
        query = query.where(Project.status == status)
    query = query.order_by(Project.updated_at.desc())
    result = await db.execute(query)
    here = [
        {**await _project_response(db, user, item), "home": other_homes.at_home_here()}
        for item in result.scalars().all()
    ]
    elsewhere = await other_homes.the_ones_that_live_elsewhere()
    if status:
        elsewhere = [row for row in elsewhere if row.get("status") == status.value]
    # 本机的在前 —— 那是这台机器自己的东西，而且永远答得出来。
    return here + elsewhere


@router.get("/{project_id}", response_model=ProjectDetailResponse)
async def get_project(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    query = select(Project).options(selectinload(Project.config)).where(Project.id == project_id)
    result = await db.execute(query)
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    if not await can_access_project(db, user, project):
        raise HTTPException(status_code=403, detail=say(refusals.NOT_AUTHORIZED_FOR_PROJECT, language_for(user)))

    return {
        **await _project_response(db, user, project),
        "config": project.config,
    }


@router.get("/{project_id}/repository", response_model=dict)
async def get_project_repository_status(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    if not await can_access_project(db, user, project):
        raise HTTPException(status_code=403, detail=say(refusals.NOT_AUTHORIZED_FOR_PROJECT, language_for(user)))
    from app.services.project_repository import (
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    repository = get_project_repository()
    try:
        status = await run_in_repository_thread(repository.status, project_id)
    except ProjectRepositoryError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "project_repository_unavailable", "message": said_of(exc, lang, otherwise={
                "zh": "无法读取项目文件，请稍后重试。", "en": "Could not read the project files. Try again later."})},
        ) from exc
    return {
        "projectId": project_id,
        "repositoryId": project_id,
        "schemaVersion": 2,
        "authority": "git",
        "defaultBranch": "main",
        "branch": status.branch,
        "headCommitSha": status.head_commit,
        "clean": status.clean,
    }


async def _authorize_repository_read(
    db: AsyncSession,
    user: User,
    project_id: str,
    session_id: str | None,
) -> None:
    """读工作区文件的三道准入：项目在、看得见、会话属于这个项目。

    tree / file / raw 三条路由问的是同一个问题。抄三份的话，加固只会落在
    其中一份上，而另外两份看起来一样能跑 —— 这类分叉不会有任何一层报错。
    """
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    if not await can_access_project(db, user, project):
        raise HTTPException(status_code=403, detail=say(refusals.NOT_AUTHORIZED_FOR_PROJECT, language_for(user)))
    if session_id:
        session = await db.scalar(
            select(SessionProjection).where(
                SessionProjection.project_id == project_id,
                SessionProjection.session_id == session_id,
            )
        )
        if not session:
            raise HTTPException(status_code=404, detail=say(refusals.SESSION_NOT_FOUND, language_for(user)))


@router.get("/{project_id}/catalog", response_model=dict)
async def get_project_catalog(
    project_id: str,
    session_id: str | None = Query(default=None, alias="sessionId"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db), lang: Language = Depends(language_on_screen),
) -> dict:
    """这个项目产出了什么 —— **一个问题，一个答案**。

    ## 为什么加这条路由

    2026-09-09 之前，同一个问题有六个地方各自回答（Project files 扫 Git 树、
    Artifacts 面读 artifacts 表、交付物条读 deliverables 复制品、Research state
    读单个 artifact、会话变更面板读 change-set、收尾清单扫冻结账本）。同一篇
    论文可能出现在三处、各有各的名字，也可能一处都没有 —— 而分叉不报错。

    ## 判决全部来自 harness，后端一个字都不重算

    交付物是什么、哪些是框架内务、伴随文件怎么找 —— 全在 `core.catalog`。
    后端在这里做的只有两件事：鉴权，以及把工作区相对路径原样端出去
    （前端拿它去 `/repository/raw` 取字节，两边用的是同一个 worktree）。

    ⚠️ 每一项的 `files` 是**agent 写进 metadata 的数据**，按不可信输入处理：
    `core.catalog` 只放行"落在工作区里、盘上真的存在"的路径，绝对路径与
    工作区外的一律丢弃。这条不是格式讲究 —— 渲染层对外部 URL 是零点击外泄。
    """
    await _authorize_repository_read(db, user, project_id, session_id)

    from app.services.harness_contract import HarnessContractUnavailable
    from app.services.project_repository import (
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    repository = get_project_repository()
    try:
        if session_id:
            workspace = await run_in_repository_thread(
                repository.session_status, project_id, session_id
            )
            root = workspace.path
        else:
            root = (await run_in_repository_thread(repository.status, project_id)).path
    except ProjectRepositoryError as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={
            "zh": "无法读取这个工作区。", "en": "Could not read this workspace."})) from exc

    try:
        from app.services.harness_contract import catalog_module

        catalog = catalog_module()
    except HarnessContractUnavailable as exc:
        # 缺 HARNESS_ROOT 时说清是**部署没配好**，不要回一个空目录 ——
        # 空目录看起来和"这个项目还没产出东西"一模一样。
        raise HTTPException(
            status_code=503,
            detail=said_of(exc, lang, otherwise={
                "zh": "无法加载成果：执行环境不可用。",
                "en": "Could not load outputs: the execution environment is unavailable."}),
        ) from exc

    entries = await run_in_repository_thread(catalog.build, root)
    grouped = catalog.by_tier(entries)
    return {
        "schemaVersion": 1,
        "sessionId": session_id,
        "entries": [entry.as_dict() for entry in entries],
        "counts": {tier: len(rows) for tier, rows in grouped.items()},
    }


_CONCERN_SEVERITY_RANK = {"critical": 0, "high": 0, "major": 1, "moderate": 2, "minor": 3, "low": 3}


def _extract_review_detail(body: str | None, metadata: dict) -> dict | None:
    """从 review_critique 的 JSON 正文 + metadata 提炼结构化审稿摘要（供研究流程图展示）。"""
    parsed: dict = {}
    if isinstance(body, str) and body.strip():
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                parsed = obj
        except (ValueError, TypeError):
            parsed = {}
    meta = metadata if isinstance(metadata, dict) else {}
    verdict = str(parsed.get("verdict") or meta.get("verdict") or "").strip()
    summary = str(parsed.get("summary") or "").strip()
    rec_raw = parsed.get("recommended_action")
    rec_action = ""
    rec_target = ""
    if isinstance(rec_raw, dict):
        rec_action = str(rec_raw.get("action") or "").strip()
        rec_target = str(rec_raw.get("target_node") or "").strip()
    elif isinstance(rec_raw, str):
        rec_action = rec_raw.strip()
    if not rec_action:
        rec_action = str(meta.get("recommended_action") or "").strip()
    if not rec_target:
        rec_target = str(meta.get("recommended_target_node") or "").strip()

    raw_concerns = parsed.get("concerns")
    concerns: list[dict] = []
    if isinstance(raw_concerns, list):
        for item in raw_concerns:
            if not isinstance(item, dict):
                continue
            sev = str(item.get("severity") or "major").strip().lower()
            title = str(item.get("title") or item.get("summary") or "").strip()
            desc = str(item.get("description") or item.get("suggestion") or "").strip()
            if not title and not desc:
                continue
            concerns.append({
                "severity": sev,
                "title": (title or desc)[:180],
                "description": desc[:280] if title else "",
            })
        concerns.sort(key=lambda c: _CONCERN_SEVERITY_RANK.get(c["severity"], 2))

    n_concerns = len(concerns) if concerns else int(meta.get("n_concerns") or 0)
    n_critical = (
        sum(1 for c in concerns if c["severity"] in {"critical", "high"})
        if concerns
        else int(meta.get("n_critical_concerns") or 0)
    )
    if parsed.get("_composed_by") == "reviewer_critique_lands_hook":
        review_incomplete = True
    else:
        review_incomplete = bool(parsed.get("review_incomplete", meta.get("review_incomplete")))
    if not verdict and not summary and not concerns and not rec_action and not review_incomplete:
        return None
    return {
        "verdict": verdict,
        "summary": summary[:600],
        "recommendedAction": rec_action,
        "recommendedTargetNode": rec_target,
        "nConcerns": n_concerns,
        "nCriticalConcerns": n_critical,
        "reviewIncomplete": review_incomplete,
        "topConcerns": concerns[:3],
    }


def _current_evidence_path(root, ref, digests):
    """Offer the working file as evidence only while its bytes match the observation."""
    from core.closing_manifest import _relative_to_workspace
    from core.secrets import is_sensitive_path

    if not isinstance(ref, dict) or ref.get("status") != "available" or not isinstance(ref.get("path"), str):
        return None
    expected = ref.get("sha256")
    if not isinstance(expected, str) or not expected:
        return None
    path = _relative_to_workspace(ref["path"], root)
    if not path or is_sensitive_path(path):
        return None
    if path not in digests:
        try:
            file = root / path
            if not file.is_file() or file.stat().st_size > 16 * 1024 * 1024:
                return None
            with file.open("rb") as stream:
                digests[path] = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            return None
    return path if digests[path] == expected.removeprefix("sha256:") else None


def _flow_metadata(kind, meta):
    """The session inspector needs a brief for each save. Detail remains in the repository."""
    fields = ["parent_dispatch_id"]
    if kind == "analysis_report":
        fields += ["record", "finding", "responds_to_message_id", "author_declared_provisional"]
    elif kind == "research_state":
        fields += ["version", "parent_version", "verdict", "change_reason", "plan_version", "hypotheses",
                   "completed_experiments", "gaps", "next_steps", "research_question"]
    elif kind == "manuscript":
        fields.append("snapshot_for_run_id")
    result = {key: meta[key] for key in fields if key in meta}
    if kind == "manuscript" and isinstance(meta.get("scientific_assignment_responses"), list):
        result["scientific_assignment_responses"] = [
            {key: row[key] for key in ("artifact_id", "version", "content_hash", "response_status", "reported_action")
             if key in row} for row in meta["scientific_assignment_responses"] if isinstance(row, dict)]
    return result


@router.get("/{project_id}/repository/records", response_model=dict)
async def get_project_records(
    project_id: str,
    session_id: str | None = Query(default=None, alias="sessionId"),
    artifact_type: str | None = Query(default=None, alias="type"),
    include_history: bool = Query(default=False, alias="includeHistory"),
    view: Literal["flow"] | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db), lang: Language = Depends(language_on_screen),
) -> dict:
    """账本上的记录 head（类型 / 名字 / 路径 / 版本 / 冻结 / metadata）。

    研究记录是原生文件 + 一份账本（RFC 2026-09-12 §6）。正文走
    `/repository/raw?path=`，**事实**走这里：正文文件本身不带类型、版本、出处，
    也不带 research_state 那种结构化 metadata（假说裁决表）。界面此前按文件名
    正则去猜 head 在哪、再拆 JSON 信封拿 metadata —— 两个都不该由界面猜。

    `includeHistory=true` 时附带每条记录的完整版本历史（`head.saves`）以及
    `review_critique` 的结构化审稿摘要，供研究流程图还原版本跃迁与审稿打回因果。

    判读全在 harness（`core.ledger`），后端只鉴权 + 端出去。
    """
    await _authorize_repository_read(db, user, project_id, session_id)

    from app.services.harness_contract import HarnessContractUnavailable
    from app.services.project_repository import (
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    repository = get_project_repository()
    try:
        if session_id:
            workspace = await run_in_repository_thread(
                repository.session_status, project_id, session_id
            )
            root = workspace.path
        else:
            root = (await run_in_repository_thread(repository.status, project_id)).path
    except ProjectRepositoryError as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={
            "zh": "无法读取这个工作区。", "en": "Could not read this workspace."})) from exc

    try:
        from app.services.harness_contract import ledger_module

        ledger = ledger_module()
    except HarnessContractUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail=said_of(exc, lang, otherwise={
                "zh": "无法加载研究记录：执行环境不可用。",
                "en": "Could not load research records: the execution environment is unavailable."}),
        ) from exc

    def _read() -> dict:
        store = ledger.workspace_store(root)
        workspace_path = Path(root)
        heads = store.heads()
        from core.review_observations import manuscript_review_history, manuscript_review_status
        reviews = manuscript_review_history(store, heads) if include_history else {}
        evidence_digests = {}
        rows = []
        for head in heads.values():
            if artifact_type and head.artifact_type != artifact_type:
                continue
            item: dict = {
                "id": head.artifact_id,
                "type": head.artifact_type,
                "name": head.name,
                "path": head.path,
                "version": head.version,
                "frozen": bool(head.frozen_version),
                "frozenVersion": head.frozen_version,
                "frozenAt": head.frozen_at,
                "createdAt": head.created_at,
                "producedByNodeType": head.produced_by_node_type,
                "producedByRunId": head.produced_by_run_id,
                "contentHash": head.sha256,
                "metadata": _flow_metadata(head.artifact_type, head.metadata) if view == "flow" else head.metadata,
            }
            if include_history:
                history: list[dict] = []
                for save in head.saves:
                    save_version = int(save.get("version") or 1)
                    save_meta = dict(save.get("metadata") or {})
                    entry: dict = {
                        "version": save_version,
                        "createdAt": str(save.get("created_at") or ""),
                        "path": str(save.get("path") or head.path),
                        "producedByNodeType": str(
                            save.get("produced_by_node_type") or ""
                        ),
                        "producedByRunId": str(
                            save.get("produced_by_run_id") or ""
                        ),
                        "metadata": _flow_metadata(head.artifact_type, save_meta) if view == "flow" else save_meta,
                        "contentHash": save.get("sha256"),
                    }
                    if head.artifact_type in {"analysis_report", "manuscript"}:
                        from core.closing_manifest import _relative_to_workspace
                        if save_meta.get("record") == "scientific_assessment":
                            paths = []
                            for ref in save_meta.get("evidence_observations") or []:
                                path = _current_evidence_path(workspace_path, ref, evidence_digests)
                                if path and path not in paths:
                                    paths.append(path)
                            entry["evidencePaths"] = paths
                        elif head.artifact_type == "manuscript":
                            snapshot = save_meta.get("delivery_snapshot") or {}
                            directory = snapshot.get("root") if isinstance(snapshot, dict) else None
                            if isinstance(directory, str):
                                name = "manuscript.pdf" if save_meta.get("pdf_sha256") else "manuscript-source.zip"
                                path = _relative_to_workspace(str(PurePosixPath(directory) / name), workspace_path)
                                if path and (workspace_path / path).is_file():
                                    entry["openablePath"] = path
                    if head.artifact_type == "manuscript":
                        linked = reviews.get((head.artifact_id, save_version, save.get("sha256")), [])
                        entry["reviewHistory"] = linked
                        entry["reviewAtSave"] = manuscript_review_status(
                            save_meta, [row for row in linked if row["at"] <= entry["createdAt"]])
                    if view != "flow" and isinstance(save.get("amendment"), dict):
                        entry["amendment"] = save["amendment"]
                    if head.artifact_type == "review_critique":
                        review_detail = _extract_review_detail(
                            store.body_for_save(head, save), save_meta
                        )
                        if review_detail is not None:
                            entry["reviewDetail"] = review_detail
                    history.append(entry)
                item["history"] = history
                if head.artifact_type == "review_critique":
                    head_detail = (
                        history[-1].get("reviewDetail")
                        if history
                        else _extract_review_detail(None, head.metadata)
                    )
                    if head_detail is not None:
                        item["reviewDetail"] = head_detail
            rows.append(item)
        rows.sort(key=lambda r: (r["createdAt"], r["id"]))
        return {"records": rows}

    payload = await run_in_repository_thread(_read)
    return {"schemaVersion": 1, "sessionId": session_id, **payload}


@router.get("/{project_id}/repository/tree", response_model=dict)
async def get_project_repository_tree(
    project_id: str,
    session_id: str | None = Query(default=None, alias="sessionId"),
    path: str = Query(default="", max_length=1_000),
    expanded: list[str] | None = Query(default=None, max_length=64),
    view: Literal["listing", "materials"] = "listing",
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    """列举工作区里 `path` 那一层 —— 不传 path 就是根。

    schemaVersion 3 起是**一层一层**给的，不再是一个被静默切到 5000 条的平坦
    列表。`truncated` / `totalEntries` / `totalFiles` 是响应的一部分：到顶了要
    说出来，界面不许把"我只拿到这么多"显示成"一共就这么多"。
    """
    await _authorize_repository_read(db, user, project_id, session_id)
    from app.services.project_repository import (
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    if any(not item or len(item) > 1000 for item in expanded or ()):
        raise HTTPException(status_code=422, detail="Invalid directory path")
    repository = get_project_repository()
    try:
        if view == "materials":
            from app.services.turn_inputs import upload_claims
            inventory = await run_in_repository_thread(
                repository.material_inventory, project_id, session_id=session_id,
            )
            # Project viewers may see shared inputs. Drafts and retry handles
            # belong only to the actor who actually uploaded those bytes.
            rows = [row for row in inventory["entries"]
                    if not row.get("staged") or row.get("uploadedBy") == str(user.id)]
            if session_id and any(row.get("staged") for row in rows):
                claims = await upload_claims(db, session_id, user.id)
                for row in rows:
                    if row.get("staged") and (claim := claims.get(row["uploadId"])):
                        if row["uploadId"] in claim.explicit_only:
                            continue
                        del row["uploadId"]
                        if claim.retryable:
                            row["retryOf"] = claim.input_id
            return {"entries": rows}
        listing = await run_in_repository_thread(
            repository.file_tree, project_id, session_id=session_id, path=path, expanded=expanded or (),
        )
    except ProjectRepositoryError as exc:
        raise HTTPException(status_code=409, detail=said_of(exc, lang, otherwise={
            "zh": "无法打开这个文件夹。", "en": "Could not open this folder."})) from exc
    return {"schemaVersion": 3, "sessionId": session_id, **listing}


@router.get("/{project_id}/repository/file", response_model=dict)
async def get_project_repository_file(
    project_id: str,
    path: str = Query(min_length=1, max_length=1_000),
    session_id: str | None = Query(default=None, alias="sessionId"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> dict:
    await _authorize_repository_read(db, user, project_id, session_id)
    from app.services.project_repository import (
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    try:
        return await run_in_repository_thread(
            get_project_repository().read_worktree_file, project_id, path, session_id=session_id
        )
    except ProjectRepositoryError as exc:
        raise HTTPException(status_code=404, detail=said_of(exc, lang, otherwise={
            "zh": "无法打开这个文件。", "en": "Could not open this file."})) from exc


@router.get(
    "/{project_id}/repository/raw",
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def get_project_repository_raw(
    project_id: str,
    path: str = Query(min_length=1, max_length=1_000),
    session_id: str | None = Query(default=None, alias="sessionId"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
    run_id: Annotated[str | None, Query(alias="runId", max_length=128)] = None,
) -> Response:
    """工作区文件的**字节**出口 —— 图、PDF、以及任何非文本产出。

    在这条路由之前，节点产出的 PNG 和论文 PDF 在 API 层面就是取不到的：
    `/repository/file` 把内容解码成 UTF-8 字符串，二进制一律回 `content: null`。
    界面上因此只剩一个文件名。

    ## 三个响应头都不是装饰

    - `X-Content-Type-Options: nosniff` —— 我们按扩展名给类型（见 file_media），
      不许浏览器改主意去嗅探内容。
    - `Content-Security-Policy: sandbox` —— 这里送出的是 **agent 写的文件**。
      正常渲染路径上前端拿的是 blob（响应头不随 blob 走，所以不受影响），但
      直接访问这个 URL 时，sandbox 让它落进一个不透明源：即使内容是 HTML 或
      带脚本的 SVG，也够不着 API 源上的任何东西。生产环境前后端同源，少了
      这一条就是"任意文件 → 同源脚本执行"。
    - `Content-Disposition: inline` —— 目的是"打开看"，不是"下载"。文件名走
      RFC 5987，中文文件名才不会在这里变成乱码。
    """
    await _authorize_repository_read(db, user, project_id, session_id)
    from app.services.file_media import media_type_for
    from app.services.project_repository import (
        ProjectFileTooLargeError,
        ProjectRepositoryError,
        get_project_repository,
        run_in_repository_thread,
    )

    # A historical message denotes the producing run's workspace. Resolve it
    # server-side, never trust a path or a workspace supplied by the message.
    pin = {}
    if run_id is not None:
        from app.models.execution import Run

        run = await db.get(Run, run_id)
        if not session_id or not run or run.project_id != project_id or run.session_id != session_id:
            raise HTTPException(404, "Unknown research run")
        origin = ((run.summary or {}).get("researchWorkspace") or {}).get("id")
        if origin:
            pin["origin"] = origin
        else:
            session = await db.get(SessionProjection, session_id)
            if (session.platform_context_snapshot or {}).get("automaticWorkspace"):
                raise HTTPException(404, "Unknown research workspace")
    try:
        safe, body = await run_in_repository_thread(
            get_project_repository().read_worktree_bytes,
            project_id,
            path,
            session_id=session_id,
            max_bytes=settings.project_file_preview_max_bytes,
            **pin,
        )
    # 顺序要紧：TooLarge 是 ProjectRepositoryError 的子类，放在后面永远走不到，
    # "文件太大"就会被报成"文件不存在"。
    except ProjectFileTooLargeError as exc:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "project_file_too_large",
                "message": exc.said_in(lang),
                "sizeBytes": exc.size_bytes,
                "maxBytes": exc.max_bytes,
            },
        ) from exc
    except ProjectRepositoryError as exc:
        raise HTTPException(status_code=404, detail=said_of(exc, lang, otherwise={
            "zh": "无法打开这个文件。", "en": "Could not open this file."})) from exc

    filename = PurePosixPath(safe).name
    return Response(
        content=body,
        media_type=media_type_for(safe),
        headers={
            "Content-Disposition": (
                f"inline; filename*=UTF-8''{quote(filename, safe='')}"
            ),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            # 产出会被重跑覆盖（同一个 fig1.png 换了内容）。缓存住等于研究员
            # 看着旧图讨论新结果。
            "Cache-Control": "private, no-cache",
        },
    )


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: str,
    data: ProjectUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    if not await has_project_capability(db, user, project, "manage_settings"):
        raise HTTPException(
            status_code=403,
            detail=say(refusals.missing_capability("manage_settings"), language_for(user)),
        )

    update_data = data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(project, field, value)
    await db.flush()
    from app.services.project_record import commit_project_record

    await commit_project_record(
        db, project=project, user=user, message="project: update metadata"
    )
    return await _project_response(db, user, project)






@router.post("/{project_id}/archive", response_model=ProjectResponse)
async def archive_project(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """归档 = 冻结：只读、不再开会话、后台不再替它干活；什么都不丢，能恢复。负责人或组织管理员。"""
    from app.services import project_lifecycle

    project = await project_lifecycle.archive(db, user, project_id)
    return await _project_response(db, user, project)


@router.post("/{project_id}/restore", response_model=ProjectResponse)
async def restore_project(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """恢复一个归档的项目（负责人或组织管理员）。"""
    from app.services import project_lifecycle

    project = await project_lifecycle.restore(db, user, project_id)
    return await _project_response(db, user, project)


@router.patch("/{project_id}/config", response_model=dict)
async def update_project_config(
    project_id: str,
    data: ProjectConfigUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    proj_result = await db.execute(select(Project).where(Project.id == project_id))
    project = proj_result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    if not await has_project_capability(db, user, project, "manage_settings"):
        raise HTTPException(
            status_code=403,
            detail=say(refusals.missing_capability("manage_settings"), language_for(user)),
        )

    result = await db.execute(
        select(ProjectConfig).where(ProjectConfig.project_id == project_id).with_for_update()
    )
    config = result.scalar_one_or_none()
    if not config:
        raise HTTPException(status_code=404, detail=say({"zh": "找不到项目设置", "en": "Project config not found"}, language_for(user)))

    update_data = data.model_dump(exclude_unset=True)
    if "resource_budget" in update_data:
        budget = data.resource_budget
        update_data["resource_budget"] = (budget.model_dump(exclude_none=True) or None) if budget else None
    previous_approval = (config.operation_mode, config.autonomous_authorized_risk_classes)
    if "operation_mode" in update_data and "autonomous_authorized_risk_classes" not in update_data:
        # A mode-only choice revokes the legacy wildcard even when selecting
        # unattended. Keep the narrow grants in the DB, not a stale UI copy.
        grants = config.autonomous_authorized_risk_classes
        if isinstance(grants, list) and any(str(c).strip() == "*" for c in grants):
            update_data["autonomous_authorized_risk_classes"] = [
                c for c in grants if str(c).strip() != "*"
            ]
    if "execution_target" in update_data:
        # 写法与「这台机器上有没有」在这里核；存进去一个起不来的目标，症状要到下一条命令
        # 才出现，而且是在 worker 里（RFC_WINDOWS_EXECUTION_TARGETS D2）。
        import asyncio

        from app.services.execution_targets import TargetRejectedError, normalise

        try:
            update_data["execution_target"] = await asyncio.to_thread(
                normalise, update_data["execution_target"])
        except TargetRejectedError as exc:
            raise HTTPException(status_code=422, detail=exc.said_in(language_for(user))) from exc
    if "deliverable_target" in update_data:
        dt = update_data.pop("deliverable_target")
        intent = dict(config.research_intent or {})
        if dt is None:
            intent.pop("deliverable_target", None)
        else:
            intent["deliverable_target"] = {k: v for k, v in dict(dt).items() if v is not None}
        config.research_intent = intent or None
    for field, value in update_data.items():
        setattr(config, field, value)
    approval_changed = previous_approval != (
        config.operation_mode, config.autonomous_authorized_risk_classes,
    )
    await db.flush()
    from app.services.project_record import commit_project_record

    await commit_project_record(
        db, project=project, user=user, message="project: update platform settings"
    )

    # ── 改完设置要**送到**正在跑的那一轮 ────────────────────────────────────
    #
    # 自主档（`operation_mode` + `autonomous_authorized_risk_classes`）不是一条
    # 事后生效的偏好，它决定"下一个决策点要不要停下来问人"。而 worker 手里只有
    # 一份**派发时**的快照，派发只在有人说话时发生 —— 一轮无人值守跑几十分钟、
    # 经过十几个决策点，中间一次派发都没有。
    #
    # 2026-08-23 会话 e46448f0 实测：人在一轮跑到一半时切成「连续」，19 分钟后
    # 那个 post-node 决策照样停下来问人；直到人手动答复（那才产生了一次派发），
    # 后面的决策点才开始自动放行。UI 上白纸黑字改了，落库也改了，就是没到现场。
    #
    # 落库仍然是权威（推不动的会话下次派发自然会带上），这里只负责让活着的
    # 那些**立刻**跟上。
    from app.services.harness_sessions import harness_session_manager
    from app.services.local_execution import (
        project_autonomy_policy,
        review_pending_decisions,
    )

    await db.commit()
    policy = await project_autonomy_policy(db, project)
    await harness_session_manager.broadcast_autonomy(str(project.id), policy, db=db)
    if approval_changed and policy.mode != "assisted":
        review_pending_decisions(str(project.id))
    return {"status": "updated"}


@router.delete("/{project_id}", status_code=204)
async def delete_project(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> None:
    """Delete only after its workers, files and associated rows are removed."""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    from app.policies import stewards_it
    permitted = (await stewards_it(db, user, project) if project.deletion_requested_at
                 else await has_project_capability(db, user, project, "manage_settings"))
    if not permitted:
        raise HTTPException(
            status_code=403,
            detail=say(refusals.missing_capability("manage_settings"), language_for(user)),
        )

    from app.services.project_deletion import OpenProjectJobs, delete_owned_project
    try:
        await delete_owned_project(db, project)
    except (OSError, ValueError, RuntimeError, OpenProjectJobs) as exc:
        await db.rollback()
        logging.getLogger(__name__).exception("Project deletion incomplete for %s", project_id)
        raise HTTPException(status_code=409, detail={
            "code": "project_deletion_incomplete",
            "message": said_of(exc, lang, otherwise={
                "zh": "项目删除尚未完成，请检查应用日志，修复清理错误后重试删除。",
                "en": "Project deletion is incomplete. Check the application logs, fix the cleanup error and retry."}),
            "project_id": project_id,
        }) from exc


# ── Intake Interview（2026-09-05 删）─────────────────────────────────────
#
# 两个端点（`intake/generate` / `intake/submit`）加一个 `app/core/intake.py`
# 访谈引擎。**前端零调用方**：`api.intakeGenerate` / `api.intakeSubmit` 定义了
# 但没有任何界面调它们。它们是后端**自己那份 LLM 客户端**（`app/llm/`）唯一
# 剩下的生产消费者 —— 平台只有一套 agent loop（harness），后端再持一份模型
# 接入就是第二处凭据、第二处 provider 路由、第二处重试策略，且两处会各自演化。
#
# 删而不是搬：一个没有调用方的功能，搬到桥上只是把没人走的路挪了个地方。
# 真需要访谈时，它属于 harness 的一个节点，不属于 App Server。

@router.get("/{project_id}/blockers", response_model=dict)
async def list_project_blockers(
    project_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """节点报告的阻塞（v2.1）。

    `report_blocker` 是新架构的一等机制：节点不自己硬扛，也不静默失败 ——
    它报事实 + 证据 + 需求，由调度器或人来决定怎么解。此前这个信号只以
    `run.blocked` 事件存在，用户要一条条翻 run 的事件流才看得到，等于看不到。

    阻塞是**项目级**的问题（"我这个项目现在卡在哪"），所以在这里做成项目级
    查询，而不是让前端逐个 run 拉事件流去拼 —— 那样既慢又会随 run 数增长。

    `stale`：报阻塞之后这个 run 又走到了终态且不是失败态 —— 说明它后来自己
    解开了或被替代了。仍然列出来（历史可审计），但标记出来，别让用户去处理
    一个已经不存在的问题。
    """
    from app.models.execution import ExecutionEvent, Run, RunStatus

    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    if not await can_access_project(db, user, project):
        raise HTTPException(status_code=403, detail=say(refusals.NOT_AUTHORIZED_FOR_PROJECT, language_for(user)))

    rows = (
        await db.execute(
            select(ExecutionEvent, Run)
            .join(Run, Run.id == ExecutionEvent.run_id)
            .where(
                ExecutionEvent.project_id == project_id,
                ExecutionEvent.kind == "run.blocked",
            )
            .order_by(ExecutionEvent.occurred_at.desc())
            .limit(limit)
        )
    ).all()

    _RESOLVED = BLOCKER_RESOLVED_RUN_STATUSES
    blockers = []
    for event, run in rows:
        payload = event.payload if isinstance(event.payload, dict) else {}
        blockers.append({
            "id": payload.get("blockerId") or event.id,
            "runId": run.id,
            "sessionId": event.session_id,
            "reportingNode": payload.get("reportingNode") or run.node_type or "",
            "category": payload.get("category") or "other",
            "summary": payload.get("summary") or "",
            "requestedAction": payload.get("requestedAction") or "",
            "suggestedOwner": payload.get("suggestedOwner") or "",
            "retryableAfterChange": bool(payload.get("retryableAfterChange", True)),
            "evidencePaths": list(payload.get("evidencePaths") or []),
            "reportedAt": event.occurred_at.isoformat(),
            "runStatus": str(run.status),
            "stale": run.status in _RESOLVED,
        })
    return {"schemaVersion": 1, "projectId": project_id, "blockers": blockers}


@router.get("/{project_id}/jobs", response_model=dict)
async def get_project_jobs(
    project_id: str,
    session_id: str | None = Query(default=None, alias="sessionId"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db), lang: Language = Depends(language_on_screen),
) -> dict:
    """这个项目跑过哪些受管作业、各自怎么结束的（#941）。

    ## 为什么加这条路由

    观测面此前答不出「作业的真实终态、退出状态、调度器作业号」—— 十九个路由
    里一个都没有。于是评测只能把这些维度记成 NOT_OBSERVABLE，或者更糟：
    从 chat 文案、catalog 里有没有产物、退出码摘要去**推断**。

    ## 判决全部来自 harness

    终态、是否还开着、超时比 —— 全在 `core.jobs.JobRecord` 上算好了。
    后端在这里只做鉴权和端出去，一个字不重算（同 `get_project_catalog`）。

    ## 读不出来要说读不出来

    `core.jobs.observe()` 在登记表存在但读不动时**抛**，这里翻成 503 ——
    **不回空清单**。空清单看起来和「这个项目一个作业都没跑过」一模一样，
    而那正是 #941 点名要避免的推断。登记表不存在则如实返回空：
    那是"确实还没有作业"，两件事必须分开。
    """
    await _authorize_repository_read(db, user, project_id, session_id)

    from app.services.harness_contract import HarnessContractUnavailable
    from app.services.project_homes import the_job_ledger_of
    from app.services.project_repository import run_in_repository_thread

    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=say(refusals.PROJECT_NOT_FOUND, language_for(user)))
    # 登记表在**项目的家**（`core.jobs._jobs_path` = state.project_root，
    # 即 `<projects_home>/<项目>/jobs.jsonl`）。
    # 这里从前读的是项目仓库 / 会话工作区的根 —— 那里没有任何人写这个文件，于是这条路由对每个项目
    # 都答「一个作业都没跑过」（2026-09-24 读出来的）；之后改成按人拼，因为那时一个项目几个人各有
    # 一份。现在项目层一个项目一份（`docs/RFC_PROJECT_HOME_20260924.md`）。`sessionId` 只用来鉴权。
    ledgers = [the_job_ledger_of(str(project.id))]

    try:
        from app.services.harness_contract import jobs_module

        jobs = jobs_module()
    except HarnessContractUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail=said_of(exc, lang, otherwise={
                "zh": "无法加载作业：执行环境不可用。",
                "en": "Could not load jobs: the execution environment is unavailable."}),
        ) from exc

    def read_them() -> list:
        return [record for directory in ledgers for record in jobs.observe(directory)]

    try:
        records = await run_in_repository_thread(read_them)
    except jobs.JobsLedgerUnreadable as exc:
        # 读不动就说读不动。降级成空清单等于告诉调用方"没跑过作业"。
        raise HTTPException(
            status_code=503,
            detail=said_of(exc, lang, otherwise={
                "zh": "无法读取作业记录。", "en": "Could not read the job records."}),
        ) from exc

    return {
        "jobs": [
            {
                "jobId": r.job_id,
                "purpose": r.purpose,
                "nodeType": r.node_type,
                "runId": r.run_id,
                "status": r.status,
                "schedulerJobId": r.scheduler_job_id,
                "pid": r.pid,
                "resources": r.resources,
                "startedAt": r.started_at or None,
                "lastCheckedAt": r.last_checked_at or None,
                "elapsedSeconds": r.elapsed_s,
                "etaSeconds": r.eta_s,
                "overrunRatio": r.overrun_ratio,
                "lastProgress": r.last_progress,
                "note": r.note,
            }
            for r in records
        ],
        "total": len(records),
    }
