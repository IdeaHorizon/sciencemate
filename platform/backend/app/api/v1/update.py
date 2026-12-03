"""自更新：查、装、重启。机制全在 `services/self_update.py`，这里只是三个口。

个人档：本机用户点了就装（接口只听 127.0.0.1）。组织档：装更新会换掉整台
服务器的 harness，只许 institution_admin。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from app.services.sse import sse_response
from pydantic import BaseModel

from app import assembly
from app.auth import get_current_user
from app.config import settings, the_data_root
from app.services import developer_source as ds
from app.services import release_feed
from app.services import self_update as su
from app.services.user_interface import Language, language_on_screen, say

router = APIRouter()
_install_lock = threading.Lock()
# Keep an install alive if the window closes during its progress stream.
_install_tasks: set[asyncio.Task] = set()


def _harness_dir() -> Path | None:
    root = (settings.harness_root or "").strip()
    return Path(root).expanduser() if root else None


def _may_install(user) -> bool:
    if assembly.profile_name() == "personal":
        return True
    return getattr(user, "role", None) == "institution_admin"


def _check(lang: Language):
    from app import launcher

    # 更新源由装配层回答（显式配置 > 包里烧的发行 > 出厂值）：专业版的更新在
    # 私有仓库，这里若直读 settings 就永远只认公开仓库。
    return su.check_for_update(the_data_root(), _harness_dir(), assembly.update_source(),
                               release_feed.get_json, release_feed.get_bytes, lang=lang,
                               developer_mode=launcher.RUNNING_DECLARED_CHECKOUT)


@router.get("/version")
async def get_installed_version() -> dict:
    """装着的是哪一版 —— 只读本机的版本标记，不碰网络（侧栏底部每次渲染都问它）。

    `GET /update` 会去更新源查一遍（几百毫秒到几秒，离线时要等超时），拿它来显示一个
    版本号太贵。两处说的版本出自同一个函数（`describe_installed`），不会分叉。
    """
    version, installed_from = await asyncio.to_thread(su.describe_installed, the_data_root(), _harness_dir())
    return {"version": version, "installed_from": installed_from}


@router.get("/update")
async def get_update_status(lang: Language = Depends(language_on_screen)) -> dict:
    status, _manifest, _source, _assets = await asyncio.to_thread(_check, lang)
    return {**status.as_dict(), "connection_mode": release_feed.connection_mode(),
            "connection_editable": assembly.profile_name() == "personal"
            and not settings.remote_runtime_token and settings.update_connection_mode is None}


class UpdateConnectionWrite(BaseModel):
    mode: Literal["system", "direct"]


@router.put("/update/connection")
async def set_update_connection(body: UpdateConnectionWrite, user=Depends(get_current_user),
                                lang: Language = Depends(language_on_screen)) -> dict:
    if (assembly.profile_name() != "personal" or settings.remote_runtime_token
            or settings.update_connection_mode is not None):
        raise HTTPException(403, detail=say({
            "zh": "此处的更新连接方式由部署配置管理。",
            "en": "The deployment configuration manages update connections here."}, lang))
    await asyncio.to_thread(release_feed.write_connection_mode, body.mode)
    return {"mode": release_feed.connection_mode()}


@router.post("/update/install")
async def install_update(request: Request, user=Depends(get_current_user),
                         lang: Language = Depends(language_on_screen)):
    if not _may_install(user):
        raise HTTPException(status_code=403, detail=say(
            {"zh": "只有组织管理员可以安装更新。",
             "en": "Only an organisation administrator can install updates."},
            lang))

    if not _install_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail=say(
            {"zh": "更新正在进行，请等待完成。", "en": "An update is already in progress. Please wait."}, lang))

    loop = asyncio.get_running_loop()
    events: asyncio.Queue[dict] = asyncio.Queue()
    streaming = "text/event-stream" in request.headers.get("accept", "")
    last_stage, last_sent, last_bytes = "", 0.0, 0

    def progress(event: dict) -> None:
        nonlocal last_stage, last_sent, last_bytes
        if not streaming:
            return
        now = time.monotonic()
        first_bytes = last_bytes == 0 and event.get("downloaded_bytes", 0) > 0
        complete = event.get("downloaded_bytes") == event.get("total_bytes")
        if event["stage"] == last_stage and now - last_sent < 0.1 and not first_bytes and not complete:
            return
        last_stage, last_sent, last_bytes = event["stage"], now, event.get("downloaded_bytes", 0)
        loop.call_soon_threadsafe(events.put_nowait, {"type": "progress", **event})

    def _install_body():
        progress({"stage": "checking", "downloaded_bytes": 0, "total_bytes": None, "bytes_per_second": 0})
        status, manifest, source, assets = _check(lang)
        if status.staged_version and status.self_updatable:
            return status, status.staged_version
        if status.error:
            # status.error 已经是这一屏的语言了，两边写同一句。
            raise su.UpdateError(status.error, en=status.error)
        if manifest is None or not status.available_version:
            return status, None
        archive_url = source.archive_url_for(manifest["archive"], assets)
        # manifest 带 extras（壳等）就连第二个归档一起下 —— 两个要么都到位要么都不算。
        extras_url = (source.archive_url_for(manifest["extras"]["archive"], assets)
                      if manifest.get("extras") else None)
        su.download_and_stage(the_data_root(), manifest, archive_url, release_feed.stream, extras_url=extras_url,
                              from_version=status.installed_version, notes_url=source.page_url, on_progress=progress)
        return status, manifest["version"]

    def _install():
        try:
            status, staged = _install_body()
            return {**status.as_dict(), "staged_version": staged or status.staged_version,
                    "restart_exit_code": su.RESTART_EXIT_CODE}
        finally:
            _install_lock.release()

    if not streaming:
        # Older installed clients still expect one JSON response.
        try:
            return await asyncio.to_thread(_install)
        except su.UpdateError as exc:
            raise HTTPException(status_code=409, detail=exc.said_in(lang)) from exc

    async def run():
        try:
            result = await asyncio.to_thread(_install)
            await events.put({"type": "done", "status": result})
        except Exception as exc:
            message = exc.said_in(lang) if isinstance(exc, su.UpdateError) else say(
                {"zh": f"更新失败：{exc}", "en": f"Update failed: {exc}"}, lang)
            await events.put({"type": "error", "message": message})

    task = asyncio.create_task(run())
    _install_tasks.add(task)
    task.add_done_callback(_install_tasks.discard)

    async def stream():
        while True:
            try:
                event = await asyncio.wait_for(events.get(), timeout=10)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            if event["type"] in ("done", "error"):
                break

    return sse_response(stream(), release=None)


@router.post("/update/acknowledge")
async def acknowledge_update(user=Depends(get_current_user)) -> dict:
    """人看过「已更新到 X」了：之后不再提。"""
    return {"acknowledged": su.acknowledge_update(the_data_root())}


@router.post("/update/restart")
async def restart_for_update(user=Depends(get_current_user),
                             lang: Language = Depends(language_on_screen)) -> dict:
    if not _may_install(user):
        raise HTTPException(status_code=403, detail=say(
            {"zh": "只有组织管理员可以重启服务器。", "en": "Only an organisation administrator can restart the server."},
            lang))
    staged = su.staged_version(the_data_root())
    # Maintenance restart is useful even at the same version/source (for
    # example after a failed diagnostic). Authentication/administrator policy
    # and the existing desktop owner-preserving restart path still apply.
    from app.services import diagnostics_process
    try:
        await diagnostics_process.prepare_restart()
    except diagnostics_process.DiagnosticsUnavailable as exc:
        raise HTTPException(status_code=503, detail={"code": exc.code, "message": say({
            "zh": "尚未确认诊断进程清理，暂未安排重启。",
            "en": "Diagnostics cleanup is unconfirmed; restart was not scheduled."}, lang)},
            headers={"Retry-After": "30"}) from None
    try:
        su.schedule_restart()
    except Exception:
        diagnostics_process.cancel_restart()
        raise
    return {"restarting": True, "staged_version": staged, "exit_code": su.RESTART_EXIT_CODE}


# ───────────────────────────────────────────── 开发者模式：从源码 checkout 跑

def _the_running_app() -> Path:
    """现在这个进程的后端 `app/` 住在哪 —— 「开发者模式在不在跑」就是拿它和声明比。"""
    import app

    return Path(app.__file__).resolve().parent


def _describe(lang: Language) -> dict:
    from app import launcher

    return ds.describe(the_data_root(), _the_running_app(), lang,
                       started_by_developer_mode=launcher.RUNNING_DECLARED_CHECKOUT)


def _only_on_the_desktop(lang: Language) -> None:
    """组织服务器没有「我自己的 checkout」—— 它是部署出来的，版本归 server_update 管。"""
    if assembly.profile_name() != "personal":
        raise HTTPException(status_code=403, detail=say(
            {"zh": "开发者模式仅适用于桌面版。",
             "en": "Developer mode is only available in the desktop app."},
            lang))


class DeveloperSourceWrite(BaseModel):
    source_root: str


@router.get("/update/developer")
async def get_developer_source(lang: Language = Depends(language_on_screen)) -> dict:
    """声明了哪个源码目录、合不合格、现在跑的是不是它、要不要重启。"""
    _only_on_the_desktop(lang)
    return await asyncio.to_thread(_describe, lang)


@router.put("/update/developer")
async def set_developer_source(body: DeveloperSourceWrite, user=Depends(get_current_user),
                               lang: Language = Depends(language_on_screen)) -> dict:
    """把桌面版指到一个源码 checkout。先验目录合不合格再写 —— 写一个不合格的目录等于
    「设了但没生效」，关于页上看起来像开着、实际跑的还是随包那份。重启后生效。"""
    _only_on_the_desktop(lang)
    try:
        checkout = await asyncio.to_thread(ds.inspect, body.source_root)
    except ds.DeveloperSourceError as exc:
        raise HTTPException(status_code=400, detail=exc.said_in(lang)) from exc
    ds.write_declared(the_data_root(), str(checkout.root))
    return await asyncio.to_thread(_describe, lang)


@router.delete("/update/developer")
async def clear_developer_source(user=Depends(get_current_user),
                                 lang: Language = Depends(language_on_screen)) -> dict:
    """撤掉声明：下次启动回到随包 / 载荷那份。"""
    _only_on_the_desktop(lang)
    ds.write_declared(the_data_root(), None)
    return await asyncio.to_thread(_describe, lang)
