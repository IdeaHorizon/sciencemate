"""Unavailable frozen bytes must not remain actionable or disappear from the local audit."""

import time

import pytest

from core import learning_review as review
from core.research_learning import Notebook
from core.state import State
from core.tool_registry import execute


@pytest.mark.asyncio
async def test_changed_ledger_is_audit_only(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    state = State.new("analysis", tmp_path / "runs", project_id="project")
    book = Notebook(state)
    old = dict(kind="ledger", ref="old-body", hash="5" * 64, version=1)
    review.queue(book, [old])
    current = time.time()
    lease = review.lease(book, daily_tokens=20000, now=current)
    review.close_job(
        book,
        lease,
        "proposed",
        dict(action="test", finding="sensitive", boundary="a", check="b"),
        now=current,
    )

    def missing(*_):
        raise ValueError("ledger changed")

    monkeypatch.setattr(review, "ledger_reader", missing)
    [placeholder] = review.pending_changes(book)
    assert set(placeholder) == {"id", "at", "status"} and placeholder["id"] == lease["id"]
    assert placeholder["status"] == "source_unavailable"
    assert not review.review_snapshot(book)["pending"]
    out = await execute("research_learning", state, operation="review")
    assert out["status"] == "success" and not out["proposals"] and "sensitive" not in str(out)
