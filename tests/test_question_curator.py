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


def _jobs(state):
    view = Notebook(state, read_only=True)
    if not view.path.exists():
        return []
    with view.transaction() as db:
        return [
            dict(r)
            for r in db.execute(
                "SELECT * FROM jobs WHERE status NOT IN ('projecting','archived') ORDER BY stamp"
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", ["before_capture", "before_kick", "queue_rejected"])
async def test_projection_reconciles_across_restart_exactly_once(study, monkeypatch, crash):
    from core import daily_learning
    from core.science_graph import Graph
    from shared.tools.library.kb import project_research_state_to_kb
    from tests.test_scientific_questions import latest

    model = Reader()
    if crash == "before_capture":
        with monkeypatch.context() as patch:

            def offline(*_):
                raise RuntimeError("process lost")

            patch.setattr(daily_learning, "capture_projection", offline)
            with pytest.raises(RuntimeError, match="process lost"):
                await submit(study, [measured()])
    else:
        projection = await submit(study, [measured()])
        if crash == "queue_rejected":
            with monkeypatch.context() as patch:

                def offline(*a, **kw):
                    raise RuntimeError("process lost")

                patch.setattr(review, "queue", offline)
                review.kick(study, model, {"kb_claim_projection": projection})
    assert not _jobs(study)
    restarted = State.new(
        "analysis", study.root.parent, project_id=study.project_id, session_id=study.session_id
    )
    restarted.project_worktree = study.project_worktree
    restarted.workspace_records_dir = study.workspace_records_dir
    summary = None
    if crash != "before_capture":
        replay = await project_research_state_to_kb(restarted, latest(restarted))
        assert replay[0]["changed"] is False
        summary = {"kb_claim_projection": replay}

    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "0")
    review.kick(restarted, model, summary)
    [pending] = _jobs(study)
    assert pending["status"] == "ready" and not model.views
    [pin] = json.loads(pending["payload"])
    assert pin["science"]["ref"] == Graph(study).projected(pin["ref"])["id"]
    assert "proposition" not in pending["payload"]

    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "20000")
    for _ in range(2):
        review.kick(restarted, model)
    await asyncio.gather(*review._ACTIVE)
    [suggestion] = review.pending_changes(Notebook(restarted))
    review.decide_change(
        restarted,
        suggestion["id"],
        expected=suggestion["approval_digest"],
        actor="owner",
        accept=False,
    )
    replay = await submit(restarted, None)
    review.kick(restarted, model, {"kb_claim_projection": replay})
    await asyncio.gather(*review._ACTIVE)
    assert len(model.views) == 1
    [finished] = _jobs(study)
    assert finished["status"] == "rejected" and finished["attempts"] == 1
    with Notebook(study).transaction() as db:
        assert db.execute("SELECT sum(spent) FROM budget").fetchone()[0] == 147


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["save", "project", "save_and_project", "read_only"])
async def test_replay_cannot_grant_retroactive_review(study, monkeypatch, when):
    from core.side_effect_contract import declare_read_only, end_read_only
    from shared.tools.library.kb import project_research_state_to_kb
    from tests.test_scientific_questions import latest

    if when == "read_only":
        declare_read_only(study, "inspect only")
    if when in {"save", "save_and_project"}:
        monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    await submit(study, [measured()], project=False)
    if when == "read_only":
        end_read_only(study, reason="inspection done")
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0" if "project" in when else "1")
    await project_research_state_to_kb(study, latest(study))
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    replay = await submit(study, None)
    study.mark_frozen("research_state__research_state")
    model = Reader()
    review.kick(study, model, dict(kb_claim_projection=replay, artifacts=study.list_artifacts()))
    await asyncio.gather(*review._ACTIVE)
    assert not _jobs(study) and not model.views
    await submit(study, [dict(measured(), status="refuted")])
    review.kick(study, model)
    await asyncio.gather(*review._ACTIVE)
    assert [v["status"] for v in model.views] == ["refuted"]


@pytest.mark.asyncio
async def test_delayed_projection_cannot_enqueue_an_unprojected_head(study, monkeypatch):
    from core.side_effect_contract import declare_read_only, end_read_only
    from shared.tools.library.kb import project_research_state_to_kb
    from tests.test_scientific_questions import latest

    model = Reader()
    first = await submit(study, [measured()])
    old = latest(study)
    await submit(study, [dict(measured(), status="refuted")], project=False)
    review.kick(study, model, dict(kb_claim_projection=first))
    await asyncio.gather(*review._ACTIVE)
    assert not _jobs(study) and not model.views
    await project_research_state_to_kb(study, latest(study))
    declare_read_only(study, "inspection only")
    review.kick(study, model)
    end_read_only(study, reason="inspection finished")
    study.actor_id = "another"
    review.kick(study, model)
    await asyncio.gather(*review._ACTIVE)
    assert not _jobs(study)
    study.actor_id = None
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "0")
    review.kick(study, model)
    [current] = _jobs(study)
    with Notebook(study, read_only=True).transaction() as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE status='archived'").fetchone()[0] == 1
    stale = await project_research_state_to_kb(study, old)
    assert stale[0]["reason"] == "newer_judgment"
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "20000")
    study.actor_id = "another"
    review.kick(study, model, dict(kb_claim_projection=stale))
    await asyncio.gather(*review._ACTIVE)
    assert _jobs(study) == [current]
    study.actor_id = None
    review.kick(study, model, dict(kb_claim_projection=first))
    await asyncio.gather(*review._ACTIVE)
    assert [v["status"] for v in model.views] == ["refuted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_executor_recovers_unprojected_ledger_on_next_authorized_analysis(
    study, monkeypatch, enabled
):
    from core.agent_loop import LoopResult
    from core.executor import finalize_run
    from core.harness import NodeHarness
    from core.side_effect_contract import declare_read_only, end_read_only

    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1" if enabled else "0")
    await submit(study, [measured()], project=False)
    assert not study.list_kb("claims")
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    restarted = State.new(
        "analysis", study.root.parent, project_id=study.project_id, session_id="other"
    )
    restarted.project_worktree = study.project_worktree
    restarted.workspace_records_dir = study.workspace_records_dir
    assert not review.interrupted_projection(restarted)
    restarted.session_id = study.session_id
    restarted.actor_id = "other"
    assert not review.interrupted_projection(restarted)
    restarted.actor_id = None
    declare_read_only(restarted, "read only")
    assert not review.interrupted_projection(restarted)
    end_read_only(restarted, reason="inspection finished")
    assert review.interrupted_projection(restarted)
    harness = NodeHarness(node_type="analysis")
    model = Reader()
    result = await finalize_run(restarted, harness, LoopResult("recovered", 1), model)
    await asyncio.gather(*review._ACTIVE)
    assert result["kb_claim_projection"] is None
    assert "research_state" not in result["produced_artifact_types"]
    [claim] = study.list_kb("claims")
    assert claim["research_judgment"]["version"] == 1
    assert not review.interrupted_projection(restarted)
    assert len(model.views) == int(enabled)


@pytest.mark.asyncio
async def test_projection_work_is_bounded_and_rotates_past_uncommitted_heads(study, monkeypatch):
    from core import research_state_reader
    from shared.tools.library import kb
    from tests.test_scientific_questions import latest

    await submit(study, [measured()], project=False)
    meta = latest(study)["metadata"]
    pending = research_state_reader.judgment_from_row(1, {}, measured())
    book = Notebook(study)
    for i in range(4):
        review.prepare_question(study, meta, f"uncommitted_{i}", pending)
    await kb.project_research_state_to_kb(study, latest(study))
    monkeypatch.setattr(review, "_QUEUE_LIMIT", 2)
    calls = []
    questions = review._questions

    def observe_batch(*args, tickets, **kwargs):
        calls.append(len(tickets))
        yield from questions(*args, tickets=tickets, **kwargs)

    monkeypatch.setattr(review, "_questions", observe_batch)
    assert sum(review.queue_questions(study, book) for _ in range(3)) == 1
    assert calls == [2, 2, 2]
    with book.transaction(write=True) as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE status='projecting'").fetchone()[0] == 4
        db.execute("UPDATE jobs SET stamp=0 WHERE status='projecting'")
    for _ in range(3):
        review.queue_questions(study, book)
    with book.transaction() as db:
        assert not db.execute("SELECT 1 FROM jobs WHERE status='projecting'").fetchone()
        assert db.execute("SELECT count(*) FROM jobs WHERE status='archived'").fetchone()[0] == 4
        assert not db.execute("SELECT 1 FROM budget").fetchone()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["science", "observation", "source"])
async def test_deterministic_replay_waits_for_all_receipts_when_model_disabled(
    study, monkeypatch, failure
):
    from core import daily_learning, knowledge_retrieval, science_projection
    from core.science_graph import Graph
    from shared.tools.library.kb import project_research_state_to_kb
    from tests.test_daily_learning import comparison

    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    row = comparison(study)
    module, name = {
        "science": (science_projection, "project"),
        "observation": (daily_learning, "_capture"),
        "source": (knowledge_retrieval, "read_scope"),
    }[failure]

    def offline(*args, **kwargs):
        raise OSError("index unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(module, name, offline)
        [result] = await submit(study, [row])
    assert result["projection_deferred"] == [failure]
    assert result["changed"] is True
    head = review.interrupted_projection(study)
    assert head and not _jobs(study)
    [recovered] = await project_research_state_to_kb(study, head)
    assert recovered["changed"] is False and "projection_deferred" not in recovered
    assert not review.interrupted_projection(study)
    assert Graph(study).projected(result["claim_id"])
    book = Notebook(study)
    assert book.topics() == [dict(topic=row["proposition"], conditions=row["scope_dimensions"])]
    with book.transaction() as db:
        assert db.execute("SELECT count(*) FROM versions").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM jobs").fetchone()
        assert not db.execute("SELECT 1 FROM budget").fetchone()
