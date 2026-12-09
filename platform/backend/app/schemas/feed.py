"""科研资讯流的线上契约。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator, field_validator


class FeedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FeedItemOut(FeedModel):
    id: str
    kind: Literal["paper", "release", "deadline", "news", "digest", "post"]
    title: str
    url: str | None = None
    summary: str | None = None
    title_zh: str | None = None
    abstract_zh: str | None = None
    authors: list[str] = Field(default_factory=list)
    venue: str | None = None
    published_at: datetime | None = None
    domains: list[str] = Field(default_factory=list)
    #: 域的人读名，与 `domains` 同序。前端不该自己去查词表 —— 那就是把
    #: 词表抄到第三个地方。
    domain_labels: list[str] = Field(default_factory=list)
    source_name: str | None = None
    author_display_name: str | None = None
    #: 这条有没有配图。**不给外链**：前端拿到 URL 就会有人直接渲染它，而那
    #: 等于每次打开首页都向出版商广播一次。要图走 /feed/items/{id}/image。
    saved: bool = False
    saved_folder_id: str | None = None
    viewed: bool = False
    extra: dict = Field(default_factory=dict)


class FeedCard(FeedModel):
    """单流里的一条：内容 + 可验证理由 + 是否今日必读。

    「今日必读」是每天替你挑的少数几条，挂在流最前、带角标；其余内容
    同一条流往下刷，每条照旧带一句能被当场验证的推荐理由。
    """

    item: FeedItemOut
    reason: str = ""
    project_id: str | None = None
    project_name: str | None = None
    is_today_pick: bool = False
    #: 这条属于哪几路推荐（学科 / 期刊 / 学者 / 项目），至少一路。来源筛选只认它，
    #: 不从理由的措辞里猜 —— 理由按语言现说，措辞也会改。
    recommendation_sources: list[Literal["domain", "journal", "scholar", "project"]] = Field(min_length=1)


    @field_validator("reason", mode="before")
    @classmethod
    def decode_reason_entities(cls, value: str) -> str:
        # 期刊名、来源名是采集时原样存的，可能带 HTML 实体（`&amp;`）。
        from app.services.feed.profile import journal_display_name
        return journal_display_name(value)


class FeedProgressOut(FeedModel):
    phase: Literal["searching", "preparing", "queued", "settled", "failed"] = "settled"
    collected: int = 0
    prepared: int = 0
    pending: int = 0
    recommendable: int = 0
    translated: int = 0
    translation_pending: int = 0
    source_groups: list[dict] = Field(default_factory=list)
    project_error: bool = False
    domain_progress: list[dict] = Field(default_factory=list)
    source_progress: list[dict] = Field(default_factory=list)


class FeedTodayOut(FeedModel):
    """打开平台第一眼看到的一条流。"""

    feed: list[FeedCard] = Field(default_factory=list)
    has_more: bool = False
    onboarded: bool = False
    #: 没有任何个性化依据时为 true —— 界面据此说实话（"还没有你的方向，
    #: 先按最新给你看"），而不是假装这是为你挑的。
    personalized: bool = False
    #: 内容池为空时的原因，说人话。为空字符串表示一切正常。
    empty_reason: str = ""
    #: 当前是否正在按这个用户所选学科在线获取。前端仅在 true 时短轮询，
    #: 完成后自动停止，避免把“在线即时”变成永久轮询。
    refreshing: bool = False
    progress: FeedProgressOut = Field(default_factory=FeedProgressOut)


class DomainOption(FeedModel):
    domain: str
    label: str
    kind: Literal["spine", "leaf", "archive"] = "spine"


class DomainGroup(FeedModel):
    archive: str
    label: str
    categories: list[DomainOption] = Field(default_factory=list)


class DomainCatalogOut(FeedModel):
    groups: list[DomainGroup] = Field(default_factory=list)


class InterestsOut(FeedModel):
    domains: list[str] = Field(default_factory=list)
    domain_labels: list[str] = Field(default_factory=list)
    #: agent 从你的课题推断出来的，与手选的**分开返回** —— 界面要标明出处，
    #: 而且要能单独删掉某一条。混在一起就成了一个替你决定看什么的黑箱。
    inferred: list[DomainOption] = Field(default_factory=list)
    #: 从用户已有 Project 机械猜出来的预填建议 —— 不给空白问卷。
    suggested: list[DomainOption] = Field(default_factory=list)
    onboarded: bool = False


class InterestsWrite(FeedModel):
    domains: list[str] = Field(default_factory=list, max_length=40)


class JournalSubscription(FeedModel):
    key: str
    name: str
    issn: str = ""
    eissn: str = ""
    impact_factor: float | None = None
    jcr_quartile: str | None = None


class ScholarSubscription(FeedModel):
    key: str
    name: str
    source: Literal["kb", "literature", "openalex"] = "literature"
    author_id: str = ""
    orcid: str = ""
    institution: str = ""
    topics: list[str] = Field(default_factory=list)
    works_count: int = 0
    identity_status: Literal["resolved", "unresolved", "ambiguous", "unavailable"] = "unresolved"
    identity_candidates: list[dict] = Field(default_factory=list)
    identity_message: str = ""
    search_complete: bool = True

    @model_validator(mode="after")
    def normalize_identity(self):
        from app.services.feed.author_identity import openalex_id
        aid = openalex_id(self.author_id or self.key)
        self.identity_status = "resolved" if aid else (self.identity_status if self.identity_status in {"ambiguous", "unavailable"} else "unresolved")
        if aid:
            key_id = openalex_id(self.key)
            if key_id and key_id != aid:
                raise ValueError("Scholar key and author ID disagree")
            self.author_id = aid
            self.key = "openalex:" + aid
            self.source = "openalex"
        elif self.author_id or self.source == "openalex":
            raise ValueError("Invalid OpenAlex author ID")
        return self


class SubscriptionsOut(FeedModel):
    journals: list[JournalSubscription] = Field(default_factory=list)
    scholars: list[ScholarSubscription] = Field(default_factory=list)


class SubscriptionsWrite(FeedModel):
    journals: list[JournalSubscription] = Field(default_factory=list, max_length=200)
    scholars: list[ScholarSubscription] = Field(default_factory=list, max_length=200)


class SubscriptionSearchOut(FeedModel):
    journals: list[JournalSubscription] = Field(default_factory=list)
    scholars: list[ScholarSubscription] = Field(default_factory=list)


class SaveLocationWrite(FeedModel):
    folder_id: UUID | None = None


class SaveFolderWrite(FeedModel):
    name: str = Field(min_length=1, max_length=80)

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value):
        return value.strip() if isinstance(value, str) else value


class SaveFolderOut(FeedModel):
    id: str
    name: str
    item_count: int = 0


class SaveFoldersOut(FeedModel):
    folders: list[SaveFolderOut] = Field(default_factory=list)
    default_count: int = 0
    can_delete: Literal[True] = True


class EngagementWrite(SaveLocationWrite):
    action: Literal["impression", "open", "save", "dismiss"]

    @model_validator(mode="after")
    def folder_is_only_for_saves(self):
        if self.action != "save" and "folder_id" in self.model_fields_set:
            raise ValueError("A save folder can only be set for the save action")
        return self


class SharedLinkWrite(FeedModel):
    """转一条链接进来 —— 冷启动期摩擦最低的 UGC。"""

    url: str = Field(min_length=8, max_length=2000)
    comment: str = Field(default="", max_length=2000)
    domains: list[str] = Field(default_factory=list, max_length=3)
    visibility: Literal["platform", "organization"] = "organization"


class SavedPaperWrite(SaveLocationWrite):
    """文献检索里的一篇，收进「收藏」。

    检索结果来自外部检索（OpenAlex、学校馆藏……），没有对应的资讯条目；身份按 DOI /
    arXiv 编号 / 链接算，和采集来的论文同一把尺（`canonical.canonical_key`）。
    """

    title: str = Field(min_length=1, max_length=2000)
    url: str | None = Field(default=None, max_length=2000)
    doi: str | None = Field(default=None, max_length=300)
    authors: list[str] = Field(default_factory=list, max_length=200)
    venue: str | None = Field(default=None, max_length=1000)
    #: 检索结果给的发表日期（`2024-05-01`、`2024-5`、`2024` 都行）；没有就看 `year`。
    published: str | None = Field(default=None, max_length=40)
    year: int | None = Field(default=None, ge=1000, le=3000)
    abstract: str | None = Field(default=None, max_length=50_000)


class CurationOut(FeedModel):
    """自动挖掘开关的状态。

    `available` 与 `enabled` 是**两件事**：前者问"平台配了挖掘模型吗"，
    后者问"这个用户打开了吗"。合成一个布尔值，用户就分不清"我没开"和
    "开了也没用"，而这两种的处置完全不同。
    """

    enabled: bool = False
    #: `feed_curation` 角色配了可用模型吗。没有 → 开关显示为不可用。
    available: bool = False
    #: 正在为这个用户服务的挖掘模型（没有则为 None）。
    model_label: str | None = None
    #: 上次挖掘的时刻与失败原因（成功时为空）。
    last_run_at: datetime | None = None
    last_error: str | None = None
    #: 这次推断出来的方向与检索词 —— 必须看得见，不能是黑箱。
    inferred_domains: list[str] = Field(default_factory=list)
    inferred_domain_labels: list[str] = Field(default_factory=list)
    inferred_queries: list[str] = Field(default_factory=list)
    project_status: Literal["current", "no_projects", "unavailable", "pending"] = "pending"
    local_project_count: int = 0
    remote_project_count: int = 0


class CurationWrite(FeedModel):
    enabled: bool


class SourceHealthOut(FeedModel):
    """源健康。一个静默不工作的源和一个"这周确实没新东西"的源，
    从外面看长得一样 —— 这个视图就是用来把它们分开的。"""

    id: str
    kind: str
    name: str
    is_active: bool
    domains: list[str] = Field(default_factory=list)
    poll_interval_seconds: int
    last_polled_at: datetime | None = None
    last_success_at: datetime | None = None
    last_item_count: int | None = None
    consecutive_failures: int = 0
    last_error: str | None = None


class FeedStatusOut(FeedModel):
    sources: list[SourceHealthOut] = Field(default_factory=list)
    total_items: int = 0
    collector_enabled: bool = True
    external_fetch_enabled: bool = True
    #: 域词表读不读得到。读不到时资讯的域标签会集体缺失 —— 这是平台自己的
    #: 故障，必须能一眼看到，而不是表现成"内容都没有分类"。
    domain_registry_available: bool = True
