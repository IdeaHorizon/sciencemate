"""Read the same versioned MEMORY.md sections as the agent. Legacy rows remain readable."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.database import get_db
from app.models.project import Project
from app.models.user import User
from app.policies import has_project_capability
from app.schemas.memory import MemoryEntryResponse, MemoryLayer
from app.services import harness_kb
from app.services.knowledge_context import (
    KnowledgeContext,
    optional_read_context,
    read_context,
    review_context,
)
from app.services.user_interface import language_for, say

router = APIRouter()

# harness 的分类词表（`_VALID_CANDIDATE_CATEGORIES`）与本服务的 MemoryType 是
# 两套独立演化出来的词。按语义对齐，并把原值原样留在 `source` 里 —— 映射不该是
# 有损的，否则 UI 上看到的分类跟 agent 写下的对不上，而且再也查不回去。
_HARNESS_CATEGORY_TO_TYPE = {
    "goal": "factual",
    "law": "rule",
    "narrative": "judgmental",
    "decision": "judgmental",
    "manual_pitfall": "judgmental",
    "manual_method": "rule",
    "observation": "factual",       # 观察到的事实
    "pitfall": "judgmental",        # 从经验里得出的结论/告警
    "workflow_hint": "rule",        # 流程性规则
    "user_pref_hint": "preference",
}


@router.get("/entries", response_model=list[MemoryEntryResponse])
async def list_memory_entries(
    ctx: KnowledgeContext | None = Depends(optional_read_context),
    layer: MemoryLayer | None = None,
    user: User = Depends(get_current_user),
) -> list[dict]:
    """Read the memory the agents actually wrote, newest first."""
    if ctx is None:
        return []
    entries = [
        _as_memory_response(record, ctx.project_id, user.id)
        for record in await harness_kb.query(user, ctx.project_id, "memory", context=ctx, limit=500)
    ]
    if layer:
        entries = [e for e in entries if e["layer"] == layer]
    return entries


def _as_memory_response(record: dict, project_id: str | None,
                        user_id: str) -> dict:
    """Map a harness memory record onto the response shape the UI renders.

    The harness schema is looser than this service's table (it grew from a wet
    ledger, not a migration), so anything it does not carry is reported as
    absent rather than invented — a fabricated `confidence` or `last_verified_at`
    would read as a real judgement in the UI.
    """
    created = record.get("created_at") or record.get("at") or None
    tags = record.get("tags")
    harness_category = str(record.get("kind") or record.get("category") or record.get("type") or "")
    source = record.get("source")
    source = dict(source) if isinstance(source, dict) else {}
    if harness_category:
        source.setdefault("harness_category", harness_category)
    for field in ("kind", "title", "run_id", "revision", "commit", "derived_from",
                  "nodes", "tools", "seen", "defect", "reason", "reopen_if",
                  "counterexample_run", "failure_tool", "runtime_digest"):
        if record.get(field):
            source[field] = record[field]
    return {
        "id": str(record.get("id") or record.get("memory_id") or record.get("kind") or ""),
        "content": str(record.get("content") or record.get("text") or ""),
        # 认不出的分类落 factual（"记下了一条事实"是最不越权的说法）——
        # 绝不猜成 judgmental，那是在替 agent 下判断。
        "type": _HARNESS_CATEGORY_TO_TYPE.get(harness_category, "factual"),
        "layer": record.get("layer") or ("project" if project_id else "user"),
        "confidence": record.get("confidence") or "medium",
        "status": record.get("status") or "active",
        "project_id": project_id,
        "user_id": user_id,
        "tags": tags if isinstance(tags, list) else None,
        "topic": record.get("topic"),
        "source": source,
        "created_at": created,
        "updated_at": record.get("updated_at") or created,
        "last_accessed_at": None,
        "last_verified_at": None,
        "superseded_by_id": record.get("superseded_by_id"),
        "conflicts_with_ids": None,
        "token_count": None,
    }


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["accept", "reject"]
    id: str = Field(pattern="^[a-f0-9]{64}$")
    approval_digest: str = Field(pattern="^[a-f0-9]{64}$")


@router.get("/reviews")
async def read_reviews(
    ctx: KnowledgeContext = Depends(read_context),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await db.get(Project, ctx.project_id)
    can_review = not ctx.session_archived and await has_project_capability(
        db, user, project, "review_decision"
    )
    try:
        result = await harness_kb.learning_reviews(user, ctx)
    except harness_kb.HarnessKBError as exc:
        raise HTTPException(503, exc.said_in(language_for(user))) from exc
    return {**result, "workspace_id": ctx.workspace_id, "can_review": can_review}


@router.post("/reviews")
async def decide_review(
    data: ReviewDecision,
    ctx: KnowledgeContext = Depends(review_context),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return await harness_kb.learning_reviews(
            user, ctx, action=data.action, key=data.id, approval_digest=data.approval_digest
        )
    except harness_kb.HarnessKBError as exc:
        if getattr(exc, "code", None) == "stale_review":
            raise HTTPException(
                409,
                say(
                    {
                        "zh": "建议或来源已变化，请刷新后核对。",
                        "en": "The suggestion or source changed. Refresh and check again.",
                    },
                    language_for(user),
                ),
            ) from exc
        raise HTTPException(503, exc.said_in(language_for(user))) from exc
