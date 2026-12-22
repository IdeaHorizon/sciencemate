"""呈现层学术搜索：只交付 literature index，不启动研究产物流程。"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse

from app.auth import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.literature import (
    LiteratureSearchIn,
    LiteratureSearchOut,
    LiteraturePlanOut,
    LiteratureTranslateIn,
    LiteratureTranslateOut,
)
from app.services import school_library
from app.services.feed import bridge
from app.services.feed.literature_projection import literature_papers_root
from app.services.model_backends import select_effective_backend
from app.services.sse import sse_response
from app.services.user_interface import Language, language_on_screen, said_of, say
import os

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/plan", response_model=LiteraturePlanOut)
async def plan_literature(payload: LiteratureSearchIn, user: User = Depends(get_current_user), db=Depends(get_db),
                          lang: Language = Depends(language_on_screen)):
    backend = await select_effective_backend(db, user, role=bridge.REASONING_ROLE)
    if backend is None:
        raise HTTPException(status_code=503, detail=say(_NO_REASONING_MODEL, lang))
    try:
        result = await bridge.call(op="literature_search_plan", payload={"query": payload.query},
                                   result_type="literature_search_plan_result", backend=backend)
    except (bridge.BridgeUnavailable, RuntimeError) as exc:
        # Match the streamed search: retain the bridge's actionable failure
        # explanation, while unexpected runtime errors stay in the server log.
        detail = str(exc) if isinstance(exc, bridge.BridgeUnavailable) else ""
        message = say({"zh": "检索词生成未完成：{detail}",
                       "en": "Search planning did not complete: {detail}"},
                      lang, detail=detail) if detail else said_of(exc, lang, otherwise={
            "zh": "检索词生成未完成，请重试或检查模型配置。",
            "en": "Search planning did not complete. Retry or check the model settings."})
        raise HTTPException(status_code=503, detail=message) from exc
    for key in ("type", "request_id", "at"):
        result.pop(key, None)
    return LiteraturePlanOut.model_validate(result)


async def _school_search(query: str, user: User, limit: int | None, *, continuation=None) -> list[dict]:
    if continuation:
        return []  # Catalogue hits were delivered in the first processing batch.
    try:
        return await asyncio.to_thread(
            school_library.search, query,
            institution_id=str(user.institution_id), limit=limit,
        )
    except (OSError, sqlite3.Error, ValueError):
        logger.exception("Institutional catalogue search failed")
        return []

#: 三个端点同一句，写一份。
_NO_REASONING_MODEL = {"zh": "还没有可用的主推理模型，请在「设置 → 模型与密钥」中添加。",
                       "en": "No main reasoning model is available. Add one under Settings → Models & credentials."}
_STARTING = {"zh": "正在生成检索策略…", "en": "Generating a search strategy…"}


@router.post("/search", response_model=LiteratureSearchOut)
async def search_literature(payload: LiteratureSearchIn, user: User = Depends(get_current_user), db=Depends(get_db),
                            lang: Language = Depends(language_on_screen)) -> LiteratureSearchOut:
    backend = await select_effective_backend(db, user, role=bridge.REASONING_ROLE)
    if backend is None:
        raise HTTPException(status_code=503, detail=say(_NO_REASONING_MODEL, lang))
    # 学校馆藏检索与平台索引并行（#1235）；平台那边失败时把它收掉，别留下孤儿任务。
    school_task = asyncio.create_task(_school_search(payload.query, user, payload.limit, continuation=payload.continuation))
    try:
        result = await bridge.call(op="literature_search", payload={"query": payload.query, "limit": payload.limit, "remote_refresh": payload.remote_refresh, "continuation": payload.continuation, "per_category_limit": payload.per_category_limit, "pagination_scope": payload.pagination_scope}, result_type="literature_search_result", backend=backend)
    except (bridge.BridgeUnavailable, RuntimeError) as exc:
        school_task.cancel()
        raise HTTPException(status_code=503, detail=said_of(exc, lang, otherwise={
            "zh": "学术搜索失败，请稍后重试。", "en": "The literature search failed. Try again later."})) from exc
    result.pop("type", None)
    result.pop("request_id", None)
    # JSONL emitter 为每个事件统一附加时间戳；它属于传输元数据，不是
    # literature 搜索响应契约的一部分。
    result.pop("at", None)
    result = school_library.merge_search_results(result, await school_task, limit=payload.limit)
    return LiteratureSearchOut.model_validate(result)


@router.get("/school/search", response_model=LiteratureSearchOut)
async def search_school_library(
    query: str = Query(..., min_length=1, max_length=2000),
    limit: int | None = Query(default=None, ge=1),
    user: User = Depends(get_current_user),
) -> LiteratureSearchOut:
    """Search the school's catalogue without requiring the model or platform index."""
    rows = await _school_search(query, user, limit)
    result = school_library.merge_search_results(
        {"query": query, "papers": [], "candidate_count": 0,
         "source_counts": {}, "search_mode": "school_library"},
        rows, limit=limit,
    )
    return LiteratureSearchOut.model_validate(result)


@router.get("/school/fulltext/{record_id}")
async def school_fulltext(record_id: str, user: User = Depends(get_current_user),
                          lang: Language = Depends(language_on_screen)):
    """Demo institutional full text from the school-owned database."""
    if len(record_id) > 100:
        raise HTTPException(status_code=404, detail=say({"zh": "馆藏记录不存在", "en": "No such catalogue record"}, lang))
    try:
        content = await asyncio.to_thread(
            school_library.fulltext, record_id,
            institution_id=str(user.institution_id),
        )
    except (OSError, sqlite3.Error):
        logger.exception("Institutional full text lookup failed")
        raise HTTPException(status_code=503, detail=say({"zh": "馆藏暂不可用", "en": "The institutional catalogue is unavailable right now"}, lang)) from None
    if content is None:
        raise HTTPException(status_code=404, detail=say({"zh": "馆藏记录不存在或无权访问", "en": "No such catalogue record, or no access to it"}, lang))
    return PlainTextResponse(content, headers={"Cache-Control": "private, no-store"})


@router.post("/translate", response_model=LiteratureTranslateOut, name="translate_literature_page")
async def translate_visible_page(
    payload: LiteratureTranslateIn,
    request: Request,
    user: User = Depends(get_current_user),
    db=Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> LiteratureTranslateOut:
    """按需翻译当前可见页；独立请求，不阻塞学术索引搜索结果。"""
    # FastAPI has already consumed this POST body. Wait for the ASGI disconnect
    # without polling. Only interactive page translations are tied to this tab.
    async def disconnected():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    translation = asyncio.create_task(translate_literature_page(payload, user=user, db=db, lang=lang))
    closed = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait((translation, closed), return_when=asyncio.FIRST_COMPLETED)
        if translation in done:
            return translation.result()
        closed.result()
        raise HTTPException(status_code=499, detail=say({
            "zh": "已停止翻译离开的页面。", "en": "Translation stopped when the page closed."}, lang))
    finally:
        for task in (translation, closed):
            if not task.done():
                task.cancel()
        await asyncio.gather(translation, closed, return_exceptions=True)


async def translate_literature_page(
    payload: LiteratureTranslateIn, *, user: User, db,
    lang: Language = "en", background: bool = False,
) -> LiteratureTranslateOut:
    backend = await select_effective_backend(db, user, role=bridge.REASONING_ROLE)
    if backend is None:
        raise HTTPException(status_code=503, detail=say(_NO_REASONING_MODEL, lang))
    try:
        result = await bridge.call(
            op="literature_translate_page",
            payload={**payload.model_dump(), "background_translation": background},
            result_type="literature_translation_result",
            backend=backend,
        )
    except (bridge.BridgeUnavailable, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=said_of(exc, lang, otherwise={
            "zh": "翻译失败，请稍后重试。", "en": "Could not translate this page. Try again later."})) from exc
    for key in ("type", "request_id", "at"):
        result.pop(key, None)
    return LiteratureTranslateOut.model_validate(result)


@router.get("/asset")
async def literature_asset(
    doi: str = Query(..., min_length=1, max_length=300),
    kind: str = Query(..., pattern="^(pdf|figure)$"),
    name: str | None = Query(default=None, max_length=255),
    lang: Language = Depends(language_on_screen),
):
    """安全地提供共享 literature 目录中的 PDF/figure 文件。"""
    # 「论文文件在哪」问 literature_projection —— 投影层和下载接口读的必须是
    # 同一个目录，否则 Feed 里点得开的条目在这里 404。
    root = literature_papers_root()
    catalog = root / "literature_catalog.sqlite3"
    if not catalog.is_file():
        raise HTTPException(status_code=404, detail=say(
            {"zh": "本地文献 catalog 不存在", "en": "The local literature catalog does not exist"}, lang))
    normalized = unquote(doi).strip().lower()
    try:
        with sqlite3.connect(catalog) as conn:
            row = conn.execute(
                "SELECT article_dir, pdf_path, figure_path FROM papers WHERE lower(doi)=?",
                (normalized,),
            ).fetchone()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=say(
            {"zh": "读取本地文献 catalog 失败", "en": "Reading the local literature catalog failed"}, lang)) from exc
    if not row:
        raise HTTPException(status_code=404, detail=say(
            {"zh": "本地没有这篇论文的归档记录", "en": "There is no local archive record for this paper"}, lang))
    article_dir, pdf_path, figure_path = row
    try:
        article = Path(article_dir).resolve()
        if not article.is_relative_to(root):
            raise ValueError
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail=say(
            {"zh": "本地归档路径无效", "en": "The local archive path is invalid"}, lang)) from None

    candidates: list[Path] = []
    if kind == "pdf":
        if pdf_path:
            candidates.append(Path(pdf_path))
        candidates.extend((article / "paper").glob("*.pdf"))
    else:
        if name:
            candidates.append(article / "figure" / Path(unquote(name)).name)
        elif figure_path:
            candidates.append(Path(figure_path))
        candidates.extend(
            p for p in (article / "figure").iterdir()
            if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
        ) if (article / "figure").is_dir() else None
    target = next((p.resolve() for p in candidates if p.is_file()), None)
    if target is None or not target.is_relative_to(root):
        raise HTTPException(status_code=404, detail=say(
            {"zh": "本地没有可用的该资产", "en": "This asset is not available locally"}, lang))
    media = "application/pdf" if kind == "pdf" else None
    return FileResponse(target, media_type=media, filename=target.name)


@router.post("/search/stream")
async def search_literature_stream(payload: LiteratureSearchIn, user: User = Depends(get_current_user), db=Depends(get_db),
                                   lang: Language = Depends(language_on_screen)):
    """流式返回学术搜索阶段，最后发送完整 index 结果。"""
    backend = await select_effective_backend(db, user, role=bridge.REASONING_ROLE)
    if backend is None:
        raise HTTPException(status_code=503, detail=say(_NO_REASONING_MODEL, lang))

    async def events():
        queue: asyncio.Queue[dict] = asyncio.Queue()
        school_task = asyncio.create_task(_school_search(payload.query, user, payload.limit, continuation=payload.continuation))

        task = None
        try:
            started = time.monotonic()

            # 连接建立后立即通知前端
            yield (
                "data: "
                + json.dumps(
                    {
                        "type": "progress",
                        "stage": "strategy",
                        "detail": say(_STARTING, lang),
                        "progress_percent": 3,
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )

            async def on_progress(event: dict) -> None:
                await queue.put(
                    {
                        "type": "progress",
                        **{k: v for k, v in event.items() if k != "type"},
                    }
                )

            task = asyncio.create_task(
                bridge.call(
                    op="literature_search",
                    payload={
                        "query": payload.query,
                        "limit": payload.limit,
                        "remote_refresh": payload.remote_refresh,
                        "continuation": payload.continuation,
                        "per_category_limit": payload.per_category_limit,
                        "pagination_scope": payload.pagination_scope,
                    },
                    result_type="literature_search_result",
                    backend=backend,
                    on_progress=on_progress,
                )
            )

            last_heartbeat = started
            current_progress = {
                "stage": "strategy",
                "detail": say(_STARTING, lang),
                "progress_percent": 3,
            }

            while not task.done() or not queue.empty():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=0.25)

                    if event.get("type") == "progress":
                        current_progress = {
                            "stage": str(event.get("stage") or "search"),
                            "detail": str(event.get("detail") or say({"zh": "正在检索…", "en": "Searching…"}, lang)),
                            "progress_percent": int(
                                event.get("progress_percent")
                                or current_progress["progress_percent"]
                            ),
                        }

                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

                except asyncio.TimeoutError:
                    now = time.monotonic()

                    # 模型等待期间每 5 秒发送一次心跳
                    if not task.done() and now - last_heartbeat >= 5.0:
                        elapsed = int(now - started)

                        heartbeat = {
                            "type": "progress",
                            "stage": current_progress["stage"],
                            "detail": current_progress["detail"] + say(
                                {"zh": "（本轮检索累计 {n} 秒）", "en": " (search elapsed: {n} s)"},
                                lang, n=elapsed),
                            "elapsed_seconds": elapsed,
                            "progress_percent": current_progress["progress_percent"],
                        }

                        yield (
                            "data: "
                            + json.dumps(heartbeat, ensure_ascii=False)
                            + "\n\n"
                        )

                        last_heartbeat = now

            try:
                result = task.result()

                for key in ("type", "request_id", "at"):
                    result.pop(key, None)

                result = school_library.merge_search_results(
                    result, await school_task, limit=payload.limit,
                )
                validated = LiteratureSearchOut.model_validate(result)

                done_event = {
                    "type": "done",
                    **validated.model_dump(),
                }

                yield f"data: {json.dumps(done_event, ensure_ascii=False)}\n\n"

            except Exception as exc:
                # SSE 响应头已经发出后，异常不能再由 FastAPI 改成普通 5xx；必须
                # 变成流内 error 事件，否则浏览器只会永远停在最后一条 progress。
                # Keep the bridge's actionable explanation; unexpected exception
                # types and stack traces belong in logs, not the product message.
                logger.warning(
                    "literature search result handling failed: %s", type(exc).__name__, exc_info=True)
                detail = str(exc) if isinstance(exc, bridge.BridgeUnavailable) else ""
                error_event = {
                    "type": "error",
                    "message": say({"zh": "检索结果处理失败：{detail}",
                                    "en": "Could not process the search results: {detail}"},
                                   lang, detail=detail) if detail else say(
                        {"zh": "无法处理检索结果，请重试。",
                         "en": "Could not process the search results. Try again."}, lang),
                }

                yield f"data: {json.dumps(error_event, ensure_ascii=False)}\n\n"
        finally:
            tasks = [pending for pending in (task, school_task) if pending is not None]
            for pending in tasks:
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


    return sse_response(events(), release=db)
