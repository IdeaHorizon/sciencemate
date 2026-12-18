"""Discuss a pending question using the existing scheduler and pause driver."""

from __future__ import annotations

import re

from core.approvals import PERMISSION_TYPES, ApprovalError, choice_for
from core.decision_offer import Offer, OfferContractError

# Ordinary questions can be answered by position in the original offer.
# No prefix match: "1 是什么意思？" and "不选1" are conversations.
_ORDINAL = re.compile(r"(?:选\s*)?[\[(（]?\s*(\d{1,6})\s*[\])）]?\s*[.。、)]?")


def exact_pause_answer(pause, text: str):
    """Resolve the presented menu. Chat must apply permission_reply_hint first."""
    if (pause.metadata or {}).get("type") in PERMISSION_TYPES:
        try:
            choice = choice_for(pause.to_dict(), text)
            return {"offer_id": pause.offer_id, "choice_id": choice, "note": ""}
        except (ApprovalError, OfferContractError):
            return None
    try:
        offer = Offer.from_pause_payload(pause.to_dict())
    except OfferContractError:
        return None
    literal = text.strip().casefold()
    ordinal = _ORDINAL.fullmatch(literal)
    if ordinal:
        index = int(ordinal[1]) - 1
        choice = offer.choices[index] if 0 <= index < len(offer.choices) else None
    else:
        choice = next((c for c in offer.choices
                       if literal in {c.id.casefold(), c.label.strip().casefold()}), None)
    if choice is not None:
        return {"offer_id": offer.offer_id, "choice_id": choice.id, "note": ""}
    return None


def permission_reply_hint(
    pause, text: str, choice: dict | None, text_offer_id: str | None, *, language: str = "zh",
) -> str | None:
    """Keep ambiguous grants pending without spending a model turn or auto-resuming."""
    if (pause.metadata or {}).get("type") not in PERMISSION_TYPES:
        return None
    if choice is not None:
        if str(choice.get("choice_id") or "").strip() in {"approve", "approve_session"} and (
            text.strip() or str(choice.get("note") or "").strip()
        ):
            if language == "en":
                return (
                    "No permission granted. Please discuss any conditions first, "
                    "then approve separately."
                )
            return "尚未授权。附言可能改变授权条件，请先说明限制，确认后再单独授权。"
    elif _ORDINAL.fullmatch(text.strip()) or re.fullmatch(
        r"(?:选(?:择)?\s*|choose\s+)?(?:第\s*)?(?:\d+|[一二三四五])(?:\s*[项个种])?[。.]?",
        text.strip(), flags=re.I,
    ):
        if language == "en":
            return (
                "No permission granted. Please reply “allow” or “deny”. "
                "Numbers cannot grant access."
            )
        return "尚未授权。请直接回复“允许”或“拒绝”，授权不能用序号确认。"
    elif not text_offer_id:
        # Older clients can discuss the operation. Without a reference to the
        # actual question an apparent yes may belong to an earlier one.
        selection = exact_pause_answer(pause, text)
        if selection and selection["choice_id"] != "deny":
            if language == "en":
                return (
                    "No permission granted. Review the current request and confirm directly on it."
                )
            return "尚未授权。请核对当前问题后，直接在这条授权请求上确认。"
    return None


def answer_from_dialogue(state, *, child_run_id: str, offer_id: str, choice_id: str, content: str):
    """Stage a choice for the driver; this tool never resumes a loop itself."""
    dialogue = state.hook_state.get("_pause_dialogue")
    if not dialogue:
        return {"status": "error", "error": "当前没有正在讨论的待答问题。"}
    pause = dialogue["pause"]
    if child_run_id != pause.asking_run_id or offer_id != (pause.offer_id or ""):
        return {"status": "error", "error": "问题已变更，请使用当前问题的 run_id 和 offer_id。"}
    if (pause.metadata or {}).get("type") in PERMISSION_TYPES:
        selection = exact_pause_answer(pause, dialogue["text"])
        if selection is None:
            return {"status": "error", "error": "讨论不代表授权；尚未收到明确的批准或拒绝。"}
    elif choice_id:
        if choice_id not in pause.choice_ids():
            return {"status": "error", "error": "该选项不属于当前问题，没有执行。"}
        selection = {"offer_id": offer_id, "choice_id": choice_id, "note": dialogue["text"]}
    else:
        if (pause.metadata or {}).get("type") == "decision_package":
            return {
                "status": "error",
                "error": "研究决定需用当前选项的 choice_id 记账；可以继续讨论。",
            }
        if content.strip() != dialogue["text"].strip():
            return {"status": "error", "error": "自由文本回答必须保留用户原话。"}
        selection = content.strip()
    dialogue["answer"] = selection
    return {"status": "success", "note": "答复已交给现有暂停驱动器；尚未执行后续工作。"}


async def discuss_pause(state, harness, llm, pause, text: str):
    import chat

    # A discussion has no explicit approval bound to the current request.
    # Keep direct callers from sending a menu number to the model as consent.
    hint = permission_reply_hint(pause, text, choice=None, text_offer_id=None)
    if hint:
        return None, hint

    dialogue = {"pause": pause, "text": text, "answer": None}
    state.hook_state["_pause_dialogue"] = dialogue
    try:
        replies = await chat._handle_interrupt(
            state,
            harness,
            llm,
            text,
            pending_pause=pause.to_dict(),
        )
        return dialogue["answer"], "\n\n".join(replies or [])
    finally:
        state.hook_state.pop("_pause_dialogue", None)
