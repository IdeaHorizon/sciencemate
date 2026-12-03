"""Overwrite run-local working memory; bound automatic display, not saved content."""
from __future__ import annotations

import os
from typing import Any

# Kept for existing deployments: this is an automatic-display budget, not a
# permission to save a larger scientific working note.
_DEFAULT_CAPACITY_TOKENS = 1000
_CAPACITY_ENV = "HARNESS_WHITEBOARD_MAX_TOKENS"


def capacity_tokens() -> int:
    """Finite automatic-display budget; old environment settings remain usable."""
    try:
        value = int(os.environ.get(_CAPACITY_ENV, ""))
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    return _DEFAULT_CAPACITY_TOKENS


def measure(text: str) -> int:
    from core.summarizer import estimate_text_tokens
    return estimate_text_tokens(text or "")


def write(state: Any, content: str, *, turn: int = 0) -> dict:
    """Save the entire replacement. Empty content clears the board."""
    text = (content or "").strip()
    size, limit = measure(text), capacity_tokens()
    previous = getattr(state, "scratchpad", "") or ""
    state.scratchpad = text
    state.scratchpad_revision = int(getattr(state, "scratchpad_revision", 0) or 0) + 1
    state.scratchpad_revised_turn = int(turn or 0)
    try:
        state.append_transcript("whiteboard_revised", turn=turn,
            revision=state.scratchpad_revision, tokens=size,
            automatic_display_budget=limit, unchanged=(text == previous))
    except Exception:
        pass
    return {"status": "success", "board": text, "tokens_used": size,
            "capacity_tokens": limit, "tokens_remaining": max(0, limit - size),
            "automatic_display_truncated": size > limit,
            "revision": state.scratchpad_revision, "unchanged": text == previous,
            "note": "完整白板已保存；较长内容自动重现为有界预览，原write_scratchpad工具结果保留全文。"}


def _prefix(text: str, budget: int) -> str:
    """A request view only; never alter the board or its canonical tool result."""
    lo, hi, best = 0, len(text), ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid]
        if measure(candidate) <= budget:
            best, lo = candidate, mid + 1
        else:
            hi = mid - 1
    return best


def render(state: Any, *, turn: int = 0) -> str | None:
    board = getattr(state, "scratchpad", "") or ""
    if not board.strip():
        return None
    limit, size = capacity_tokens(), measure(board)
    revised_turn = int(getattr(state, "scratchpad_revised_turn", 0) or 0)
    header = ["📝 **你的白板**（下一次write_scratchpad整块覆盖）"]
    if revised_turn:
        age = f"（已 {turn - revised_turn} 轮没动过）" if turn > revised_turn else ""
        header.append(f"上次改写：turn {revised_turn}{age}")
    if size > limit:
        header.append(f"全文 {size} tokens，以下仅自动预览。全文仍在原write_scratchpad工具结果，可用read_tool_result按范围取回；无需重写。")
        shown = _prefix(board, max(1, limit - measure("\n".join(header)) - 30))
        return "\n".join(header) + "\n\n" + shown + "\n[白板预览截断；保存的正文未截断]"
    return "\n".join(header) + f"\n占用 {size}/{limit} tokens\n\n" + board.strip()


def signature(state: Any) -> int:
    return int(getattr(state, "scratchpad_revision", 0) or 0)
