"""科研资讯流 —— 知道你在研究什么的领域日报。"""

from __future__ import annotations

from app.services.feed.profile import journal_display_name

import logging
import json
import asyncio
import mimetypes
import re
import sqlite3
import httpx
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import String, cast, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import assembly
from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models.feed import (
    FeedEngagement,
    FeedEngagementAction,
    FeedSaveFolder,
    FeedItem,
    FeedItemKind,
    FeedSource,
    FeedVisibility,
)
from app.models.project import Project
from app.models.user import User

from app.schemas.feed import (
    CurationOut,
    CurationWrite,
    DomainCatalogOut,
    DomainGroup,
    DomainOption,
    EngagementWrite,
    FeedCard,
    FeedItemOut,
    SaveFolderWrite,
    SaveFolderOut,
    SaveFoldersOut,
    SaveLocationWrite,
    FeedStatusOut,
    FeedTodayOut,
    FeedProgressOut,
    InterestsOut,
    InterestsWrite,
    JournalSubscription,
    ScholarSubscription,
    SubscriptionsOut,
    SubscriptionsWrite,
    SubscriptionSearchOut,
    SavedPaperWrite,
    SharedLinkWrite,
    SourceHealthOut,
)
from app.services.feed import (
    canonical,
    curation,
    digest,
    discovery,
    domains as domain_service,
    ranking,
)
from app.services.feed import bridge as feed_bridge
from app.services.feed.copy import t
from app.services.feed import profile as profile_service
from app.services.feed import thumbnail
from app.services.feed.image_proxy import ImageUnavailable, fetch as fetch_image
from app.services.feed import journal_covers
from app.services.feed.literature_projection import literature_papers_root
from app.services.feed.link_preview import LinkRejected, fetch_preview
from app.services.harness_contract import HarnessContractUnavailable
from app.services import harness_kb
from app.services import refusals
from app.services.user_interface import (
    SCREEN_LANGUAGE_HEADER, Language, language_for, language_on_screen, language_said_by, say,
)

logger = logging.getLogger(__name__)

router = APIRouter()

#: 每批推荐条数；候选池仍由 ranking.candidate_items 的窗口限制。
FEED_PAGE_SIZE = 21


def _item_paper_doi(item: FeedItem) -> str:
    extra = item.extra if isinstance(item.extra, dict) else {}
    for identifier in (extra.get("doi"), extra.get("catalog_key"), getattr(item, "canonical_key", "")):
        value = unquote(str(identifier or "")).strip().lower()
        match = re.fullmatch(r"(?:doi:\s*|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/[^\s?#]+)", value)
        if match:
            return match.group(1)
    match = re.search(r"10\.\d{4,9}/[^\s?#]+", unquote(str(item.url or "")), re.I)
    return match.group(0).rstrip(".,;)").lower() if match else ""


def _local_literature_figure(item: FeedItem) -> Path | None:
    """Return an already archived literature figure for a feed item's DOI.

    The feed request must never trigger a publisher/PDF download.  The harvester
    prepares these assets in the background; this helper only performs a catalog
    lookup and serves a file that is already on the shared literature volume.
    """
    extra = item.extra if isinstance(item.extra, dict) else {}
    doi = _item_paper_doi(item)
    catalog_key = str(extra.get("catalog_key") or extra.get("doi") or doi).strip().lower()
    if not catalog_key:
        return None
    root = literature_papers_root()
    catalog = root / "literature_catalog.sqlite3"
    if not catalog.is_file():
        return None
    try:
        with sqlite3.connect(catalog) as conn:
            row = conn.execute(
                "SELECT figure_path, metadata_json FROM papers WHERE lower(doi)=?", (catalog_key,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    try:
        from shared.contrib.paper_image_policy import image_record_rejection_reason
        metadata = json.loads(row[1] or "{}")
        if image_record_rejection_reason(metadata.get("image") or {}, paper_doi=doi or metadata.get("doi")):
            return None
        figure = Path(row[0]).resolve()
        # 「标题卡」(title_card) 是 harvester 拿不到真图时生成的自绘占位图：
        # 纯色底 + 描边框 + 标题，和论文插图样式割裂。feed 自己在三级供给里
        # 画「生成封面」(generated_cover)——渐变底、加粗标题、来源，全站统一。
        # 两个占位方案并存会让卡片图一半描边框、一半渐变封面。所以这里只认
        # 真实插图，title_card 回落到 generated_cover。判据取文件名后缀
        # `_title_card`：这是 generate_title_card 唯一且固定的输出命名，不像
        # metadata 里的 fallback/method 字段在历史数据里并不同时存在（查
        # `$.image.fallback` 会漏掉旧数据，且 NULL 会整行误判）。
        if "_title_card" in figure.name:
            return None
        if not figure.is_file() or not figure.is_relative_to(root):
            return None
        if not _valid_figure(figure):
            return None
        return figure
    except (OSError, ValueError):
        return None


def _image_media_type(path: Path) -> str:
    """Return a browser-safe MIME type for an archived image file."""
    guessed, _encoding = mimetypes.guess_type(path.name)
    return guessed if guessed and guessed.startswith("image/") else "application/octet-stream"


#: 本地 literature figure 至少要这个尺寸才配当卡片配图（排除 favicon / logo）。
_MIN_FIGURE_WIDTH = 100
_MIN_FIGURE_HEIGHT = 60


def _valid_figure(path: Path) -> bool:
    """本地 literature figure 必须是真实位图、且够大，才配当卡片配图。

    harvester 从着陆页抓图时可能把一个 SVG（期刊 logo / 图标，常是 80×80）
    按 ``.png`` 落盘（``method=html_meta_or_img`` 且无尺寸校验），Pillow 打不开
    这种「SVG 文本冒充 PNG」。同理，过小的图标（favicon 那类）也没有信息量。
    这里在 feed 侧兜底：打不开或太小的，一律不算有效插图，让条目回退到
    生成封面（generated_cover）。
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - 依赖缺失是部署问题，放宽不拦
        return True
    try:
        from shared.contrib.paper_image_policy import image_bytes_rejection_reason
        if image_bytes_rejection_reason(path.read_bytes()):
            return False
        with Image.open(path) as im:
            width, height = im.size
    except Exception:
        return False
    return width >= _MIN_FIGURE_WIDTH and height >= _MIN_FIGURE_HEIGHT


def _eligible_feed_item(item: FeedItem) -> bool:
    """Fail closed for rebuildable literature projections."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    return not extra.get("literature_catalog") or extra.get("literature_eligible") is True


def _labels(slugs: list, lang: str = "zh") -> list[str]:
    """域的人读名。词表读不到时返回 slug 本身，不让整个响应垮掉 ——
    这一层的失败方式应该是"标签不好看"，不是"资讯流打不开"。

    `lang` 来自这个人自己的界面设置（`services/user_interface`）。中英两套名
    都在 `core/domain_registry.py` 里，与 slug 同处一处 —— 平台不存第二份。
    """
    try:
        return [domain_service.label(str(s), lang=lang) for s in slugs or ()]
    except HarnessContractUnavailable:
        return [str(s) for s in slugs or ()]


def _to_out(
    item: FeedItem,
    *,
    source_names: dict[str, str] | None = None,
    author_names: dict[str, str] | None = None,
    saved_ids: frozenset[str] = frozenset(),
    saved_folders: dict[str, str | None] | None = None,
    opened_ids: frozenset[str] = frozenset(),
    lang: str = "zh",
) -> FeedItemOut:
    return FeedItemOut(
        id=str(item.id),
        kind=item.kind,
        title=item.title,
        url=item.url,
        summary=item.summary,
        title_zh=item.title if (item.extra or {}).get("cnki_local") else None,
        abstract_zh=item.summary if (item.extra or {}).get("cnki_local") else None,
        authors=list(item.authors or []),
        venue=journal_display_name(item.venue) if item.venue else item.venue,
        published_at=item.published_at,
        domains=[str(s) for s in (item.domains or [])],
        domain_labels=_labels(item.domains, lang),
        source_name=(source_names or {}).get(item.source_id or ""),
        author_display_name=(author_names or {}).get(item.author_user_id or ""),
        saved=str(item.id) in saved_ids,
        saved_folder_id=(saved_folders or {}).get(str(item.id)),
        viewed=str(item.id) in opened_ids,
        extra=item.extra if isinstance(item.extra, dict) else {},
    )


async def _prepare_feed_items(items: list[FeedItemOut]) -> list[FeedItemOut]:
    """List, detail and saved items do not pass through the recommendation snapshot."""
    from app.services.feed.literature_projection import prepare_paper_text
    if items:
        await asyncio.to_thread(prepare_paper_text, items)
    return await _attach_cached_translations(items)


async def _attach_cached_translations(items: list[FeedItemOut]) -> list[FeedItemOut]:
    """Read the shared index cache once for this response, without a model call."""
    def load():
        import sys
        root = settings.harness_root or str(Path(__file__).resolve().parents[5])
        if root not in sys.path:
            sys.path.insert(0, root)
        from nodes.literature.tools.local_index import LocalPaperIndex
        from app.services.feed.literature_projection import literature_papers_root
        index = LocalPaperIndex(str(literature_papers_root() / "literature_catalog.sqlite3"))
        records = [{"title": item.title[:1000], "abstract": item.summary or ""} for item in items]
        index.hydrate_translations(records)
        return records
    if not items:
        return items
    records = await asyncio.to_thread(load)
    for item, record in zip(items, records):
        item.title_zh = item.title_zh or record.get("title_zh")
        item.abstract_zh = item.abstract_zh or record.get("abstract_zh")
    return items


async def _lookup_names(db: AsyncSession, items: list[FeedItem]) -> tuple[dict, dict]:
    """一次查完源名和作者名 —— 不要在渲染循环里逐条查库。"""
    source_ids = {i.source_id for i in items if i.source_id}
    author_ids = {i.author_user_id for i in items if i.author_user_id}
    sources: dict[str, str] = {}
    authors: dict[str, str] = {}
    if source_ids:
        rows = await db.execute(
            select(FeedSource.id, FeedSource.name).where(FeedSource.id.in_(source_ids))
        )
        sources = {row[0]: row[1] for row in rows}
    if author_ids:
        rows = await db.execute(
            select(User.id, User.display_name).where(User.id.in_(author_ids))
        )
        authors = {row[0]: row[1] for row in rows}
    return sources, authors


async def _saved_folders(db: AsyncSession, *, user_id: str) -> dict[str, str | None]:
    rows = await db.execute(
        select(FeedEngagement.item_id, FeedEngagement.folder_id).where(
            FeedEngagement.user_id == user_id,
            FeedEngagement.action == FeedEngagementAction.SAVE,
        )
    )
    return {str(item_id): str(folder_id) if folder_id else None for item_id, folder_id in rows}


async def _saved_ids(db: AsyncSession, *, user_id: str) -> frozenset[str]:
    return frozenset(await _saved_folders(db, user_id=user_id))


async def _require_save_folder(
    db: AsyncSession, user: User, folder_id: str | UUID | None, *, for_write: bool = False
) -> str | None:
    if folder_id is None:
        return None
    try:
        identifier = str(UUID(str(folder_id)))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=t("error.folder_not_found", language_for(user))
        ) from exc
    ownership = (FeedSaveFolder.id == identifier, FeedSaveFolder.user_id == user.id)
    if for_write and db.get_bind().dialect.name == "sqlite":
        # Acquire the writer lock before changing saves. SQLite does not support
        # SELECT FOR UPDATE and personal databases may not enforce foreign keys.
        result = await db.execute(
            update(FeedSaveFolder).where(*ownership).values(name=FeedSaveFolder.name)
        )
        folder = identifier if result.rowcount else None
    else:
        query = select(FeedSaveFolder.id).where(*ownership)
        folder = await db.scalar(query.with_for_update() if for_write else query)
    if folder is None:
        # Missing and another user's folder are intentionally indistinguishable.
        raise HTTPException(status_code=404, detail=t("error.folder_not_found", language_for(user)))
    return str(folder)


async def _opened_ids(db: AsyncSession, *, user_id: str) -> frozenset[str]:
    rows = (
        await db.execute(
            select(FeedEngagement.item_id).where(
                FeedEngagement.user_id == user_id,
                FeedEngagement.action == FeedEngagementAction.OPEN,
            )
        )
    ).scalars().all()
    return frozenset(str(item_id) for item_id in rows)


def _audience_id(user: User) -> str:
    """org 可见内容的受众键 —— **不用** `governance_scope_for`。

    那个函数回答的是"这个人管得着谁"（权限），按角色分叉：一个普通研究员的
    scope 是 `individual`，id 就是他自己的 user_id。拿它当受众键，后果是
    研究员发的"组织可见"内容只有他自己看得到 —— 一个看起来在工作、实际上
    谁也送不到的分享按钮。

    受众要问的是"这个人和谁在一起"，那是他的隶属：先组后机构。
    """
    return user.group_id or user.institution_id


def _visible_clause(user: User):
    """能看见什么：全平台内容 + 自己组织的内容。

    收口在**查询**里，不在取回来之后过滤 —— 过滤写在后面意味着任何一处忘了
    加就是越权泄露，而那不会有任何症状。
    """
    return (FeedItem.visibility == FeedVisibility.PLATFORM) | (
        (FeedItem.visibility == FeedVisibility.ORGANIZATION)
        & (FeedItem.organization_id == _audience_id(user))
    ) | (
        (FeedItem.visibility == FeedVisibility.INSTITUTION)
        & (FeedItem.organization_id == user.institution_id)
    ) | (
        (FeedItem.visibility == "private") & (FeedItem.author_user_id == user.id)
    )


def _recommendation_sources(item: FeedItem, profile, *, why: dict, project_id: str | None) -> list[str]:
    """这条属于哪几路推荐 —— 按命中了什么判，不读理由的措辞（措辞会随语言和文案变）。

    一路都不沾的（本领域动态、临近截稿）归学科：每张卡至少属于一路，来源筛选和
    混排都不必再替它猜。
    """
    sources = [key for key, matches in (
        ("domain", bool(ranking._domain_hits(item, profile))),
        ("journal", ranking.matches_subscribed_journal(item, profile)),
        ("scholar", ranking.matches_subscribed_scholar(item, profile)),
        ("project", bool(project_id) or why.get("kind") in ranking.PROJECT_REASONS),
    ) if matches]
    return sources or ["domain"]


def _mix_recommendation_sources(feed: list[FeedCard]) -> list[FeedCard]:
    """Give domain, journal, scholar and project equal turns on every page."""
    # Preserve within-source ranking, rotating equally among all available
    # sources. Today's pick badge remains, without reserving a source's turns.
    order = ("domain", "journal", "scholar", "project")
    buckets = {key: [] for key in order}
    for card in feed:
        for key in card.recommendation_sources:
            if key in buckets:
                buckets[key].append(card)
    positions = {key: 0 for key in order}
    result: list[FeedCard] = []
    seen: set[int] = set()
    while len(result) < len(feed):
        for key in order:
            while positions[key] < len(buckets[key]) and id(buckets[key][positions[key]]) in seen:
                positions[key] += 1
            if positions[key] < len(buckets[key]):
                card = buckets[key][positions[key]]
                result.append(card)
                seen.add(id(card))
                positions[key] += 1
    return result


async def _recommendation_progress(db, user, profile, *, recommendable: int,
                                   lang: Language | None = None) -> FeedProgressOut:
    """Count this user's relevant indexes before the preparation/recommendation gates."""
    from app.services.literature_harvester import literature_index_harvester

    rows = (await db.execute(select(FeedItem).where(
        or_(_visible_clause(user), (FeedItem.author_user_id == user.id)
            & FeedItem.canonical_key.like("cnki-user:%")),
        FeedItem.kind.in_([FeedItemKind.PAPER, FeedItemKind.NEWS, FeedItemKind.DIGEST]),
        ranking.publication_window_clause(datetime.now(UTC)),
    ))).scalars().all()
    relevant = []
    source_counts = {source: {"source": source, "collected": 0, "pending": 0} for source in ("domain", "journal", "scholar", "project")}
    for item in rows:
        if ranking.is_journal_notice(item):
            continue
        extra = item.extra or {}
        routes = ranking.acquisition_routes(item)
        owned_project = (str(user.id) in (extra.get("profile_user_ids") or [])
                         and bool(routes & {"project_profile", "web"}) and bool(profile.projects)
                         and (profile.active_project_queries is None
                              or str(extra.get("discovery_query") or "") in profile.active_project_queries))
        membership = {
            "domain": bool(ranking._domain_hits(item, profile)),
            "journal": ranking.matches_subscribed_journal(item, profile),
            "scholar": ranking.matches_subscribed_scholar(item, profile),
            "project": owned_project,
        }
        if extra.get("cnki_local"):
            membership = {key: key in extra.get("cnki_categories", []) for key in membership}
        if any(membership.values()):
            relevant.append(item)
            waiting = bool(extra.get("literature_catalog") or extra.get("cnki_local")) and extra.get("literature_preparation") != "ready"
            for source, hit in membership.items():
                if hit:
                    source_counts[source]["collected"] += 1
                    source_counts[source]["pending"] += int(waiting)
    domain_counts = {code: {"domain": code, "label": domain_service.label(code, lang=lang or language_for(user)),
                            "collected": 0, "prepared": 0, "pending": 0,
                            "recommendable": 0, "translated": 0, "translation_pending": 0}
                     for code in profile_service.stored_domains(user)}
    from types import SimpleNamespace
    selected_domains = SimpleNamespace(domains=tuple(domain_counts))
    for item in relevant:
        for code in ranking._domain_hits(item, selected_domains):
            if code in domain_counts:
                row = domain_counts[code]
                row["collected"] += 1
                waiting = bool((item.extra or {}).get("literature_catalog")) and (item.extra or {}).get("literature_preparation") != "ready"
                row["pending" if waiting else "prepared"] += 1
    pending = sum(bool((item.extra or {}).get("literature_catalog") or (item.extra or {}).get("cnki_local"))
                  and (item.extra or {}).get("literature_preparation") != "ready"
                  for item in relevant)
    task_state = discovery.subscription_task_state(user.id)
    searching = literature_index_harvester.is_online_refreshing(user.id) or task_state == "searching"
    project_error = bool(curation.stored(user).get("curated_error")) and bool(profile.projects)
    phase = ("searching" if searching else "preparing" if task_state == "preparing"
             else "queued" if pending else "failed" if project_error and not recommendable else "settled")
    return FeedProgressOut(
        phase=phase, collected=len(relevant), prepared=len(relevant) - pending,
        pending=pending, recommendable=recommendable, project_error=project_error,
        domain_progress=list(domain_counts.values()), source_progress=list(source_counts.values()),
    )


def _ranking_snapshot(items: list[FeedItem]) -> list[FeedItem]:
    """排序只读候选列。即使请求取消、数据库回滚，工作线程也不会触发 ORM 懒加载。"""
    columns = FeedItem.__table__.columns.keys()
    return [FeedItem(**{name: getattr(item, name) for name in columns}) for item in items]


async def _build_feed_pool(user: User, db: AsyncSession, lang: Language | None = None) -> FeedTodayOut:
    """打开平台第一眼 —— Top 3 + 几个分区。

    卡片上的学科名和推荐理由按**这一屏**的语言说（`lang`，由 feed_today 从 X-Interface-Language
    传进来），不按存下的偏好：换语言时前端立刻带着新语言重取，而偏好那次保存可能还没落地，
    第一次拉到的学科名和理由就还是旧语言（11-04 实测，要手点「刷新推荐」才对）。
    """
    lang = lang or language_for(user)
    from app.services.literature_harvester import literature_index_harvester
    suppressed = await ranking.suppressed_ids(db, user_id=user.id)
    profile = await profile_service.build_profile(
        db, user=user, suppressed_item_ids=suppressed
    )
    # 后台翻译会重建完整候选池。逐篇比对每个项目时，让会话等其他请求仍能得到响应。
    candidates = _ranking_snapshot(await ranking.candidate_items(db, profile=profile))
    scored = await asyncio.to_thread(ranking.rank, candidates, profile)
    # 小红书候选由期刊、Project画像和网页搜索三路汇合：各路先用自己的
    # 指标评分，再按5:3:2动态混排；不足的一路由其余路线自然递补。
    rednote_scored = await asyncio.to_thread(
        ranking.rank_rednote, candidates, profile, user_id=str(user.id), base_scored=scored
    )
    rednote_scored = await ranking.apply_behavior_preferences(
        db, user_id=str(user.id), scored=rednote_scored
    )
    dynamics = await asyncio.to_thread(ranking.rank_field_dynamics, candidates, profile)
    field_dynamics = await ranking.apply_behavior_preferences(db, user_id=str(user.id), scored=dynamics)

    # 关注方向可能由旧客户端、管理员或其他入口修改；不能只依赖设置接口
    # 是否成功清理缓存。若今日选摘中的条目全部与当前画像无命中，丢弃旧选摘
    # 并立即重算，避免用户换方向后仍看到昨天的三条。
    from app.models.feed import FeedDailyPick
    refresh_picks = False
    scored_by_id = {str(item.item.id): item for item in rednote_scored}
    cached_picks = await db.get(FeedDailyPick, (user.id, datetime.now(UTC).date()))
    if cached_picks is not None and cached_picks.picks and (
        profile.domains or profile.projects or profile.journals or profile.scholars
    ):
        cached_scored = [
            scored_by_id.get(str(payload.get("item_id")))
            for payload in cached_picks.picks
            if isinstance(payload, dict)
        ]
        if not cached_scored or any(item is None for item in cached_scored):
            refresh_picks = True

    picks_payload = await ranking.daily_picks(db, user_id=user.id, scored=rednote_scored, refresh=refresh_picks)
    pick_ids = [p["item_id"] for p in picks_payload]
    # 日报表中的 item_id 通过 JSON 保存为字符串，而 SQLAlchemy 查询返回的
    # FeedItem.id 是 UUID。统一用字符串作为索引，否则同一条记录会在
    # “可能与你相关”中出现，却因 `str != UUID` 在“今日精选”组装时被丢掉。
    by_id = {str(item.id): item for item in candidates}
    # 今日选摘可能因时间窗口或设置变化退出当前候选，按 id 补齐引用。
    missing = [i for i in pick_ids if str(i) not in by_id]
    if missing:
        for item in (
            await db.execute(select(FeedItem).where(FeedItem.id.in_(missing)))
        ).scalars():
            by_id[str(item.id)] = item

    project_names = {p.project_id: p.name for p in profile.projects}
    saved_folders = await _saved_folders(db, user_id=user.id)
    saved = frozenset(saved_folders)
    opened = await _opened_ids(db, user_id=user.id)
    pick_items = [by_id[str(i)] for i in pick_ids if str(i) in by_id]
    source_names, author_names = await _lookup_names(db, [*candidates, *pick_items])

    feed: list[FeedCard] = []

    def _card(
        item: FeedItem,
        *,
        why: dict | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        is_today_pick: bool = False,
    ) -> FeedCard:
        return FeedCard(
            item=_to_out(
                item,
                source_names=source_names,
                author_names=author_names,
                saved_ids=saved,
                saved_folders=saved_folders,
                opened_ids=opened,
                lang=lang,
            ),
            reason=ranking.say_why(why, lang),
            project_id=project_id,
            project_name=project_name,
            is_today_pick=is_today_pick,
            recommendation_sources=_recommendation_sources(
                item, profile, why=why or {}, project_id=project_id
            ),
        )

    # 今日必读：每天替你挑的少数几条，挂角标、排在流最前。
    seen: set[str] = set()
    for payload in picks_payload:
        item = by_id.get(payload["item_id"])
        if item is None or ranking.is_journal_notice(item) or not ranking.show_in_feed(item):
            continue
        why = payload.get("why")
        if not isinstance(why, dict):
            # 更早的版本只存了一句写好的中文理由（`FeedDailyPick.picks` 的说明）：
            # 按今天的打分重说，这一屏是英文也说英文。
            why = (scored_by_id.get(str(item.id))
                   or ranking.ScoredItem(item=item, score=0.0)).why()
        feed.append(_card(
            item,
            why=why,
            project_id=payload.get("project_id"),
            project_name=project_names.get(payload.get("project_id") or ""),
            is_today_pick=True,
        ))
        seen.add(str(item.id))

    matched = [
        value
        for value in rednote_scored
        if str(value.item.id) not in seen
        and value.item.kind != FeedItemKind.DEADLINE
    ]
    # “可能与你相关”的准入：课题（project_profile）与网络搜索（web）维持原样，
    # 另把用户**订阅的期刊与学者**并进来 —— 订阅是用户自己点名的信号，订了就该
    # 在推荐里看得见。手选学科命中也保留混排位置，避免统一追加到课题内容之后。
    for_you = [
        value for value in matched
        if value.project_id
        or value.matched_domains
        or ranking.acquisition_routes(value.item)
        & {"project_profile", "web", "bignews", "scholar"}
        or ranking.matches_subscribed_journal(value.item, profile)
        or ranking.matches_subscribed_scholar(value.item, profile)
    ]
    # “本领域动态”是期刊采集路线的稳定视图，独立分区/引用/时效排序。
    general = [
        value for value in field_dynamics
        if str(value.item.id) not in seen
    ]
    deadlines = [
        s
        for s in scored
        if s.item.kind == FeedItemKind.DEADLINE and str(s.item.id) not in seen
    ]

    # 一条流：今日必读 → 与你相关 → 本领域动态 → 临近截稿。不再分板块，
    # 每一条都带可验证的理由；同一份工作只出现一次（课题优先于学科）。
    for value in for_you:
        feed.append(_card(
            value.item,
            why=value.why(),
            project_id=value.project_id,
            project_name=value.project_name,
        ))
        seen.add(str(value.item.id))
    for value in general:
        if str(value.item.id) in seen:
            continue
        feed.append(_card(
            value.item,
            why=value.why(),
            project_id=value.project_id,
            project_name=value.project_name,
        ))
        seen.add(str(value.item.id))
    for value in deadlines:
        if str(value.item.id) in seen:
            continue
        feed.append(_card(value.item))

    empty_reason = ""
    if not candidates:
        # 顺序是有讲究的：先问**这台机器上到底会不会有东西进来**，再问那两个
        # 开关。它们默认都是 True 且个人档从不覆盖，所以只看开关的话，一台
        # 永不采集的机器会走到"第一轮几分钟内完成"那一句 —— 一句永远兑现不了
        # 的承诺，而用户只会以为再等等就好。
        if not assembly.background_collection_enabled() and not (
            profile.domains or profile.journals or profile.scholars
            or (profile.projects and curation.is_enabled(user))
        ):
            empty_reason = t("empty.no_collector_here", lang)
        elif not settings.feed_external_fetch_enabled:
            empty_reason = t("empty.collection_disabled", lang)
        elif not settings.feed_collector_enabled:
            empty_reason = t("empty.scheduler_off", lang)
        else:
            empty_reason = ""

    # Browser-collected CNKI indexes belong to this user. Their subscription
    # categories are explicit user choices, not inferred from English labels.
    cnki_items = (await db.scalars(select(FeedItem).where(
        FeedItem.visibility == "private", FeedItem.author_user_id == user.id,
        FeedItem.canonical_key.like("cnki-user:%"), ranking.publication_window_clause(datetime.now(UTC)),
    ).order_by(ranking.recent_order()))).all()
    for item in cnki_items:
        if str(item.id) in suppressed or ranking.is_journal_notice(item):
            continue
        extra = item.extra or {}
        card = _card(item, reason="知网订阅：" + "、".join(extra.get("cnki_queries", [])))
        card.recommendation_sources = list(extra.get("cnki_categories", []))
        feed.append(card)
    if cnki_items and feed:
        empty_reason = ""
    feed = _mix_recommendation_sources(feed)
    # A DOI may exist in both the public index and this user's school library.
    # Annotate only this user's response; never persist licensed holdings on a
    # globally visible FeedItem.
    school_by_doi = {
        str((item.extra or {}).get("doi") or "").casefold(): item.extra
        for item in candidates if (item.extra or {}).get("school_library")
        and (item.extra or {}).get("doi")
    }
    for card in feed:
        holding = school_by_doi.get(str(card.item.extra.get("doi") or "").casefold())
        if holding:
            card.item.extra = {
                **card.item.extra,
                "school_library": holding["school_library"],
                "school_fulltext_url": holding.get("school_fulltext_url"),
            }
    # Full progress statistics scan the literature catalog. The dedicated
    # /progress endpoint computes them; card delivery must not wait for it.
    if settings.feed_collector_enabled and settings.feed_external_fetch_enabled:
        from app.services.feed.journal_cover_inventory import observe_recommendations
        observe_recommendations(feed)
    progress = FeedProgressOut(recommendable=len(feed))
    return FeedTodayOut(
        progress=progress,
        feed=feed,
        has_more=False,
        onboarded=profile.onboarded,
        personalized=profile.has_signal,
        empty_reason=empty_reason,
        refreshing=(
            literature_index_harvester.is_online_refreshing(user.id)
            or discovery.is_subscription_refreshing(user.id)
            or bool(discovery._project_inflight.get(str(user.id)))
        ),
    )


async def preparing_translation_pool(user: User, db: AsyncSession) -> FeedTodayOut:
    """Private prewarming pool; incomplete articles never enter the public view."""
    from app.services.feed.pool_cache import get_pool
    async def build():
        suppressed = await ranking.suppressed_ids(db, user_id=user.id)
        profile = await profile_service.build_profile(db, user=user, suppressed_item_ids=suppressed)
        candidates = _ranking_snapshot(
            await ranking.candidate_items(db, profile=profile, include_preparing=True)
        )
        matched = await asyncio.to_thread(ranking.rank_rednote, candidates, profile, user_id=str(user.id))
        dynamics = await asyncio.to_thread(ranking.rank_field_dynamics, candidates, profile)
        seen, cards = set(), []
        for value in [*matched, *dynamics]:
            item = value.item
            if str(item.id) in seen or (item.extra or {}).get("literature_preparation") == "ready":
                continue
            if not (item.extra or {}).get("literature_catalog") or (item.extra or {}).get("literature_eligible") is not True:
                continue
            if not (value.project_id or value.matched_domains or ranking.matches_subscribed_journal(item, profile)
                    or ranking.matches_subscribed_scholar(item, profile)):
                continue
            why = value.why()
            cards.append(FeedCard(item=_to_out(item), project_id=value.project_id,
                reason=ranking.say_why(why, language_for(user)),
                recommendation_sources=_recommendation_sources(
                    item, profile, why=why, project_id=value.project_id)))
            seen.add(str(item.id))
        from app.services.feed.literature_projection import prepare_paper_text
        await asyncio.to_thread(prepare_paper_text, [card.item for card in cards])
        return FeedTodayOut(feed=_mix_recommendation_sources(cards))
    result = await get_pool(db, user, build, namespace="translation-preparation")
    await _attach_cached_translations([card.item for card in result.feed])
    return result


async def recommendation_pool(user: User, db: AsyncSession, *, allow_stale=True,
                              lang: Language | None = None) -> FeedTodayOut:
    from app.services.feed.pool_cache import get_pool
    from app.services.feed.translation import translation_ready
    from app.services.literature_harvester import literature_index_harvester
    lang = lang or language_for(user)
    # 两种语言的池各存各的：池里存的是已经说成某种语言的卡片。
    async def build():
        from app.services.feed.literature_projection import prepare_paper_text
        pool = await _build_feed_pool(user, db, lang)
        await asyncio.to_thread(prepare_paper_text, [card.item for card in pool.feed])
        return pool

    result = await get_pool(db, user, build, allow_stale=allow_stale,
                            namespace=f"recommendations:{lang}")
    await _attach_cached_translations([card.item for card in result.feed])
    result.progress.translated = sum(translation_ready(card.item) for card in result.feed)
    result.progress.translation_pending = len(result.feed) - result.progress.translated
    groups = {}
    for card in result.feed:
        sources = tuple(sorted(card.recommendation_sources))
        group = groups.setdefault(sources, {"sources": list(sources), "total": 0, "translated": 0})
        group["total"] += 1
        group["translated"] += int(translation_ready(card.item))
    result.progress.source_groups = list(groups.values())
    result.refreshing = (literature_index_harvester.is_online_refreshing(user.id)
                         or discovery.is_subscription_refreshing(user.id)
                         or bool(discovery._project_inflight.get(str(user.id))))
    return result


def _language_this_screen_said(request: Request) -> Language | None:
    """这一问说了自己那一屏是什么语言（X-Interface-Language）就用它；没说 —— 脚本、旧前端、
    测试 —— 就是 None，由调用方退回这个人存下的偏好。

    不用 `language_on_screen`：那个没说时给默认语言，在这里会盖掉存下的偏好。
    """
    said = request.headers.get(SCREEN_LANGUAGE_HEADER)
    return language_said_by(said) if said else None


def _reader_language(screen, user: User) -> Language:
    """读这一屏的人用什么语言：这一屏说了就按它，没说按存下的偏好。

    直接调用（翻译 worker、测试）不经 FastAPI，`screen` 拿到的是 Depends 本身 —— 当作没说。
    """
    return (screen if screen in ("zh", "en") else None) or language_for(user)


@router.get("/today", response_model=FeedTodayOut)
async def feed_today(limit: int = Query(default=FEED_PAGE_SIZE, ge=1, le=100),
                     offset: int = Query(default=0, ge=0),
                     ready_only: bool = Query(default=True), sources: str | None = None,
                     user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db),
                     screen: Language | None = Depends(_language_this_screen_said)) -> FeedTodayOut:
    reader = _reader_language(screen, user)
    result = await recommendation_pool(user, db, allow_stale=bool(ready_only), lang=reader)
    # An older snapshot may survive in another worker. Apply current dismissals
    # before pagination so ignored cards cannot return on refresh or scrolling.
    dismissed = await ranking.suppressed_ids(db, user_id=user.id)
    if dismissed:
        result.feed = [card for card in result.feed if str(card.item.id) not in dismissed]
    from app.services.feed.translation import translation_ready
    # 「备好」= 读这一屏的人读得了。中文译文只给中文界面：英文读者读原文，卡片不用等中文
    # 译文出来（11-04 在英文界面点过：前端不再等了，这里还在按中文译文挑卡，推荐页一直空着）。
    if ready_only and reader != "en":
        result.feed = [card for card in result.feed if translation_ready(card.item)]
    if sources is not None:
        selected = set(sources.split(",")) & {"domain", "journal", "scholar", "project"}
        result.feed = [card for card in result.feed if selected.intersection(card.recommendation_sources)]
    total = len(result.feed)
    result.feed = result.feed[offset:offset + limit]
    result.has_more = total > offset + limit
    return result


def _attach_domain_progress(progress, pool, user):
    from types import SimpleNamespace
    from app.services.feed import domain_progress
    from app.services.feed.translation import translation_ready
    from app.services.literature_harvester import literature_index_harvester
    states = domain_progress.read(user.id)
    active_codes = set(literature_index_harvester._online_domains.get(str(user.id), ())) if literature_index_harvester.is_online_refreshing(user.id) else set()
    counts = {row["domain"]: row for row in progress.domain_progress}
    selected = SimpleNamespace(domains=tuple(counts))
    for card in pool.feed:
        if "domain" not in card.recommendation_sources:
            continue
        for code in ranking._domain_hits(card.item, selected):
            if code in counts:
                counts[code]["recommendable"] += 1
                counts[code]["translated"] += int(translation_ready(card.item))
    for code, row in counts.items():
        row["translation_pending"] = row["recommendable"] - row["translated"]
        saved = states.get(code, {})
        row["updated_at"] = saved.get("updated_at")
        row["phase"] = domain_progress.phase(active=code in active_codes,
            acquisition=saved.get("state"), collected=row["collected"], pending=row["pending"],
            recommendable=row["recommendable"], translation_pending=row["translation_pending"])


@router.get("/progress", response_model=FeedProgressOut)
async def feed_progress(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
                        screen: Language | None = Depends(_language_this_screen_said)):
    lang = _reader_language(screen, user)
    pool = await recommendation_pool(user, db, allow_stale=False, lang=lang)
    profile = await profile_service.build_profile(db, user=user)
    progress = await _recommendation_progress(db, user, profile, recommendable=len(pool.feed), lang=lang)
    progress.translated = pool.progress.translated
    progress.translation_pending = pool.progress.translation_pending
    progress.source_groups = pool.progress.source_groups
    _attach_domain_progress(progress, pool, user)
    from app.services.feed.source_progress import attach
    attach(progress, user, profile)
    return progress


@router.get("/project-contexts")
async def feed_project_contexts(user: User = Depends(get_current_user),
                                db: AsyncSession = Depends(get_db)) -> dict:
    """Only this user's active projects on this backend, never recursive remotes."""
    from dataclasses import asdict
    from app.services.feed.project_context import local_projects

    return {"projects": [
        {**asdict(project), "status": "active"} for project in await local_projects(db, user)
    ]}


@router.post("/refresh", status_code=204)
async def refresh_recommendations(user: User = Depends(get_current_user)):
    from app.services.feed.pool_cache import clear
    clear()


@router.get("/items", response_model=list[FeedItemOut])
async def list_items(
    domain: str | None = None,
    kind: str | None = None,
    saved: bool = False,
    folder_id: str | None = None,
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[FeedItemOut]:
    """点进去看更多。"""
    if folder_id is not None and not saved:
        raise HTTPException(
            status_code=422, detail=t("error.folder_filter_requires_saved", language_for(user))
        )
    query = select(FeedItem).where(_visible_clause(user))
    if kind:
        query = query.where(FeedItem.kind == kind)
    if saved:
        saves = select(FeedEngagement.item_id).where(
            FeedEngagement.user_id == user.id,
            FeedEngagement.action == FeedEngagementAction.SAVE,
        )
        if folder_id is not None:
            target = (
                None if folder_id == "default" else await _require_save_folder(db, user, folder_id)
            )
            saves = saves.where(FeedEngagement.folder_id == target)
        query = query.where(FeedItem.id.in_(saves))
    query = query.order_by(ranking.recent_order()).limit(limit).offset(offset)
    items = list((await db.execute(query)).scalars().all())
    # 「收藏」列的是这个人自己收下的东西：文献投影事后把一条判成不合格（`literature_eligible`
    # 变 False）时，它照样留在收藏里 —— 不然收藏会悄悄少一条，而他什么都没做。
    items = [
        item for item in items
        if saved or (_eligible_feed_item(item) and not ranking.is_journal_notice(item))
    ]

    if domain:
        # 域过滤走上行链，在**取回来之后**做：`domains` 是 JSON 列，
        # 各方言的 JSON 包含查询写法不通用，而候选量已被 limit 收住。
        try:
            items = [
                item
                for item in items
                if any(domain in domain_service.ancestors(str(s)) for s in item.domains or ())
            ]
        except HarnessContractUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail=t("error.vocabulary_filter", language_for(user)),
            ) from exc

    source_names, author_names = await _lookup_names(db, items)
    saved_folders = await _saved_folders(db, user_id=user.id)
    saved_ids = frozenset(saved_folders)
    opened_ids = await _opened_ids(db, user_id=user.id)
    return await _prepare_feed_items(
        [
            _to_out(
                i,
                source_names=source_names,
                author_names=author_names,
                saved_ids=saved_ids,
                saved_folders=saved_folders,
                opened_ids=opened_ids,
                lang=language_for(user),
            )
            for i in items
        ]
    )


@router.get("/items/{item_id}", response_model=FeedItemOut)
async def get_item(
    item_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedItemOut:
    item = await db.scalar(
        select(FeedItem).where(FeedItem.id == item_id, _visible_clause(user))
    )
    if item is None or not _eligible_feed_item(item):
        raise HTTPException(status_code=404, detail=say(refusals.FEED_ITEM_NOT_FOUND, language_for(user)))
    source_names, author_names = await _lookup_names(db, [item])
    saved_folders = await _saved_folders(db, user_id=user.id)
    saved_ids = frozenset(saved_folders)
    opened_ids = await _opened_ids(db, user_id=user.id)
    result = _to_out(
        item,
        source_names=source_names,
        author_names=author_names,
        saved_ids=saved_ids,
        saved_folders=saved_folders,
        opened_ids=opened_ids,
        lang=language_for(user),
    )
    await _prepare_feed_items([result])
    return result


@router.post("/items/{item_id}/engagement", status_code=204)
async def record_engagement(
    item_id: str,
    data: EngagementWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """记一次互动。幂等：同一个人对同一条做同一个动作只记一次。"""
    item = await db.scalar(
        select(FeedItem).where(FeedItem.id == item_id, _visible_clause(user))
    )
    if item is None or not _eligible_feed_item(item):
        raise HTTPException(status_code=404, detail=say(refusals.FEED_ITEM_NOT_FOUND, language_for(user)))
    folder_id = (
        await _require_save_folder(db, user, data.folder_id, for_write=True)
        if data.action == "save" else None
    )
    await _record_engagement(
        db,
        user_id=user.id,
        item_id=item_id,
        action=data.action,
        folder_id=folder_id,
        update_folder="folder_id" in data.model_fields_set,
    )


async def _record_engagement(
    db: AsyncSession,
    *,
    user_id: str,
    item_id: str,
    action: str,
    folder_id: str | None = None,
    update_folder: bool = False,
) -> None:
    """Replay is idempotent; an explicit save location updates the same row."""
    query = select(FeedEngagement).where(
        FeedEngagement.user_id == user_id,
        FeedEngagement.item_id == item_id,
        FeedEngagement.action == action,
    )
    already = await db.scalar(query)
    if already is not None:
        if action == FeedEngagementAction.SAVE and update_folder:
            already.folder_id = folder_id
            await db.flush()
        return
    try:
        # Add inside the savepoint: a racing unique insert cannot poison the session.
        async with db.begin_nested():
            db.add(
                FeedEngagement(
                    user_id=user_id,
                    item_id=item_id,
                    action=action,
                    folder_id=folder_id if action == FeedEngagementAction.SAVE else None,
                )
            )
            await db.flush()
    except IntegrityError:
        if action == FeedEngagementAction.SAVE and update_folder:
            existing = await db.scalar(query)
            if existing is not None:
                existing.folder_id = folder_id
                await db.flush()


@router.get("/folders", response_model=SaveFoldersOut)
async def list_save_folders(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SaveFoldersOut:
    counts = dict(
        (
            await db.execute(
                select(FeedEngagement.folder_id, func.count(FeedEngagement.id))
                .join(FeedItem, FeedItem.id == FeedEngagement.item_id)
                .where(
                    FeedEngagement.user_id == user.id,
                    FeedEngagement.action == FeedEngagementAction.SAVE,
                    _visible_clause(user),
                )
                .group_by(FeedEngagement.folder_id)
            )
        ).all()
    )
    folders = (
        await db.scalars(
            select(FeedSaveFolder)
            .where(FeedSaveFolder.user_id == user.id)
            .order_by(FeedSaveFolder.created_at, FeedSaveFolder.id)
        )
    ).all()
    return SaveFoldersOut(
        folders=[
            SaveFolderOut(id=str(folder.id), name=folder.name, item_count=counts.get(folder.id, 0))
            for folder in folders
        ],
        default_count=counts.get(None, 0),
    )


@router.post("/folders", response_model=SaveFolderOut, status_code=201)
async def create_save_folder(
    data: SaveFolderWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SaveFolderOut:
    folder = FeedSaveFolder(user_id=user.id, name=data.name)
    try:
        async with db.begin_nested():
            db.add(folder)
            await db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409, detail=t("error.folder_name_exists", language_for(user))
        ) from exc
    return SaveFolderOut(id=str(folder.id), name=folder.name)


@router.delete("/folders/{folder_id}", status_code=204)
async def delete_save_folder(
    folder_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    identifier = await _require_save_folder(db, user, folder_id, for_write=True)
    await db.execute(
        update(FeedEngagement)
        .where(
            FeedEngagement.user_id == user.id,
            FeedEngagement.action == FeedEngagementAction.SAVE,
            FeedEngagement.folder_id == identifier,
        )
        .values(folder_id=None)
    )
    await db.execute(
        delete(FeedSaveFolder).where(
            FeedSaveFolder.id == identifier, FeedSaveFolder.user_id == user.id
        )
    )


@router.put("/items/{item_id}/save", status_code=204)
async def move_saved_item(
    item_id: str,
    data: SaveLocationWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    folder_id = await _require_save_folder(db, user, data.folder_id, for_write=True)
    engagement = await db.scalar(
        select(FeedEngagement)
        .join(FeedItem, FeedItem.id == FeedEngagement.item_id)
        .where(
            FeedEngagement.user_id == user.id,
            FeedEngagement.item_id == item_id,
            FeedEngagement.action == FeedEngagementAction.SAVE,
            _visible_clause(user),
        )
    )
    if engagement is None:
        raise HTTPException(status_code=404, detail=t("error.item_not_saved", language_for(user)))
    engagement.folder_id = folder_id
    await db.flush()


@router.post("/saved-papers", response_model=FeedItemOut, status_code=201)
async def save_a_paper(
    data: SavedPaperWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedItemOut:
    """把文献检索里的一篇收进「收藏」。

    检索结果不是资讯条目：它们来自外部检索，没有 `FeedItem` 行。所以先按 DOI / arXiv /
    链接找到那一条（采集器可能早就收过），没有就建一条论文，再记一次 `save` —— 和资讯卡片上
    点「收藏」落在同一张表里，「收藏」页签里就看得到。取消收藏走现成的
    `DELETE /items/{id}/engagement/save`。

    之前检索页上的「收藏」只是页面里的一个状态：刷新就没了，也从来进不了「收藏」页签。
    """
    lang = language_for(user)
    folder_id = await _require_save_folder(db, user, data.folder_id, for_write=True)
    doi = canonical.doi(data.doi or "") or canonical.doi(data.url or "")
    key = canonical.canonical_key(url=data.url or "", text=doi or "")
    if not key:
        raise HTTPException(status_code=422, detail=t("error.paper_has_no_identity", lang))

    item = await db.scalar(select(FeedItem).where(FeedItem.canonical_key == key))
    if item is None:
        from app.services.feed.literature_projection import publication_datetime

        item = FeedItem(
            canonical_key=key,
            kind=FeedItemKind.PAPER,
            title=data.title.strip()[:2000],
            url=(data.url or "").strip() or (f"https://doi.org/{doi}" if doi else None),
            summary=(data.abstract or "").strip() or None,
            authors=[str(name) for name in data.authors[:50]],
            venue=(data.venue or "").strip()[:200] or None,
            published_at=publication_datetime(data.published, data.year),
            domains=[],
            # 书目信息本来就是公开的，和采集来的论文一样全平台可见；`saved_from_search`
            # 只说明它是怎么进来的。
            visibility=FeedVisibility.PLATFORM,
            extra={"saved_from_search": True, **({"doi": doi} if doi else {})},
        )
        try:
            async with db.begin_nested():
                db.add(item)
                await db.flush()
        except IntegrityError:
            # 同一篇同时被收了两次（或采集器刚好插了这一条）：用已经在的那一条。
            item = await db.scalar(select(FeedItem).where(FeedItem.canonical_key == key))
    visible = item is not None and await db.scalar(
        select(FeedItem.id).where(FeedItem.id == item.id, _visible_clause(user))
    )
    if not visible:
        raise HTTPException(status_code=404, detail=say(refusals.FEED_ITEM_NOT_FOUND, lang))

    await _record_engagement(
        db,
        user_id=user.id,
        item_id=item.id,
        action=FeedEngagementAction.SAVE,
        folder_id=folder_id,
        update_folder="folder_id" in data.model_fields_set,
    )
    saved_folders = await _saved_folders(db, user_id=user.id)
    source_names, author_names = await _lookup_names(db, [item])
    result = _to_out(
        item,
        source_names=source_names,
        author_names=author_names,
        saved_ids=frozenset({str(item.id)}),
        saved_folders=saved_folders,
        lang=lang,
    )
    await _prepare_feed_items([result])
    return result


@router.delete("/items/{item_id}/engagement/{action}", status_code=204)
async def undo_engagement(
    item_id: str,
    action: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """撤销一次互动（取消收藏、恢复被忽略的）。

    忽略必须能撤销：一个点错了就永久消失的按钮，用户下次就不敢点了。
    """
    record = await db.scalar(
        select(FeedEngagement).where(
            FeedEngagement.user_id == user.id,
            FeedEngagement.item_id == item_id,
            FeedEngagement.action == action,
        )
    )
    if record is not None:
        await db.delete(record)
        await db.flush()


async def _interests_state(db: AsyncSession, user: User) -> InterestsOut:
    """兴趣视图的**唯一**构造处。

    三个端点（读、写、删推断项）都要返回同一个形状。各拼各的话，某天加一个
    字段就会有一处忘了加 —— 而那一处不会报错，只是少返回一样东西。
    """
    lang = language_for(user)
    stored = profile_service.stored_domains(user)
    suggested: list[DomainOption] = []
    inferred: list[DomainOption] = []
    return InterestsOut(
        domains=list(stored),
        domain_labels=_labels(list(stored), lang),
        inferred=inferred,
        suggested=suggested,
        onboarded=profile_service.is_onboarded(user),
    )


@router.get("/interests", response_model=InterestsOut)
async def get_interests(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InterestsOut:
    """当前兴趣（手选 + 推断）+ 预填建议。"""
    return await _interests_state(db, user)


@router.put("/interests", response_model=InterestsOut)
async def put_interests(
    data: InterestsWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InterestsOut:
    """存兴趣。**存过就算 onboarded**，哪怕存的是空列表。

    "我不想订任何方向，只看全站" 和 "我从没被问过" 不是同一件事。把前者当
    后者，每次进来都会再弹一次问卷。
    """
    try:
        registry = domain_service.domain_registry()
    except HarnessContractUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail=t("error.vocabulary_interests", language_for(user)),
        ) from exc

    # 兴趣可以订到 archive 层（`cond-mat` = 整个凝聚态都要），而条目的域必须
    # 是具体分类 —— 两者的合法集合本来就不一样，所以这里不复用
    # `is_known_domain`（那是给条目用的）。
    valid = (
        set(registry.spine_categories())
        | set(registry.ARXIV_SPINE)
        | set(domain_service.cas_domains())
        | set(domain_service.cas_groups())
        | {domain_service.FEED_ARXIV_DOMAIN}
    )
    unknown = [d for d in data.domains if d not in valid]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=t("error.unknown_domains", language_for(user),
                     domains=", ".join(unknown[:5])),
        )

    previous_domains = set(profile_service.stored_domains(user))
    preferences = dict(user.preferences) if isinstance(user.preferences, dict) else {}
    feed_prefs = dict(preferences.get("feed") or {})
    feed_prefs["domains"] = list(dict.fromkeys(data.domains))
    feed_prefs["onboarded_at"] = datetime.now(UTC).isoformat()
    preferences["feed"] = feed_prefs
    user.preferences = preferences
    await db.flush()

    # 兴趣一变，今天的选摘就该重算 —— 否则用户刚选完方向，日报还是老三条，
    # 看起来像是这个设置没生效。
    from app.models.feed import FeedDailyPick

    today = await db.get(FeedDailyPick, (user.id, datetime.now(UTC).date()))
    if today is not None:
        await db.delete(today)
        await db.flush()

    # Detached workers use a different DB session: persist the selection before
    # they build the user's preparation/translation pool (also after a re-save).
    await db.commit()
    if feed_prefs["domains"]:
        from app.services.feed.scheduler import feed_collector

        feed_collector.request_subscription_refresh()

    # 资讯改为在线即时获取：只刷新用户刚选中的学科，不再等待后台遍历全部
    # 二级学科。任务由生命周期内的单例托管，重复保存会取消旧方向的在途任务。
    from app.services.literature_harvester import literature_index_harvester

    newly_selected = [
        code for code in feed_prefs["domains"] if code not in previous_domains
    ]
    if newly_selected:
        literature_index_harvester.request_online_refresh(
            user_id=user.id,
            domains=newly_selected,
            force=True,
        )

    return await _interests_state(db, user)



def _stored_subscriptions(user: User) -> SubscriptionsOut:
    preferences = user.preferences if isinstance(user.preferences, dict) else {}
    feed = preferences.get("feed") if isinstance(preferences.get("feed"), dict) else {}
    raw = feed.get("subscriptions") if isinstance(feed.get("subscriptions"), dict) else {}
    journals, scholars = [], []
    for value in raw.get("journals", []) if isinstance(raw.get("journals"), list) else []:
        try:
            journals.append(JournalSubscription.model_validate(value))
        except Exception:
            continue
    for value in raw.get("scholars", []) if isinstance(raw.get("scholars"), list) else []:
        try:
            scholars.append(ScholarSubscription.model_validate(value))
        except Exception:
            continue
    return SubscriptionsOut(journals=journals, scholars=scholars)


@router.get("/subscriptions", response_model=SubscriptionsOut)
async def get_subscriptions(user: User = Depends(get_current_user)) -> SubscriptionsOut:
    result = _stored_subscriptions(user)
    if any(value.identity_status in {"unresolved", "unavailable"} for value in result.scholars):
        from app.services.feed import scholar_migration
        scholar_migration.request(user.id)
    return result


@router.put("/subscriptions", response_model=SubscriptionsOut)
async def put_subscriptions(
    data: SubscriptionsWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SubscriptionsOut:
    previous = _stored_subscriptions(user)
    previous_journal_keys = {value.key for value in previous.journals}
    previous_scholar_keys = {value.key for value in previous.scholars}
    preferences = dict(user.preferences) if isinstance(user.preferences, dict) else {}
    feed = dict(preferences.get("feed") or {})
    feed["subscriptions"] = {
        "journals": [value.model_dump() for value in data.journals],
        "scholars": [value.model_dump() for value in data.scholars],
    }
    # A re-follow is a new request, even if an earlier follow succeeded today.
    history = dict(feed.get("subscription_discovery") or {})
    for kind, entries, previous_keys in (
        ("journals", data.journals, previous_journal_keys),
        ("scholars", data.scholars, previous_scholar_keys),
    ):
        for value in entries:
            if value.key not in previous_keys:
                history.pop(f"{kind}:{value.key.strip().casefold()}", None)
    feed["subscription_discovery"] = history
    preferences["feed"] = feed
    user.preferences = preferences
    # Workers use their own sessions; a flush is invisible to them (and can
    # leave SQLite locked). Persist the queue before waking its consumer.
    await db.commit()
    newly_followed = [value for value in data.journals if value.key not in previous_journal_keys]
    newly_followed_scholars = [value for value in data.scholars if value.key not in previous_scholar_keys]
    if newly_followed:
        from app.services.literature_harvester import literature_index_harvester
        literature_index_harvester.request_subscription_refresh(
            user_id=user.id,
            journals=[{
                "name": value.name, "issn": value.issn, "eissn": value.eissn,
                "quartile": value.jcr_quartile or "",
            } for value in newly_followed],
        )
    # 订阅不能只是订阅页上的筛子：新关注的期刊/学者要主动去捞一次，学术数据库
    # 与网络检索都跑，推荐页才有东西可推（见 discovery.discover_for_subscriptions）。
    if newly_followed or newly_followed_scholars:
        from app.services.feed import discovery
        discovery.request_subscription_discovery(
            user_id=user.id,
            journals=[{
                "key": value.key, "name": value.name, "issn": value.issn, "eissn": value.eissn,
                "quartile": value.jcr_quartile or "",
            } for value in newly_followed],
            scholars=[value.model_dump() for value in newly_followed_scholars],
        )
    return _stored_subscriptions(user)


@router.get("/subscriptions/search", response_model=SubscriptionSearchOut)
async def search_subscriptions(
    q: str = Query(min_length=1, max_length=200),
    kind: str = Query(default="journal", pattern="^(journal|scholar)$"),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    lang: Language = Depends(language_on_screen),
) -> SubscriptionSearchOut:
    if kind == "journal":
        from app.services.feed import journal_search
        try:
            candidates = await journal_search.search(q, limit=limit)
        except journal_search.JournalSearchUnavailable:
            raise HTTPException(status_code=503, detail=say({
                "zh": "期刊目录查询暂不可用，请稍后重试。",
                "en": "The journal directory is temporarily unavailable. Please try again later.",
            }, lang))
        return SubscriptionSearchOut(journals=[JournalSubscription.model_validate(row) for row in candidates])

    from app.services.feed import author_identity
    try:
        candidates = await author_identity.search(q, limit=limit)
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail=say({"zh": "暂时无法搜索学者，请稍后重试。", "en": "Scholar search is unavailable right now. Try again later."}, lang))
    return SubscriptionSearchOut(scholars=[ScholarSubscription.model_validate(row) for row in candidates])


@router.get("/subscriptions/items", response_model=list[FeedCard])
async def subscription_items(
    kind: str = "all",
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[FeedCard]:
    if kind not in {"all", "domain", "journal", "scholar"}:
        raise HTTPException(status_code=422, detail=say(refusals.invalid_request("Unknown subscription kind"), language_for(user)))
    subscriptions = _stored_subscriptions(user)
    scholar_display = {value.name.casefold(): value.name for value in subscriptions.scholars}
    if not subscriptions.journals and not scholar_display and not profile_service.stored_domains(user):
        return []
    publication_window = ranking.publication_window_clause(datetime.now(UTC))

    # 先扫**用户自己的订阅采集产物**（extra.profile_user_ids 指向他）。
    #
    # 这一步是必须的：下面那条"最新 1200 条"的通用窗口是按时序截断的，用户订阅
    # 的期刊/学者论文会被更新的无关内容挤出窗口 —— 实测 23 条作者命中里有 14 条
    # 落在窗口外，用户看到的是"订阅了还是不显示"。订阅页要看的本来就是"我的订阅
    # 带来了什么"，所以先按归属取，再拿通用窗口补齐期刊映射路线的内容。
    my_rows = list((await db.execute(
        select(FeedItem).where(
            _visible_clause(user),
            FeedItem.kind == FeedItemKind.PAPER,
            cast(FeedItem.extra["profile_user_ids"], String).like(f'%"{user.id}"%'),
            publication_window,
        ).order_by(ranking.recent_order()).limit(5000)
    )).scalars().all())
    seen_ids = {str(item.id) for item in my_rows}
    generic_rows = list((await db.execute(
        select(FeedItem).where(
            _visible_clause(user),
            FeedItem.kind == FeedItemKind.PAPER,
            publication_window,
        ).order_by(ranking.recent_order()).limit(5000)
    )).scalars().all())
    candidates = my_rows + [item for item in generic_rows if str(item.id) not in seen_ids]
    # 比对用画像里那套**共享**归一化（profile.journal_key / ranking.matches_*）：
    # 订阅页与推荐页各写一份的话，同一本刊会出现"这边认得出、那边认不出"的
    # 分歧，而这正是"订阅了却没内容"的成因。
    profile = await profile_service.build_profile(db, user=user)
    # 订阅页的理由按请求时这一屏的语言说：它不存库、也不进推荐页的来源筛选。
    lang = language_for(user)
    matched: list[tuple[FeedItem, str, str]] = []
    for item in candidates:
        routes = ranking.acquisition_routes(item)
        journal_origin = not routes or "journal" in routes
        if kind in {"all", "journal"} and journal_origin and ranking.matches_subscribed_journal(item, profile):
            matched.append((item, "journal", say({"zh": "订阅期刊：{venue}", "en": "Subscribed journal: {venue}"},
                                                 lang, venue=item.venue or "")))
        elif kind in {"all", "scholar"} and ranking.matches_subscribed_scholar(item, profile):
            hit = next(
                (scholar_display.get(str(author).casefold().strip(), "")
                 for author in (item.authors or [])
                 if str(author).casefold().strip() in scholar_display),
                "",
            )
            matched.append((item, "scholar", say({"zh": "订阅学者：{name}", "en": "Subscribed scholar: {name}"},
                                                 lang, name=hit)))
        elif kind in {"all", "domain"} and journal_origin and ranking._domain_hits(item, profile):
            matched.append((item, "domain", say({"zh": "订阅学科", "en": "Fields you follow"}, lang)))
    # 用户明确订阅的期刊即使摘要暂未补齐也要显示；订阅动态本身就是
    # “这本刊最近出了什么”的索引视图，不能被普通推荐的摘要准入挡掉。
    matched = [
        (item, source, reason) for item, source, reason in matched
        if not ranking.is_journal_notice(item)
        and (ranking.show_in_feed(item) or ranking.matches_subscribed_journal(item, profile))
    ]
    ranked = await asyncio.to_thread(
        ranking.rank, _ranking_snapshot([item for item, _, _ in matched]), profile,
    )
    reasons = {str(item.id): (source, reason) for item, source, reason in matched}
    chosen = [value.item for value in ranked[offset:offset + limit]]
    source_names, author_names = await _lookup_names(db, chosen)
    saved_folders = await _saved_folders(db, user_id=user.id)
    saved = frozenset(saved_folders)
    opened = await _opened_ids(db, user_id=user.id)
    cards = [
        FeedCard(
            item=_to_out(
                item,
                source_names=source_names,
                author_names=author_names,
                saved_ids=saved,
                saved_folders=saved_folders,
                opened_ids=opened,
                lang=lang,
            ),
            reason=reasons[str(item.id)][1],
            recommendation_sources=[reasons[str(item.id)][0]],
        )
        for item in chosen
    ]
    await _prepare_feed_items([card.item for card in cards])
    return cards


@router.get("/domains", response_model=DomainCatalogOut)
async def domain_catalog(user: User = Depends(get_current_user)) -> DomainCatalogOut:
    """可选方向的分组目录 —— 词表来自 harness，平台不存第二份。"""
    try:
        groups = domain_service.catalog(lang=language_for(user))
    except HarnessContractUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail=t("error.vocabulary_catalog", language_for(user)),
        ) from exc
    return DomainCatalogOut(
        groups=[
            DomainGroup(
                archive=group["archive"],
                label=group["label"],
                categories=[
                    DomainOption(
                        domain=option["domain"],
                        label=option["label"],
                        kind=option.get("kind", "spine"),
                    )
                    for option in group["categories"]
                ],
            )
            for group in groups
        ]
    )


@router.get("/digests/{domain:path}", response_model=FeedItemOut | None)
async def get_domain_digest(
    domain: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedItemOut | None:
    """这个方向本周的动向简报；没有就现生成一份（生成一次，全平台共享）。

    返回 `null` 表示"这周这个方向的内容还不够缩成一段" —— 那不是错误。
    """
    item = await digest.ensure_digest(db, domain=domain, user=user)
    if item is None:
        return None
    return _to_out(item)


@router.post("/shares", response_model=FeedItemOut, status_code=201)
async def share_link(
    data: SharedLinkWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedItemOut:
    """转一条链接进来，平台抓标题和摘要做成卡片。

    这是冷启动期摩擦最低的 UGC：发原创贴很难，转一条链接加一句话人人肯干。
    也是 X / 公众号 / 知乎那类封闭生态唯一体面的入口。
    """
    try:
        preview = await fetch_preview(data.url)
    except LinkRejected as exc:
        # 拒收原因原样给用户 —— 他要能知道是链接的问题还是平台的问题。
        raise HTTPException(status_code=422, detail=exc.said_in(language_for(user))) from exc

    key = canonical.canonical_key(url=preview.url)
    if not key:
        raise HTTPException(status_code=422,
                            detail=t("error.link_has_no_identity", language_for(user)))

    existing = await db.scalar(select(FeedItem).where(FeedItem.canonical_key == key))
    if existing is not None:
        # 已经有人分享过（或采集器已经收过）。不新建一条，把已有那条给他 ——
        # 同一份东西在流里出现两次，比"你分享的这条已经在了"更难受。
        source_names, author_names = await _lookup_names(db, [existing])
        return _to_out(existing, source_names=source_names, author_names=author_names)

    try:
        clean_domains = [d for d in data.domains if domain_service.is_known_domain(d)]
    except HarnessContractUnavailable:
        clean_domains = []

    record = FeedItem(
        canonical_key=key,
        kind=FeedItemKind.POST,
        title=preview.title,
        url=preview.url,
        # 用户的一句话在前，抓到的页面摘要在后 —— 他为什么转这条，比页面
        # 自己怎么介绍自己更重要。
        summary="\n\n".join(p for p in (data.comment.strip(), preview.summary) if p) or None,
        authors=[],
        venue=preview.venue or None,
        published_at=datetime.now(UTC),
        domains=clean_domains,
        author_user_id=user.id,
        organization_id=_audience_id(user),
        visibility=data.visibility,
        extra={"shared": True},
    )
    db.add(record)
    await db.flush()
    return _to_out(record, author_names={user.id: user.display_name})


@router.get("/status", response_model=FeedStatusOut)
async def feed_status(db: AsyncSession = Depends(get_db)) -> FeedStatusOut:
    """源健康与采集状态。

    有这个端点是因为：一个静默不工作的源，和一个"这周确实没新内容"的源，
    从资讯流本身看长得一模一样。
    """
    sources = list(
        (await db.execute(select(FeedSource).order_by(FeedSource.name))).scalars().all()
    )
    total = await db.scalar(select(func.count()).select_from(FeedItem)) or 0
    return FeedStatusOut(
        sources=[
            SourceHealthOut(
                id=s.id,
                kind=s.kind,
                name=s.name,
                is_active=s.is_active,
                domains=[str(d) for d in (s.domains or [])],
                poll_interval_seconds=s.poll_interval_seconds,
                last_polled_at=s.last_polled_at,
                last_success_at=s.last_success_at,
                last_item_count=s.last_item_count,
                consecutive_failures=s.consecutive_failures,
                last_error=s.last_error,
            )
            for s in sources
        ],
        total_items=int(total),
        collector_enabled=settings.feed_collector_enabled,
        external_fetch_enabled=settings.feed_external_fetch_enabled,
        domain_registry_available=domain_service.registry_available(),
    )


# ── 自动挖掘 ────────────────────────────────────────────────────────────────


async def _curation_state(db: AsyncSession, user: User) -> CurationOut:
    backend = await feed_bridge.curation_backend(db, user)
    stored = curation.stored(user)
    last_raw = stored.get("curated_at")
    last: datetime | None = None
    if isinstance(last_raw, str) and last_raw:
        try:
            last = datetime.fromisoformat(last_raw)
        except ValueError:
            last = None
    inferred = list(curation.inferred_domains(user))
    projects = await curation.user_projects(db, user)
    project_status = curation.project_context.collection_status(user)
    if project_status == "current":
        if not projects:
            project_status = "no_projects"
        else:
            examples = await curation.saved_project_examples(db, user, projects)
            if stored.get("curated_fingerprint") != curation.project_fingerprint(projects, examples):
                project_status = "pending"
    no_projects = project_status == "no_projects"
    if no_projects:
        inferred = []
    return CurationOut(
        enabled=curation.is_enabled(user),
        # 「配了模型吗」和「用户开了吗」分开答 —— 合成一个布尔值，用户就
        # 分不清"我没开"和"开了也没用"。
        available=discovery.role_available(backend is not None),
        model_label=(
            f"{backend.display_name} · {backend.model}" if backend is not None else None
        ),
        last_run_at=last,
        last_error=stored.get("curated_error") or None,
        inferred_domains=inferred,
        inferred_domain_labels=_labels(inferred, language_for(user)),
        inferred_queries=[] if no_projects else list(curation.inferred_queries(user)),
        project_status=project_status,
        local_project_count=sum(not getattr(project, "home", "") for project in projects),
        remote_project_count=sum(bool(getattr(project, "home", "")) for project in projects),
    )


@router.get("/curation", response_model=CurationOut)
async def get_curation(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CurationOut:
    """自动挖掘的开关状态 + 正在为你服务的模型。"""
    return await _curation_state(db, user)


@router.put("/curation", response_model=CurationOut)
async def put_curation(
    data: CurationWrite,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CurationOut:
    """开/关自动挖掘。

    打开时**立刻跑一次**，不等下一轮采集：用户刚点完开关，界面上什么都没变
    的话，他没法分辨是"在后台排队"还是"这个开关没接线"。

    关掉时保留已推断的结果不删 —— 他可能只是想省钱，而那些方向仍然是对的；
    真要清掉，删具体某一条（`DELETE /feed/interests/inferred/{domain}`）
    才是他表达"这个推错了"的动作。
    """
    if data.enabled:
        backend = await feed_bridge.curation_backend(db, user)
        if backend is None:
            # 打不开就说清为什么，别让开关弹回去而不给理由。
            raise HTTPException(
                status_code=409,
                detail=t("curation.no_model", language_for(user)),
            )

    preferences = dict(user.preferences) if isinstance(user.preferences, dict) else {}
    feed_prefs = dict(preferences.get("feed") or {})
    feed_prefs["auto_curation"] = bool(data.enabled)
    preferences["feed"] = feed_prefs
    user.preferences = preferences
    await db.flush()

    if data.enabled:
        # 立刻跑一次。失败不抛 —— `curate` 会把原因写进偏好，下面照常返回，
        # 界面上就能看到"开着但没工作，因为 X"。
        await curation.curate(db, user=user, force=True)
        from app.models.feed import FeedDailyPick

        today = await db.get(FeedDailyPick, (user.id, datetime.now(UTC).date()))
        if today is not None:
            # 方向变了，今天的选摘就该重算 —— 否则用户刚开完开关，
            # 日报还是老三条，看起来像这个开关没生效。
            await db.delete(today)
        await db.flush()

    # The independent worker must see the saved opt-in before reading its queue.
    await db.commit()
    if data.enabled:
        from app.services.feed.scheduler import feed_collector

        feed_collector.request_project_refresh()
    else:
        from app.services.feed import project_work

        project_work.revoke(user.id)
    return await _curation_state(db, user)


@router.delete("/interests/inferred/{domain:path}", response_model=InterestsOut)
async def reject_inferred_domain(
    domain: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InterestsOut:
    """删掉一条推断出来的方向，并**记住别再推**。

    只从列表里移除是不够的：下次挖掘会把它重新推断出来，用户于是每天删同一个，
    而系统看起来像没听见。
    """
    preferences = dict(user.preferences) if isinstance(user.preferences, dict) else {}
    feed_prefs = dict(preferences.get("feed") or {})
    inferred = [d for d in (feed_prefs.get("inferred_domains") or []) if d != domain]
    rejected = list(feed_prefs.get("rejected_domains") or [])
    if domain not in rejected:
        rejected.append(domain)
    feed_prefs["inferred_domains"] = inferred
    feed_prefs["rejected_domains"] = rejected[:80]
    preferences["feed"] = feed_prefs
    user.preferences = preferences
    await db.flush()
    return await _interests_state(db, user)


@router.get("/items/{item_id}/image")
async def get_item_image(
    item_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """条目的配图 —— **每一条都有**，按优先级回退：

      1. feed 自带的图（出版商自己选的配图），由后端代取；
      2. 论文 PDF 里裁出来的插图（arXiv / bioRxiv 的 feed 没有图，但论文有）；
      3. 对应期刊的封面（单独标记，与论文插图区分）；
      4. 生成的排版封面（明显是生成的，不冒充任何科学插图）。

    **由后端代取而不是把外链交给浏览器**：直连外链等于每次打开首页就向出版商
    广播一次"这个用户在读这条"（IP + Referer）。接口收 `item_id` 不收 URL ——
    地址来自我们自己的库，所以这条路上没有 SSRF 面。
    """
    item = await db.scalar(
        select(FeedItem).where(FeedItem.id == item_id, _visible_clause(user))
    )
    if item is None or not _eligible_feed_item(item):
        raise HTTPException(status_code=404, detail=say(refusals.FEED_ITEM_NOT_FOUND, language_for(user)))

    headers = {
        # 图不随登录状态变，但它属于某个条目 —— 交给浏览器私有缓存，不给中间
        # 代理缓存（那会把"谁看过哪条"泄露到另一层）。
        "Cache-Control": "private, max-age=86400",
        # 我们代取的第三方内容，不该被当成脚本或页面执行。
        "X-Content-Type-Options": "nosniff",
        "X-Feed-Image-Kind": "paper_figure",
    }

    # 0. 共享 literature catalog 中已经由后台采集器准备好的 figure。
    #     这一分支只读本地文件，绝不在用户请求时联网。
    local_figure = _local_literature_figure(item)
    if local_figure is not None:
        return Response(
            content=local_figure.read_bytes(),
            media_type=_image_media_type(local_figure),
            headers=headers,
        )

    # ① feed 自带的图
    if item.image_url:
        try:
            body, content_type = await fetch_image(item.image_url, paper_doi=_item_paper_doi(item))
            return Response(content=body, media_type=content_type, headers=headers)
        except ImageUnavailable as exc:
            # 取不回来就往下走，不是错误 —— 下面还有两级。
            logger.info("Feed image unavailable for %s: %s", item_id, exc)

    # ② 论文 PDF 里的插图。落盘缓存：同一条只做一次，重启也不重做
    #    （每次都重下一遍 PDF，对 arXiv 不礼貌，对我们也慢）。
    cached = thumbnail.cache_path(item_id)
    if cached.is_file():
        return Response(content=cached.read_bytes(), media_type="image/png", headers=headers)

    pdf_url = thumbnail.pdf_url_for(item.url)
    missed = thumbnail.miss_path(item_id)
    pdf_pending = bool(pdf_url) and not missed.exists()
    if pdf_pending:
        # 2026-09-01 生产止血：插图补取挪到后台（见 thumbnail.ensure_cached_in_background
        # 的说明——此前在用户请求里排队下载 PDF，实测单请求挂 394 秒，占满浏览器
        # 连接导致整个 UI 点不动）。本次请求立即回③生成封面，下次刷到即真图。
        thumbnail.ensure_cached_in_background(item_id, pdf_url)

    # ③ 期刊封面只读共享缓存；首次获取在后台，不阻塞卡片。
    journal_asset, cover_pending = journal_covers.get_or_schedule(item)
    fallback_headers = {**headers, "Cache-Control": "private, max-age=300"}
    if pdf_pending or cover_pending:
        fallback_headers.update({
            "X-Feed-Image-Pending": "paper_figure" if pdf_pending else "journal_cover",
            "Cache-Control": "private, no-store",
        })
    if journal_asset:
        return Response(
            content=journal_asset[0], media_type=journal_asset[1],
            headers={**fallback_headers, "X-Feed-Image-Kind": "journal_cover"},
        )

    # ④ 生成的封面。**不缓存到盘**：它是纯函数算出来的，几百字节，
    #    重算比读盘还快，而且改了样式立刻全站生效。
    venue = item.venue
    if not venue and item.source_id:
        venue = await db.scalar(select(FeedSource.name).where(FeedSource.id == item.source_id))
    cover = thumbnail.generated_cover(
        title=item.title,
        venue=venue or "",
        domain=next(iter(item.domains or []), ""),
    )
    return Response(content=cover, media_type="image/svg+xml",
                    headers={**fallback_headers, "X-Feed-Image-Kind": "generated_cover"})
