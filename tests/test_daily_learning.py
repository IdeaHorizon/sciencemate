"""Ordinary research_state writes, fresh host reads, and transfer of exact measurements."""

import json

import pytest

from core.research_learning import Notebook
from core.state import State
from tests.test_scientific_questions import measured, submit


def project(tmp_path, name):
    state = State.new("analysis", tmp_path / "runs", project_id=name, session_id="paper")
    work = state.project_root / "workspace"
    (work / ".research").mkdir()
    (work / ".research/workspace.json").write_text(
        json.dumps(dict(version=1, workspace_id=name + "-paper", project_id=name))
    )
    state.project_worktree = work
    state.workspace_records_dir = work / "plan"
    state.workspace_records_dir.mkdir()
    return state


def comparison(state):
    (state.workspace_records_dir / "counts.csv").write_text(
        "subject,arm,score\n1,treatment,1\n1,control,2\n2,treatment,2\n2,control,3\n"
    )
    row = measured()
    row.update(
        proposition="paired_mean_difference(score,arm,treatment,control,subject) < 0",
        scope_dimensions={"month": 6, "population": "trial"},
    )
    row["observations"][0].update(
        metric="score",
        unit="points",
        n_used=2,
        contrast="treatment minus control",
        locator="whole file",
        count_unit="pairs",
        relation="supports",
        estimate=-1,
        calculation=dict(
            kind="paired_mean_difference",
            arm_column="arm",
            left="treatment",
            right="control",
            pair_column="subject",
            comparison="<",
            threshold=0,
        ),
    )
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["csv", "identity", "revoke", "revision"])
async def test_no_stale_cross_project_use(tmp_path, change):
    src, dst = project(tmp_path, "donor"), project(tmp_path, "recipient")
    a, b = Notebook(src), Notebook(dst)
    row = comparison(src)
    await submit(src, [row])
    topic, cond = row["proposition"], row["scope_dimensions"]
    assert a.topics() == [dict(topic=topic, conditions=cond)]
    assert not b.topics()
    with a.transaction() as db:
        (head,) = db.execute("SELECT * FROM versions WHERE scope=?", (a.scope,))
    assert a.require_current(topic, cond, head["digest"])["eligible"]
    args = dict(actor="user", expected_digest=head["digest"], authorize=lambda *args: True)
    a.share(b, topic, head["lineage"], **args)
    await submit(src, [row])
    assert b.require_current(topic, cond, head["digest"])["eligible"]
    assert "donor" not in json.dumps(b.retrieve(topic, cond))
    for other in [{}, {**cond, "month": "6"}, {**cond, "site": "other"}]:
        assert not b.retrieve(topic, other)["records"]
    if change == "csv":
        (src.workspace_records_dir / "counts.csv").write_text("changed\n")
    elif change == "identity":
        (src.project_worktree / ".research/workspace.json").unlink()
    elif change == "revoke":
        a.share(b, topic, head["lineage"], **args, revoke=True)
    else:
        row.update(limitations=["Updated limitations"])
        await submit(src, [row])
        assert a.retrieve(topic, cond)["records"][0]["revision"] == 2
    assert not b.topics()
    with pytest.raises(PermissionError):
        b.require_current(topic, cond, head["digest"])


def test_legacy_leads_and_slices(tmp_path):
    b = Notebook(project(tmp_path, "ordinary"))
    args = dict(direction="supports", source="claim_fake#hash", finding="text")
    for i in range(4):
        b.revise("daily", str(i), expected=0, conditions={"month": "June"}, **args)
    entry = b.revise("daily", "0", expected=1, conditions={"month": "July"}, **args)
    assert entry["lineage"].startswith("slice:")
    for month in ["June", "July"]:
        view = b.retrieve("daily", {"month": month})
        assert view["independent"] == 1
        assert view["records"][0]["use"] == "review_only"
        assert not view["records"][0]["eligible"]
    assert not b.retrieve("daily", {"month": "June", "age": "12"})["records"]


@pytest.mark.asyncio
@pytest.mark.parametrize("comparative", [False, True])
async def test_bound_study_tool(tmp_path, comparative):
    from core import autonomous_learning as learn
    from core.checked_experiment import Comparison, Study
    from core.daily_learning import orientation
    from core.study_runtime import bind
    from shared.tools.library.research_learning import research_learning as tool

    state = project(tmp_path, "field")
    calls = []

    async def measure(choice):
        assert Notebook(state).recent("decision")
        calls.append(choice)
        return 12

    async def control():
        return 10

    def compare(choice, actual, expected):
        if comparative:
            return Comparison(actual, expected, "MAE", "last")
        return actual == expected

    spec = Study(
        "cohort", "forecast", {"horizon": "2"}, {"lag": ["1", "2"]}, "raw", "v1", ["analysis"]
    )
    assert (await tool(state, "measure", choice={"lag": "1"}))["status"] == "error"
    bind(
        state,
        spec,
        key="first",
        measure=measure,
        reference=control,
        compare=compare,
        comparative=comparative,
    )
    assert "protocol" in orientation(state)
    assert (await tool(state, "protocol"))["protocol"]["remaining"] == 1
    assert (await tool(state, "measure", choice={"lag": "4"}))["status"] == "error"
    for _ in range(2):
        result = await tool(state, "measure", choice={"lag": "1"})
        assert result["status"] == "success"
    assert len(calls) == 1
    assert (await tool(state, "measure", choice={"lag": "2"}))["status"] == "error"
    if comparative:
        assert learn.current(state)["comparisons"][0]["worse"] == 1
        assert Notebook(state).stats()["failed"] == 0
    else:
        assert Notebook(state).stats()["failed"] == 1
    learn.revoke(state)
    assert (await tool(state, "protocol"))["status"] == "error"
    assert (await tool(state, "measure", choice={"lag": "1"}))["status"] == "error"


@pytest.mark.asyncio
async def test_destination_grant_purpose_expiration_and_mid_run_revocation(tmp_path):
    import time

    from core.checked_experiment import Study
    from core.study_runtime import bind, execute

    src, dst = project(tmp_path, "alice"), project(tmp_path, "bob")
    dst.actor_id = "bob"
    a, b = Notebook(src), Notebook(dst)
    await submit(src, [comparison(src)])
    (saved,) = a.inventory()
    topic, cond = saved["topic"], json.loads(saved["conditions"])

    def grant(**params):
        a.share(
            b,
            topic,
            saved["lineage"],
            actor="alice",
            authorize=lambda *x: True,
            expected_digest=saved["digest"],
            **params,
        )

    grant(purpose="review")
    assert not b.retrieve(topic, cond)["records"][0]["eligible"]
    with pytest.raises(ValueError):
        grant(expires=time.time() - 1)
    grant(expires=time.time() + 100)
    old = b.require_current(topic, cond, saved["digest"])
    dst.actor_id = "eve"
    with pytest.raises(PermissionError):
        b.topics()
    assert not Notebook(dst).topics()
    dst.actor_id = "bob"
    with b.transaction(write=True) as db:
        db.execute("UPDATE grant_terms SET expires=1")
    assert not b.topics()
    grant()
    with pytest.raises(PermissionError):
        b.require_current(topic, cond, saved["digest"], grant=old["grant"])
    active = b.require_current(topic, cond, saved["digest"])
    evidence = dict(topic=topic, conditions=cond, digest=active["digest"], grant=active["grant"])
    spec = Study(
        "cohort", "calibration", {"asset": "v1"}, {"lag": ["2"]}, "original", "v1", ["analysis"]
    )

    async def measure(choice):
        grant(revoke=True)
        return 1

    async def control():
        pytest.fail("a revoked grant reached the reference")

    bind(dst, spec, key="trial", measure=measure, reference=control, compare=lambda *x: True)
    with pytest.raises(PermissionError):
        await execute(dst, {"lag": "2"}, evidence=evidence)
    with pytest.raises(ValueError, match="immutable"):
        await execute(dst, {"lag": "2"})
    assert b.stats()["outcomes"] == 0
    assert b.stats()["decisions"] == 1


@pytest.mark.asyncio
async def test_host_resume_cannot_reopen_a_frozen_forecast(tmp_path):
    from core.checked_experiment import Study
    from core.study_runtime import bind, describe, execute

    state = project(tmp_path, "frozen")
    calls = []

    async def measure(choice):
        calls.append(choice)
        return 2

    async def control():
        return 2

    spec = Study(
        "cohort",
        "calibration",
        {"asset": "v1"},
        {"lag": ["1", "2"]},
        "original",
        "v1",
        ["analysis"],
    )

    def install():
        bind(
            state,
            spec,
            key="trial",
            measure=measure,
            reference=control,
            compare=lambda *x: True,
            attempts=2,
        )

    install()
    answer = await execute(state, {"lag": "2"})
    del state._checked_run
    install()
    assert describe(state)["remaining"] == 0
    assert (await execute(state, {"lag": "2"})) == dict(answer, repeated=True)
    with pytest.raises(ValueError, match="closed"):
        await execute(state, {"lag": "1"})
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_execute_node_freeze_grade_review_and_transfer(tmp_path, monkeypatch):
    import asyncio

    from core import autonomous_learning as learn
    from core import learning_review
    from core.bootstrap import bootstrap
    from core.checked_experiment import Study
    from core.executor import execute_node
    from core.harness import NodeHarness
    from core.llm import LLMResponse
    from tests.test_autonomous_learning import Curator

    bootstrap()
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "25000")
    curator = Curator()
    runs = []

    async def control():
        return len(runs)

    async def measure(choice):
        return len(runs)

    class Model:
        used = False

        def spawn_silent(self):
            return curator

        async def chat(self, messages, **kwargs):
            if not self.used:
                self.used = True
                assert "Host-bound study" in "\\n".join(str(m.content) for m in messages)
                args = dict(operation="measure", choice={"lag": "1"})
                return LLMResponse(
                    content="",
                    finish_reason="tool_calls",
                    usage={},
                    tool_calls=[
                        {
                            "id": "trial",
                            "type": "function",
                            "function": dict(name="research_learning", arguments=json.dumps(args)),
                        }
                    ],
                )
            return LLMResponse(content='{"lag":"1"}', finish_reason="stop", usage={}, tool_calls=[])

    for i in range(3):
        pid = f"station{i}"
        adapter = dict(
            study=Study(
                "experiment",
                "method",
                {"grid": "daily"},
                {"lag": ["1", "2"]},
                pid,
                "control",
                ["experiment"],
            ),
            key="test",
            measure=measure,
            reference=control,
            compare=lambda choice, x, y: x == y,
        )
        h = NodeHarness(node_type="experiment", tools=["research_learning"], max_turns=4)
        await execute_node(
            "experiment",
            harness_override=h,
            project_id=pid,
            state_dir=tmp_path / "runs",
            node_inputs={"task": "calibrate"},
            checked_study=adapter,
            llm=Model(),
            on_state_ready=runs.append,
        )
        await asyncio.gather(*learning_review._ACTIVE)
        assert Notebook(runs[-1]).stats()["passed"] == 1
        assert curator.calls == i + 1
        if i:
            assert learn.current(runs[-1])["active"] == {"lag": "1"}


@pytest.mark.asyncio
async def test_equivalent_count_labels_do_not_hide_conflicts(tmp_path):
    donor = project(tmp_path, "opposite")
    receiver = project(tmp_path, "positive")
    subject = comparison(receiver)
    await submit(receiver, [subject])
    row = comparison(donor)
    (donor.workspace_records_dir / "counts.csv").write_text(
        "subject,arm,score\n1,treatment,4\n1,control,2\n2,treatment,3\n2,control,3\n"
    )
    row.update(status="refuted")
    row["observations"][0].update(relation="challenges", estimate=1, count_unit="distinct pairs")
    await submit(donor, [row])
    a, b = Notebook(donor), Notebook(receiver)
    (saved,) = a.inventory()
    a.share(
        b,
        saved["topic"],
        saved["lineage"],
        actor="user",
        expected_digest=saved["digest"],
        authorize=lambda *x: True,
    )
    found = b.retrieve(saved["topic"], row["scope_dimensions"])
    assert found["status"] == "conflict"
    assert len(found["records"]) == 2
    assert all(not item["eligible"] for item in found["records"])


@pytest.mark.asyncio
async def test_loss_panel_one_decision_excludes_self_and_rolls_back_bad_alternatives(tmp_path):
    from core.autonomous_learning import current
    from core.checked_experiment import LossPanel, Study
    from core.study_runtime import bind, execute

    state = project(tmp_path, "weather")
    scores = {"recent": 1.0, "other": 0.9}

    async def measure(choice):
        return scores[choice["method"]]

    async def reference():
        return scores.copy()

    def compare(choice, observed, truth):
        assert observed == truth[choice["method"]]
        return LossPanel(truth, "MAE", "C", 0.01)

    spec = Study(
        "climate",
        "daily",
        {"lag": "3"},
        {"method": ["recent", "other", "weekly"]},
        "day-grid",
        "calendar",
        ["analysis"],
    )
    bind(
        state,
        spec,
        key="trial",
        measure=measure,
        reference=reference,
        compare=compare,
        comparative=True,
    )
    with pytest.raises(ValueError, match="complete"):
        await execute(state, {"method": "recent"})
    scores["weekly"] = "missing"
    with pytest.raises(ValueError, match="finite"):
        await execute(state, {"method": "recent"})
    book = Notebook(state)
    assert not book.recent("method_comparison")
    scores["weekly"] = 1.3
    answer = await execute(state, {"method": "recent"})
    assert answer["measurement"] == 1.0 and answer["passed"] is None
    rows = current(state)["comparisons"]
    assert {(r["baseline"], r["better"], r["worse"]) for r in rows} == {
        ("weekly", 1, 0),
        ("other", 0, 1),
    }
    assert book.stats()["outcomes"] == book.stats()["decisions"] == 1
    assert not current(state)["active"]
