"""Chat harness endpoints with persistent conversations.

Two scopes are intentionally separate:
- Global chat: sees a compact list of the user's projects and can open a new
  project with a single starting research node.  No previous-conversation
  context is injected (clean slate).
- Project chat: sees only the selected project's graph/scheduling context.
  When a conversation_id is provided, summaries from up to 3 previous
  conversations in the same project are injected into the system prompt.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal, assert_never

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from app.services.sse import sse_response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import get_current_user
from app.services.user_interface import language_for
from app.database import get_db
from app.models.execution import Run, SessionProjection
from app.models.project import Project
from app.models.user import User
from app.policies import can_access_project
from app.services import refusals, run_failures, turn_dispatch, turn_inputs
from app.services.sessions import (
    create_session,
    get_session,
    mechanical_session_title,
    require_drive_access,
)

router = APIRouter()
logger = logging.getLogger(__name__)
LOCAL_SSE_KEEPALIVE_SECONDS = 180


class ChatMessageIn(BaseModel):
    role: Literal["user", "assistant"] = "user"
    content: str


class ChoiceAnswer(BaseModel):
    """人点了呈递里的**某一项** —— 身份是 `{offer_id, choice_id}`，附言可空。

    带上身份，harness 侧判定答复是一次集合成员检查；文案回传只是兼容层：
    2026-08-19 实测，界面印的选项与框架的合法集分叉时，文案解析会**静默丢弃**
    人的授权（点三次、三次都消失）。
    """

    kind: Literal["choice"]
    offer_id: str | None = None
    choice_id: str = Field(..., min_length=1)
    note: str = ""


class TextAnswer(BaseModel):
    """人说了一句话 —— 开新一轮、插话、或回答一个自由文本问题。"""

    kind: Literal["text"]
    text: str = Field(..., min_length=1)
    # Free text can refer to a question without selecting an option.
    offer_id: str | None = Field(default=None, pattern=r"^\S+$")

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        # 「空」只在这里定义一次。全空白和空串是同一件事 —— 让它在门口就 422，
        # 而不是穿过五层之后在某一层被静默吞掉。
        stripped = value.strip()
        if not stripped:
            raise ValueError("text must not be blank")
        return stripped


#: 一次提交只能是这两种之一，由 `kind` 判别。
#:
#: ## 为什么线格式是和类型，而不是 `message` + 可选 `choice`（2026-09-03）
#:
#: 旧格式里 `message` 可空当且仅当 `choice` 在场 —— 这条规则没有写在任何一处，
#: 于是卡片、workspace、hook、本模型四层各自写了一遍"有没有东西可发"，
#: 8-31 改了前两层、后两层原样：点了选项不写附言 → hook 静默 return →
#: 请求根本没出浏览器（cuib 09-03，会话 de4632cc）。同形事故此前已发生过三次。
#:
#: 和类型把"哪一种提交"变成解析结果：`choice` 分支附言天然可空，`text` 分支
#: 天然非空。下游没有第二个地方需要再判一次 —— 也就没有第二个地方可以判错。
#: 前端的 TS 类型由本模型**生成**（contracts/generate_wire_types.py），不是手抄。
Answer = Annotated[ChoiceAnswer | TextAnswer, Field(discriminator="kind")]


class DurationBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration_minutes: int = Field(gt=0, strict=True)


class AbsoluteBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deadline_at: AwareDatetime

    @field_validator("deadline_at", mode="before")
    @classmethod
    def _timestamp(cls, value):
        if not isinstance(value, (str, datetime)):
            raise ValueError("deadline_at requires a timestamp with a timezone")
        return datetime.fromisoformat(value) if isinstance(value, str) else value


def freeze_deadline(budget: DurationBudget | AbsoluteBudget, received: datetime, language: str = "en") -> dict:
    """Resolve a human submission once, on the server's UTC clock."""
    try:
        end = (received + timedelta(minutes=budget.duration_minutes) if isinstance(budget, DurationBudget)
               else budget.deadline_at.astimezone(timezone.utc))
    except OverflowError:
        raise HTTPException(422, _say({"zh": "设定的时长超出日期范围",
                                       "en": "Requested duration exceeds the supported date range"}, language)) from None
    if end <= received:
        raise HTTPException(422, _say({"zh": "截止时间须晚于提交时间",
                                       "en": "The research deadline must be in the future"}, language))
    reserve = min(timedelta(seconds=60), (end - received) / 10)
    return {"accepted_at": received.isoformat(), "deadline_at": end.isoformat(),
            "closeout_at": (end - reserve).isoformat()}


class ChatRequest(BaseModel):
    answer: Answer
    input_id: str | None = Field(None, min_length=1, max_length=80)
    # Omitted for legacy clients, [] for a submission with no new files.
    upload_ids: list[str] | None = Field(None, max_length=32)
    retry_of: str | None = Field(None, min_length=1, max_length=80)
    target: turn_inputs.InputTarget | None = None
    time_budget: DurationBudget | AbsoluteBudget | None = None
    history: list[ChatMessageIn] = []
    conversation_id: str | None = None


def turn_input_for(answer: ChoiceAnswer | TextAnswer) -> tuple[str, dict[str, Any] | None]:
    """把一次提交翻成执行层的 `(message, choice)` —— **整个后端只在这里翻一次**。

    执行层（`execute_local_turn` → harness `answer` op）沿用 message + choice 两个
    参数：它们是给模型/框架的载荷，不是"这次提交是什么"的判据。判据只在入口。
    """
    match answer:
        case ChoiceAnswer():
            return answer.note.strip(), {"offer_id": answer.offer_id, "choice_id": answer.choice_id}
        case TextAnswer():
            return answer.text, None
        case _:  # pragma: no cover - 穷举由类型检查保证
            assert_never(answer)


class CreatedProjectOut(BaseModel):
    id: str
    name: str
    start_node_type: str
    start_node_id: str | None = None
    auto_started: bool = False
    scheduler_state: str | None = None


class ExecutedAction(BaseModel):
    action: str  # "start_scheduler" | "stop_scheduler"
    success: bool
    detail: str | None = None


class ConceptAnnotationOut(BaseModel):
    """A concept mention detected in the reply text."""

    text: str
    start: int
    end: int
    concept_id: str
    concept_type: str


class ChatResponse(BaseModel):
    reply: str
    scope: Literal["global", "project"]
    conversation_id: str | None = None
    created_project: CreatedProjectOut | None = None
    executed_actions: list[ExecutedAction] = []
    suggested_actions: list[dict[str, Any]] = []
    concept_annotations: list[ConceptAnnotationOut] = []
    usage: dict[str, Any] = {}


def _format_declared_skills(skills: list[Any]) -> str:
    if not skills:
        return ""
    lines = ["## Declared Methodological Skills"]
    for skill in skills:
        if isinstance(skill, dict):
            name = skill.get("name", "unnamed_skill")
            desc = skill.get("description", "")
            purpose = skill.get("purpose", "")
            line = f"- **{name}**"
            if desc:
                line += f": {desc}"
            if purpose:
                line += f" Purpose: {purpose}"
            lines.append(line)
        else:
            lines.append(f"- **{skill}**")
    return "\n".join(lines)


def _append_harness_sections(system_parts: list[str], harness: Any) -> None:
    if harness.rules:
        system_parts.append("## Rules\n" + "\n".join(f"- {r}" for r in harness.rules))
    if harness.guidelines:
        system_parts.append("## Guidelines\n" + "\n".join(f"- {g}" for g in harness.guidelines))
    skills_block = _format_declared_skills(harness.skills)
    if skills_block:
        system_parts.append(skills_block)


def _tool_result_payload(result: dict[str, Any]) -> dict[str, Any]:
    payload = result.get("result")
    return payload if isinstance(payload, dict) else result



# `_annotate_reply`（用 concept_linker 给回复里的 KB 概念加链接）随本服务自己那套
# agent loop 一起退役：它定义在这里但**从未被调用**，而它依赖的 concept_linker 只
# 认本服务的 kb_concepts 表 —— 而概念现在由 harness 沉淀。要恢复这个能力应当基于
# harness KB 重做，而不是留一份够不到、且指向错库的实现。




def _say(phrase: dict[str, str], lang: str) -> str:
    """缺哪种语言就退回中文 —— 和 run_failures._say 同一条规则。"""
    return phrase.get(lang) or phrase["zh"]


# ── Streaming chat endpoints ─────────────────────────────────────


def _admitted_response(
    db, project, conversation, user, data, admitted, deadline, abandoned_pause=None
):
    if admitted.route == "start":
        return _local_execution_stream(
            db=db,
            project=project,
            conversation=conversation,
            user=user,
            data=data,
            deadline=deadline,
            abandoned_pause=abandoned_pause,
            command_id=admitted.command.id,
        )
    if admitted.route == "queued":
        turn_dispatch.schedule(
            async_sessionmaker(db.bind, expire_on_commit=False), conversation.session_id, project.id
        )
    receipt = admitted.receipt()
    lang = language_for(user)

    async def events():
        if receipt["routed"] == "interject" and receipt["deliveredAt"]:
            for event, detail in [
                (
                    "interject.delivered",
                    {"zh": "补充已送达本轮。", "en": "Input delivered to this turn."},
                ),
                (
                    "interject.occupancy",
                    {"zh": "当前执行仍在进行。", "en": "The turn is still running."}
                    if receipt.get("occupancy") == "working"
                    else {"zh": "助手已接收。", "en": "The assistant received your input."},
                ),
            ]:
                yield (
                    "data: "
                    + json.dumps(
                        {"type": "progress", "event": event, "detail": _say(detail, lang)},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
        yield "data: " + json.dumps(receipt, ensure_ascii=False) + "\n\n"

    return sse_response(events(), release=db)


def _local_execution_stream(
    *,
    data: ChatRequest,
    user: User,
    db: AsyncSession,
    conversation: SessionProjection,
    project: Project,
    abandoned_pause: str | None = None,
    command_id: str | None = None,
    answer_run_id: str | None = None,
    deadline: dict | None = None,
) -> StreamingResponse:
    """Start a server-owned durable execution and expose SSE as one observer."""
    import asyncio

    from app.services.local_execution import (
        execute_local_turn,
        retain_detached_execution,
    )

    if db.bind is None:
        raise RuntimeError("The request database Session is not bound")
    worker_sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    user_id = str(user.id)
    session_id = str(conversation.session_id)
    project_id = str(project.id)
    # 「这次提交是什么」在入口已经解析成 `data.answer`；这里只把它翻成执行层的
    # 载荷（给模型的附言 + 对哪一次呈递选了哪一项），一处翻译，不再判断。
    message, choice_payload = turn_input_for(data.answer)
    event_queue: asyncio.Queue = asyncio.Queue()
    observer_attached = True
    saw_token_delta = False
    # 语言在这里取，不在下面那个 except 里取：`language_for` 读 ORM 属性，而失败
    # 路径上这一轮多半已经 commit 过（属性过期）或会话已关，再读就是一次惰性刷新
    # —— 在 async 会话上那是 MissingGreenlet，于是**兜底的错误事件自己也抛**，
    # 用户什么都收不到。同 local_execution 那一处（2026-09-16 实测）。
    failure_language = language_for(user)

    async def emit(event: dict) -> None:
        if observer_attached:
            await event_queue.put(event)

    async def on_progress(event: dict) -> None:
        nonlocal saw_token_delta
        if event.get("event") == "token.delta" and isinstance(event.get("text"), str):
            saw_token_delta = True
            await emit({"type": "token", "text": event["text"]})
            return
        await emit({"type": "progress", **event})

    async def run_worker() -> None:
        try:
            # 静默作废一个用户正看着的问题 = 他以为自己答上了，其实没有。
            # 续跑本身是对的，但这件事必须**说出来**。
            if abandoned_pause:
                await emit(
                    {
                        "type": "progress",
                        "event": "pause.abandoned",
                        "detail": _say({
                            "zh": "之前等你回答的问题已失效，这条消息会开始一次新的执行。对话记录不受影响。",
                            "en": (
                                "The earlier question waiting for your answer has expired, so this "
                                "message starts a new run. The conversation history is unaffected."
                            ),
                        }, failure_language),
                        "runId": abandoned_pause,
                        "iteration": 1,
                    }
                )
            async with worker_sessions() as worker_db:
                worker_user = await worker_db.get(User, user_id)
                worker_conversation = await worker_db.get(SessionProjection, session_id)
                worker_project = await worker_db.get(Project, project_id)
                if not worker_user or not worker_conversation or not worker_project:
                    raise RuntimeError("Detached execution context is no longer available")
                if command_id:
                    result = await turn_dispatch.run_ready(
                        worker_db,
                        user=worker_user,
                        project=worker_project,
                        conversation=worker_conversation,
                        command_id=command_id,
                        on_progress=on_progress,
                    )
                    if result is None:
                        receipt = await turn_inputs.current_receipt(
                            worker_db, session_id, command_id
                        )
                        if receipt["status"] == "queued":
                            turn_dispatch.schedule(worker_sessions, session_id, project_id)
                        await emit(receipt)
                        return
                else:
                    result = await execute_local_turn(
                        worker_db,
                        user=worker_user,
                        conversation=worker_conversation,
                        message=message,
                        project=worker_project,
                        on_progress=on_progress,
                        choice=choice_payload,
                        **({"text_offer_id": data.answer.offer_id}
                           if isinstance(data.answer, TextAnswer) and data.answer.offer_id else {}),
                        **({"answer_run_id": answer_run_id} if answer_run_id else {}),
                        **({"research_deadline": deadline} if deadline else {}),
                    )
            platform_failure = result.pop("platform_failure", None)
            if isinstance(platform_failure, dict):
                # 整份摊开，不逐个字段手抄。手抄的那份必然比源头少几个字段
                # （`detail` / `reference` 就是这么漏掉的），而且加新字段时
                # **两边都不报错**，只是流里悄悄少一块。
                await emit(
                    {
                        "type": "error",
                        "status": "failed",
                        "runId": result.get("run_id"),
                        "commandId": result.get("command_id"),
                        **platform_failure,
                    }
                )
                return
            reply = result.pop("reply")
            # Providers without a streaming callback still receive one honest
            # completed reply. Never simulate token streaming by slicing it.
            if not saw_token_delta and reply:
                await emit({"type": "token", "text": reply})
            await emit(
                {
                    "type": "done",
                    **result,
                    # 权威终稿随终帧送达（2026-08-17）。
                    #
                    # 流过 token 时这行以前是不发的，于是客户端手里只剩**逐个
                    # token 拼起来的一坨** —— 那是这一轮所有中间轮次的散文首尾
                    # 相接，不是回复。症状：同一段话在对话里出现两次（上面大字
                    # 是拼接产物，下面"第 N 轮"是同一段的叙述事件）。
                    #
                    # 流式的价值是**过程可见**，不是"过程即结论"。所以两者都保留
                    # 各自的职责：token 负责跑的时候有反馈，`reply` 负责收尾时
                    # 把消息收敛成回复契约认可的那一段。
                    "reply": reply,
                    "created_project": None,
                    "executed_actions": [],
                    "concept_annotations": [],
                }
            )
        except Exception as exc:
            logger.exception("Local execution failed")
            if command_id:
                async with worker_sessions() as recovery_db:
                    await turn_inputs.close_failed_input(recovery_db, command_id)
            # 这里原来是 `{"type": "error", "message": str(exc)}` —— 兜底路径
            # 反而是全流程**唯一一处连脱敏都没有**的用户可见出口：任何在
            # `execute_local_turn` 之外炸的异常，连同它字符串里可能夹带的路径
            # 和令牌，原样进用户的会话。兜底路径最少被走到，也最少被看见。
            await emit(
                {
                    "type": "error",
                    "status": "failed",
                    **run_failures.describe(exc, lang=failure_language).as_record(),
                }
            )

    async def event_gen():
        nonlocal observer_attached
        task = asyncio.create_task(run_worker())
        retain_detached_execution(task, project_id=str(project.id))
        try:
            while True:
                try:
                    event = await asyncio.wait_for(
                        event_queue.get(), timeout=LOCAL_SSE_KEEPALIVE_SECONDS
                    )
                    yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
                    if event["type"] in {"done", "error"}:
                        break
                except TimeoutError:
                    # A quiet long-running tool is not a failed Run. Keep the
                    # observer connection alive and continue waiting for the
                    # server-owned execution.
                    yield ": keepalive\n\n"
        finally:
            # The execution belongs to the App Server. Closing this generator
            # only removes one observer; durable event/run endpoints provide
            # the reconnect/polling path while the task continues.
            observer_attached = False

    # The detached worker opens its own short-lived database sessions; release
    # the request Session so multi-hour SSE streams never pin a DB connection.
    return sse_response(event_gen(), release=db)


@router.post("/global/stream")
async def global_chat_stream(
    data: ChatRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Global execution-only chat is retired; a durable Project Session is required."""
    raise HTTPException(
        status_code=409,
        detail=_say({"zh": "请先选择或创建一个项目",
                     "en": "Choose or create a Project before starting a Research Session"}, language_for(user)),
    )



@router.post("/projects/{project_id}/stream")
async def project_chat_stream(
    project_id: str,
    data: ChatRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream project chat response as SSE.

    Since project chat uses AgentLoop (multi-turn tool calling), we can't stream
    individual tokens. Instead, we stream progress events (tool calls, thinking)
    and then the final response as token chunks.
    """
    lang = language_for(user)
    deadline = freeze_deadline(data.time_budget, datetime.now(timezone.utc), lang) if data.time_budget else None
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail=_say(refusals.PROJECT_NOT_FOUND, lang))
    if not await can_access_project(db, user, project):
        raise HTTPException(status_code=403, detail=_say(refusals.NOT_AUTHORIZED_FOR_PROJECT, lang))
    conversation: SessionProjection | None = None
    if data.conversation_id:
        _, conversation = await get_session(db, user, project_id, data.conversation_id)
    from app.services.harness_sessions import (
        HarnessSessionStaleError,
        assert_conversation_runtime_available,
        harness_session_manager as _hsm,
    )
    progress = data.target is not None and data.target.mode == "progress"
    if progress and (
        conversation is None or not isinstance(data.answer, TextAnswer) or data.answer.offer_id
    ):
        raise HTTPException(422, _say({
            "zh": "请在已有会话中发送文字进度问题。",
            "en": "Progress checks require an existing session and a text question.",
        }, lang))
    paused = None
    if conversation is not None:
        await require_drive_access(
            db, user=user, project=project, session_id=conversation.session_id
        )
    if conversation is not None and not progress:
        worker = (str(project.id), str(conversation.session_id))
        # Resolve the original worker before deciding where to send the answer.
        if not _hsm.has_live_runtime(*worker):
            await _hsm.adopt_live_worker(*worker, owner_user_id=user.id)

        paused = _hsm.paused_binding(*worker)
        if paused and not data.target:
            await turn_inputs.lock_inputs(db, conversation)
            owner = await db.get(Run, paused.run_id, populate_existing=True)
            if owner and (owner.summary or {}).get("interruptionRequestedAt"):
                paused = None

    # Both a click and a reply to a displayed question must address that
    # presentation. Never turn a late reply into a new task or an interjection.
    match data.answer:
        case ChoiceAnswer() | TextAnswer(offer_id=str()):
            if data.target:
                raise HTTPException(422, _say({
                    "zh": "答复只能发送给原问题，不能同时指定另一轮任务。",
                    "en": (
                        "A reply must address the original question without targeting another turn."
                    ),
                }, lang))
            if paused is None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        **run_failures.copy_for("no_pause_to_answer", lang),
                        "message": _say(
                            {
                                "zh": "这个问题已无需回答，请刷新会话查看最新状态。",
                                "en": (
                                    "This question no longer needs an answer. "
                                    "Refresh the Session to see its latest state."
                                ),
                            },
                            lang,
                        ),
                        "sessionId": data.conversation_id,
                    },
                )
            # 答复要指回**它回答的那一次呈递**。运行时自己也核这条（offer_superseded），
            # 但那时答复已经排进队、等到锁空才被拒，人看到的是空气泡加同一张卡。
            # 入口就核，用运行时报上来的活呈递身份，一分钟前的卡当场 409。
            live_offer = _hsm.paused_offer_id(str(project.id), str(conversation.session_id))
            expired_offers = _hsm.paused_expired_offer_ids(str(project.id), str(conversation.session_id))
            answered_offer = (data.answer.offer_id or "").strip()
            if answered_offer and answered_offer != live_offer:
                if answered_offer in expired_offers:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            **run_failures.copy_for("approval_expired", lang),
                            "message": _say(
                                {
                                    "zh": "上次确认已超时，原操作尚未执行。请核对并确认当前审批卡。",
                                    "en": (
                                        "Your previous approval timed out before the operation ran. "
                                        "Review and confirm the renewed card."
                                    ),
                                },
                                lang,
                            ),
                            "sessionId": data.conversation_id,
                            "answeredOfferId": answered_offer,
                            "currentOfferId": live_offer,
                        },
                    )
                raise HTTPException(
                    status_code=409,
                    detail={
                        **run_failures.copy_for("offer_superseded", lang),
                        "message": _say(
                            {
                                "zh": "这张卡片已过期，有新的问题在等你回答。请刷新会话后回答最新的卡片。",
                                "en": (
                                    "This card is out of date; a newer question is waiting. "
                                    "Refresh the Session and answer the latest card."
                                ),
                            },
                            lang,
                        ),
                        "sessionId": data.conversation_id,
                        "answeredOfferId": answered_offer,
                        "currentOfferId": live_offer,
                    },
                )
        case TextAnswer():
            if not conversation:
                conversation = await create_session(
                    db,
                    user=user,
                    project=project,
                    # 与 `set_session_title_from_first_message` 用同一个截断函数：两份
                    # 各自演化的截断会让"这标题是不是机器起的"变成不可判的问题，自动
                    # 命名也就无从判断该不该覆盖。
                    title=mechanical_session_title(data.answer.text) or "New research Session",
                    automatic_workspace=True,
                    summary=None,
                    model_backend_id=None,
                )
                await require_drive_access(
                    db, user=user, project=project, session_id=conversation.session_id
                )
        case _:  # pragma: no cover - 穷举由类型检查保证
            assert_never(data.answer)
    answers_pause = paused is not None and data.target is None
    if answers_pause and (data.upload_ids or data.retry_of):
        raise HTTPException(409, "Answer the pending question before sending attachments")
    abandoned_pause: str | None = None
    worker = (str(project.id), str(conversation.session_id))
    if answers_pause or (data.target is None and not _hsm.is_occupied(*worker)):
        try:
            await assert_conversation_runtime_available(
                db,
                project_id=str(project.id),
                conversation_id=str(conversation.session_id),
                user_id=user.id,
            )
        except HarnessSessionStaleError as error:
            from app.services.sessions import PAUSE_RECOVERY_MESSAGE, resume_stale_session

            recovery = error.details.get("pauseRecovery")
            if recovery and recovery["recorded"]:
                raise HTTPException(
                    409,
                    detail={
                        "code": "pause_recovery_required",
                        "message": _say(PAUSE_RECOVERY_MESSAGE, lang),
                        "sessionId": conversation.session_id,
                    },
                ) from error
            _, abandoned = await resume_stale_session(
                db, user=user, project=project, session_id=str(conversation.session_id)
            )
            abandoned_pause = abandoned[0] if abandoned else None
    if not answers_pause:
        admitted = await turn_inputs.admit(
            db,
            conversation,
            user,
            data.answer.text,
            input_id=data.input_id,
            upload_ids=(data.upload_ids or []) if "upload_ids" in data.model_fields_set else None,
            retry_of=data.retry_of,
            target=data.target,
            deadline=deadline,
        )
        return _admitted_response(
            db, project, conversation, user, data, admitted, deadline, abandoned_pause
        )
    # The detached worker uses its own short-lived database Session. Publish
    # any newly created Session/snapshot/driver state before it reloads them.
    await db.commit()
    return _local_execution_stream(
        data=data,
        user=user,
        db=db,
        conversation=conversation,
        project=project,
        abandoned_pause=abandoned_pause,
        deadline=deadline,
        answer_run_id=paused.run_id if paused else None,
    )
