"""Integration tests for projection -> independent review and stale review rejection."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from core import learning_review as review
from core.research_learning import Notebook
from core.state import State
from tests.test_scientific_questions import measured, submit


@pytest.fixture
def study(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "user-a")
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "20000")
    s = State.new("analysis", tmp_path / "runs", project_id="study", session_id="paper")
    root = tmp_path / "project"
    (root / ".research").mkdir(parents=True)
    (root / ".research/workspace.json").write_text(
        json.dumps({"version": 1, "workspace_id": "paper", "project_id": "study"})
    )
    s.project_worktree = root
    s.workspace_records_dir = root / "plan"
    s.workspace_records_dir.mkdir()
    (root / "plan/counts.csv").write_text("arm,ncoll\nalgebraic,38\nother,38\n")
    return s


class Reader:
    def __init__(self):
        self.views = []

    def spawn_silent(self):
        return self

    async def chat(self, messages, **options):
        assert "tools" not in options and self.priority == "low"
        view = json.loads(json.loads(messages[-1].content)[0])
        self.views.append(view)
        return SimpleNamespace(
            content=json.dumps(
                dict(
                    action="question",
                    finding="The recorded comparison has only one matched pair",
                    boundary="No population inference",
                    check="sample new constructions",
                )
            ),
            usage={"total_tokens": 147},
        )


@pytest.mark.asyncio
async def test_candidate_from_actual_projection_and_rejection_on_revision(study):
    model = Reader()
    row = measured()
    projection = await submit(study, [row])
    review.kick(study, model, {"kb_claim_projection": projection})
    await asyncio.gather(*review._ACTIVE)
    assert len(model.views) == 1
    assert model.views[0]["use"] == "review_only"
    assert "one matched pair" in model.views[0]["current"]
    book = Notebook(study)
    (pending,) = review.pending_changes(book)
    assert pending["sources"][0]["kind"] == "question"
    assert not book.topics()
    review.kick(study, model, {"kb_claim_projection": projection})
    await asyncio.gather(*review._ACTIVE)
    assert len(model.views) == 1
    row.update(status="refuted", limitations=["Specific to the matched cell."])
    update = await submit(study, [row])
    with pytest.raises(ValueError):
        review.decide_change(
            study, pending["id"], expected=pending["approval_digest"], actor="owner", accept=True
        )
    review.kick(study, model, {"kb_claim_projection": update})
    await asyncio.gather(*review._ACTIVE)
    assert len(model.views) == 2
    assert len(review.pending_changes(book)) == 1
    assert model.views[-1]["status"] == "refuted"
    # The curator sees the reported refutation but has no requested scope.
    assert model.views[-1]["use"] == "review_only"
    assert "scope_not_requested" in model.views[-1]["blockers"]
    assert not book.topics()


@pytest.mark.asyncio
async def test_revision_waiting_in_queue_never_reads_replaced_evidence(study):
    row = measured()
    projection = await submit(study, [row])
    book = Notebook(study)
    assert review.queue_questions(study, book, projection) == 1
    assert review.queue_questions(study, book, projection) == 0
    assert review.queue_questions(study, book, await submit(study, None)) == 0
    (study.workspace_records_dir / "counts.csv").write_text("changed\n")
    model = Reader()
    result = await review.work_once(study, model, daily_tokens=15000)
    assert result["status"] == "blocked" and not model.views
