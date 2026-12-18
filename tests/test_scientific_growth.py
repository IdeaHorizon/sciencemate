"""Cohort learning through the same host, ledger, queue and Skill APIs."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
from types import SimpleNamespace

import pytest

from core import autonomous_learning as learn
from core import learning_review as review
from core.checked_experiment import Comparison, Study
from core.research_learning import Notebook, digest
from tests import test_autonomous_learning, test_question_curator
from tests.test_autonomous_learning import (
    BAD,
    GOOD,
    TASK,
    Curator,
    freeze,
    grade,
)
from tests.test_learning_review import Model

workspace = test_autonomous_learning.workspace
study = test_question_curator.study


def relative(s, decision="d1", *, loss=12, baseline=10, **kw):
    freeze(s, decision)
    return learn.submit_comparison(
        s,
        decision_id=decision,
        choice=GOOD,
        loss=loss,
        baseline_loss=baseline,
        output=digest([s.project_id, decision, loss, baseline]),
        **kw,
    )


@pytest.mark.asyncio
async def test_same_decision_hard_and_comparison_never_veto_each_other(workspace):
    a, b, c = map(workspace, "ABC")
    assert relative(a)["direction"] == "worse"
    assert Notebook(a).stats()["outcomes"] == 1
    assert not Notebook(a).unresolved()
    assert not learn.current(c)["records"]
    await grade(a)
    hard = await grade(b)
    assert relative(b, loss=8)["direction"] == "better"
    assert Notebook(a).stats()["passed"] == Notebook(a).stats()["outcomes"] == 1
    assert learn.current(c)["active"] == GOOD
    assert learn.current(c)["blocked"] == 0
    assert learn.methods(c, "analysis")
    (row,) = learn.comparisons(c)["records"]
    assert row["independent"] == row["observed"] == row["n"] == 2
    assert row["mean_delta"] == 0 and row["worse"] == row["better"] == 1
    assert "relative_only" in learn.briefing(c)
    assert "Private research details" not in str(learn.comparisons(c))
    assert "baseline_loss" not in str(learn.current(c))
    for other in (
        workspace("D", actor="other"),
        workspace("E", tenant="other"),
        workspace("F", node="writing"),
        workspace("G", checker="v2"),
        workspace("H", cohort="else"),
        workspace("I", bind=False),
    ):
        assert learn.comparisons(other)["records"] == []
    learn.revoke(b, receipt=hard["receipt"])
    assert not learn.current(c)["active"] and Notebook(b).unresolved()
    assert learn.comparisons(c)["records"][0]["n"] == 2
    learn.revoke(b)
    assert learn.comparisons(c)["records"][0]["n"] == 1


def test_relative_ambiguity_and_receipt_updates(workspace):
    a, b = map(workspace, "AB")
    first = relative(a, uncertainty=2)
    assert first["direction"] == "indeterminate"
    assert not relative(a, uncertainty=2)["changed"]
    assert not learn.methods(b, "analysis")
    with pytest.raises(ValueError, match="stale"):
        relative(a, loss=7)
    update = relative(a, loss=7, supersedes=first["receipt"], reason="verified reference")
    with pytest.raises(ValueError, match="stale"):
        relative(a, loss=3, supersedes=first["receipt"], reason="stale")
    relative(a, "unknown", loss=None)
    row = learn.comparisons(b)["records"][0]
    assert row["mean_delta"] == -3 and row["unknown"] == 1 and row["n"] == 2
    assert row["better"] == 1 and row["worse"] == 0
    assert "verified reference" not in str(row)
    learn.revoke(a, receipt=update["receipt"])
    assert learn.comparisons(b)["records"][0]["mean_delta"] is None
    assert [r["id"] for r in Notebook(a).unresolved()] == ["d1"]
    assert len(Notebook(a).recent("method_comparison")) == 3
    with pytest.raises(ValueError, match="stale"):
        relative(a)


@pytest.mark.parametrize(
    "kw",
    [
        dict(loss=False),
        dict(baseline=float("inf")),
        dict(loss=float("nan")),
        dict(metric="bad\nmetric"),
        dict(uncertainty=-1),
        dict(uncertainty=None),
    ],
)
def test_bad_relative_measurement(workspace, kw):
    s = workspace("A")
    with pytest.raises(ValueError):
        relative(s, **kw)
    assert not learn.comparisons(s)["records"]
    assert Notebook(s).unresolved()


@pytest.mark.asyncio
async def test_review_comparison_has_no_source_values_or_privileges(workspace):
    a, b = map(workspace, "AB")

    class Observe:
        def spawn_silent(self):
            return self

        async def chat(self, messages, **kw):
            payload = json.loads(json.loads(messages[1].content)[0])
            assert payload["relative_performance"] == "worse"
            assert "loss" not in payload and "output" not in payload and "tools" not in kw
            return SimpleNamespace(content=json.dumps(Model.response), usage={"total_tokens": 42})

    q = relative(a, queue_review=True)
    assert q["review"]["status"] == "ready"
    assert not await review.drain(workspace("A", actor="other"), Observe(), daily_tokens=20000)
    assert (await review.drain(a, Observe(), daily_tokens=20000))[0]["status"] == "proposed"
    (change,) = review.pending_changes(Notebook(a))
    learn.revoke(a, receipt=q["receipt"])
    with pytest.raises(ValueError):
        review.decide_change(
            a, change["id"], expected=change["approval_digest"], actor="owner", accept=True
        )
    assert not learn.comparisons(b)["records"]


@pytest.mark.asyncio
async def test_correction_cas_stale_replay_and_effective_stats(workspace):
    a, b, c = map(workspace, "ABC")
    await grade(a)
    failed = await grade(b, passed=False, budget=0)
    assert learn.current(c)["counterexamples"] == [GOOD]
    assert Notebook(b).stats()["failed"] == 1

    def correction(_):
        try:
            return learn.correct(
                b,
                receipt=failed["receipt"],
                passed=True,
                output=digest("validated"),
                reason="unit conversion corrected",
            )
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        replacements = [r for r in pool.map(correction, range(8)) if r]
    assert len(replacements) == 1
    assert not learn.current(c)["active"]
    assert len(await review.drain(b, Curator(), daily_tokens=30000)) == 1
    assert learn.current(c)["active"] == GOOD
    assert "unit conversion" not in str(learn.current(c))
    assert Notebook(b).stats()["failed"] == 0 and Notebook(b).stats()["passed"] == 1
    assert len(Notebook(b).recent("procedure_check")) == 2
    assert Notebook(b).recent("outcome")[0]["body"]["passed"] is False
    rollback = learn.correct(
        b,
        receipt=replacements[0]["receipt"],
        passed=False,
        output=digest(["B", "d1"]),
        reason="recomputed",
    )
    assert rollback["receipt"] != failed["receipt"] and not learn.current(c)["active"]
    assert Notebook(b).stats()["failed"] == 1
    learn.revoke(b, receipt=rollback["receipt"])
    assert Notebook(b).stats()["outcomes"] == 0 and Notebook(b).unresolved()
    assert len(Notebook(b).recent("method_correction")) == 2


@pytest.mark.asyncio
async def test_one_logical_project_in_two_worktrees_cannot_self_promote(workspace, tmp_path):
    for index in range(2):
        s = workspace("A", bind=False)
        root = tmp_path / f"branch-{index}"
        (root / ".research").mkdir(parents=True)
        (root / ".research/workspace.json").write_text(
            json.dumps({"version": 1, "workspace_id": str(index), "project_id": "A"})
        )
        s.project_worktree = root
        learn.register(s, **TASK, lineage=f"independent-source-{index}")
        await grade(s, out=digest(index))
    t = workspace("T")
    assert learn.current(t)["independent"] == 1
    assert not learn.methods(t, "analysis")


@pytest.mark.asyncio
async def test_all_overlap_orders_have_two_independent_supports(workspace):
    for k, order in enumerate(permutations([("A", "1"), ("A", "2"), ("B", "1")])):
        for idx, (lineage, output) in enumerate(order):
            s = workspace(f"p{k}-{idx}", cohort=str(k), lineage=lineage)
            await grade(s, out=digest(output))
        assert learn.current(s)["independent"] == 2 and learn.current(s)["active"] == GOOD


@pytest.mark.asyncio
async def test_protocol_slots_are_explicit_and_revoked_separately(workspace):
    a, b = map(workspace, "AB")
    await grade(a)
    await grade(b)
    for s in (a, b):
        learn.register(
            s, **(TASK | dict(checker="secondary")), lineage=s.project_id, slot="special"
        )
        await grade(s, "independent", choice=BAD)
    assert learn.current(a)["active"] == BAD
    learn.select_slot(a)
    assert learn.current(a)["active"] == GOOD
    with pytest.raises(PermissionError):
        learn.select_slot(a, "wrong")
    assert learn.current(a)["active"] == GOOD
    learn.revoke(a)
    assert learn.current(b)["active"] == BAD
    learn.select_slot(b)
    assert not learn.current(b)["active"]
    learn.select_slot(a, "special")
    assert learn.current(a)["active"] == BAD


@pytest.mark.asyncio
async def test_measurement_host_relative_outcome(workspace):
    s = workspace("A", bind=False)
    study = Study(**TASK, lineage="source")

    async def check(choice):
        return [3, 4, 5]

    async def reference():
        return [2, 3, 4]

    out = await study.measure(
        s,
        decision_id="run",
        choice=GOOD,
        measure=check,
        reference=reference,
        compare=lambda c, a, b: Comparison(sum(a), sum(b), "sum", "control", unit="s"),
    )
    assert out["comparison"]["direction"] == "worse"
    assert learn.comparisons(s)["records"][0]["mean_delta"] == 3
    assert not learn.current(s)["blocked"]


@pytest.mark.asyncio
async def test_burst_survives_restart_and_token_accounting(workspace):
    s = workspace("A")
    for i in range(64):
        await grade(s, str(i), budget=0)
    s = workspace("A")
    model = Curator()
    budget = review._RESERVE + 90 * 2
    completed = await review.drain(s, model, daily_tokens=budget)
    assert len(completed) == 3
    assert not await review.drain(s, model, daily_tokens=budget)
    assert len(await review.drain(s, model, daily_tokens=100000)) == 61
    book = Notebook(s)
    with book.transaction() as db:
        assert db.execute("SELECT sum(spent) FROM budget").fetchone()[0] == 64 * 90
    assert model.calls == 64 and learn.current(s)["reviewed"] == 64


@pytest.mark.asyncio
async def test_deferred_generic_survives_full_human_inbox(workspace):
    s = workspace("A")
    book = Notebook(s)
    for i in range(25):
        item = review.observation(book, str(i), {"x": i})
        q = review.queue(book, [item])
        if i >= 20:
            assert q["status"] == "deferred"
    assert len(await review.drain(s, Model(), daily_tokens=50000)) == 20
    await grade(s, budget=0)
    assert len(await review.drain(s, Curator(), daily_tokens=50000)) == 1
    for item in review.pending_changes(book, limit=20):
        review.decide_change(
            s, item["id"], expected=item["approval_digest"], actor="owner", accept=False
        )
    assert len(await review.drain(s, Model(), daily_tokens=50000)) == 5
    assert len(review.pending_changes(book, limit=20)) == 5


@pytest.mark.asyncio
async def test_snapshot_is_immutable_and_live_on_external_write(workspace):
    a, b, c = map(workspace, "ABC")
    await grade(a)
    await grade(b)
    v = learn.current(c)
    v["records"][0]["choice"]["axis"] = "forged"
    assert learn.current(c)["active"] == GOOD
    await asyncio.to_thread(learn.revoke, a)
    assert not learn.current(c)["active"]


@pytest.mark.asyncio
async def test_accepted_guidance_is_local_live_and_never_evidence(workspace):
    s = workspace("A")
    first = relative(s, queue_review=True)
    await review.drain(s, Model(), daily_tokens=20000)
    book = Notebook(s)
    (change,) = review.pending_changes(book)
    review.decide_change(
        s, change["id"], expected=change["approval_digest"], actor="owner", accept=True
    )
    assert not review.pending_changes(book)
    (hint,) = review.review_guidance(book)
    assert hint["review"] == "accepted" and not hint["eligible"]
    assert hint["check"] == Model.response["check"]
    assert "review_only" == hint["use"]
    assert "operation='review'" in learn.briefing(s)
    assert Model.response["finding"] not in learn.briefing(s)
    assert not review.review_guidance(Notebook(workspace("B")))
    assert not review.review_guidance(Notebook(workspace("A", actor="other")))
    learn.revoke(s, receipt=first["receipt"])
    assert not review.review_guidance(book)
    assert "operation='review'" not in learn.briefing(s)


@pytest.mark.asyncio
async def test_comparison_identical_output_collapses_and_disagreement_is_withheld(workspace):
    a, b, c = map(workspace, "ABC")
    for s, val in [(a, 5), (b, 5), (c, 3)]:
        freeze(s, "c")
        learn.submit_comparison(
            s, decision_id="c", choice=GOOD, loss=val, baseline_loss=4, output=digest("shared")
        )
        row = learn.comparisons(s)["records"][0]
        if s is not c:
            assert row["observed"] == row["independent"] == 1
    assert row["mean_delta"] is None and row["disputed"] == 1
    assert row["n"] == 3 and row["independent"] == row["observed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["node", "scope", "actor", "tenant"])
async def test_measurement_never_settles_in_another_authority(workspace, changed):
    a = workspace("A")
    study = Study(**TASK, lineage="data-A")

    async def measure(choice):
        if changed == "node":
            a.node_type = "writing"
        if changed == "actor":
            a.actor_id = "someone-else"
        if changed == "tenant":
            a.tenant_id = "elsewhere"
        if changed == "scope":
            a.project_id = "switched-project"
        return 1

    async def reference():
        return 1

    with pytest.raises((ValueError, PermissionError)):
        await study.measure(
            a,
            decision_id="d",
            choice=GOOD,
            measure=measure,
            reference=reference,
            compare=lambda *args: True,
        )
    assert not learn.current(a)["records"]


@pytest.mark.asyncio
async def test_current_eligibility_uses_declared_scope_only_to_check_original_source(study):
    from tests.test_scientific_verification import comparison, project

    row = comparison()
    rid = await project(study, row)
    source = next(p for r, p in review._questions(study, {rid}))
    assert source["source_check"] == "recomputed"
    assert source["use"] == "review_only" and "scope_not_requested" in source["blockers"]
    assert "use=review_only" in source["current"]
    row["observations"][0]["estimate"] = 2
    rid = await project(study, row)
    altered = next(p for r, p in review._questions(study, {rid}))
    assert altered["source_check"] == "mismatch"
    assert (
        "REJECTED measurement" in altered["current"] and "estimate_mismatch" in altered["blockers"]
    )


@pytest.mark.asyncio
async def test_same_parameters_in_separate_slots_do_not_share_applications(workspace):
    a, b = map(workspace, "AB")
    for state in (a, b):
        await grade(state)
    (first,) = learn.methods(a, "analysis")
    for state in (a, b):
        learn.register(state, **TASK, lineage="data-" + state.project_id, slot="second")
        with pytest.raises(PermissionError, match="different study"):
            await grade(state)
        await grade(state, "second")
    (second,) = learn.methods(a, "analysis")
    assert first.skill_id != second.skill_id
    with pytest.raises(ValueError):
        Notebook(a).use(
            "second",
            family=first.skill_id,
            revision=first.revision,
            stage="applied",
            action="frozen_citation",
            output="paper@1",
        )


@pytest.mark.asyncio
async def test_pre_upgrade_worktree_requires_host_identity_before_counting(workspace):
    from core.research_learning import encode

    a, b = map(workspace, "AB")
    await grade(a)
    await grade(b)
    book = Notebook(a)
    with book.transaction(write=True) as db:
        binding, spec = learn._bound(book, db)
        del spec["project"]
        db.execute("UPDATE method_bindings SET spec=? WHERE scope=?", (encode(spec), book.scope))
        db.execute(
            "UPDATE events SET body=? WHERE scope=? AND kind='method_binding'",
            (
                encode(
                    dict(cohort=binding["cohort"], protocol=binding["protocol"], spec=digest(spec))
                ),
                book.scope,
            ),
        )
    assert not learn.current(b)["active"]
    workspace("A")
    assert learn.current(b)["active"] == GOOD


@pytest.mark.asyncio
async def test_source_budget_idempotence_and_overflow(workspace):
    s = workspace("A")
    book = Notebook(s)
    for n in range(12):
        review.queue(book, [review.observation(book, str(n), {"n": n})])
    # This exercises concurrent kicks with independent clients using the same database.
    n = review._RESERVE + 500
    results = await asyncio.gather(*(review.drain(s, Model(), daily_tokens=n) for _ in range(6)))
    assert sum(map(len, results)) == 2
    with book.transaction() as db:
        assert db.execute("SELECT sum(spent) FROM budget").fetchone()[0] == 1000
        assert db.execute("SELECT count(*) FROM jobs WHERE status='ready'").fetchone()[0] == 10


def test_relative_scope_requires_frozen_choice_and_authorized_node(workspace):
    a = workspace("A")
    freeze(a, "x")
    with pytest.raises(ValueError, match="frozen"):
        learn.submit_comparison(
            a, decision_id="x", choice=BAD, loss=0, baseline_loss=1, output=digest("wrong")
        )
    a.node_type = "writing"
    with pytest.raises(PermissionError):
        learn.submit_comparison(
            a, decision_id="x", choice=GOOD, loss=0, baseline_loss=1, output=digest("wrong")
        )
    assert not learn.comparisons(a)["records"]


@pytest.mark.asyncio
async def test_multiple_receipts_shared_read_snapshot_and_committed_retraction(workspace):
    a, b = map(workspace, "AB")
    await grade(a)
    await grade(b)
    book = Notebook(a)
    with learn.read_snapshot(book) as db:
        assert learn.current(a, db=db, book=book)["active"] == GOOD
        assert learn.current(a)["active"] == GOOD
    learn.revoke(b)
    assert learn.current(a)["active"] is None
    assert not learn.methods(a, "analysis")


@pytest.mark.asyncio
async def test_one_inactive_slot_cannot_starve_the_other(workspace):
    s = workspace("source")
    for i in range(21):
        await grade(s, str(i), budget=0)
    learn.register(s, **TASK, lineage="source", slot="new")
    assert (await grade(s, "other"))["status"] == "checked"
    assert learn.current(s)["reviewed"] == 1
    learn.select_slot(s)
    assert len(await review.drain(s, Curator(), daily_tokens=30000)) == 21


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "finish", "result", "reason"),
    [
        ('{"action":"test",', "length", "ready", "output_truncated"),
        ('{"action":"test",', "stop", "blocked", "invalid_json"),
        (
            '{"action":"patch","finding":"x","check":"y","boundary":"z"}',
            "stop",
            "blocked",
            "ValueError",
        ),
    ],
)
async def test_review_parse_and_output_budget(workspace, text, finish, result, reason):
    class Short:
        def spawn_silent(self):
            return self

        async def chat(self, messages, **kw):
            assert messages[0].content == review._COMPARISON_PROMPT
            return SimpleNamespace(content=text, finish_reason=finish, usage={"total_tokens": 1800})

    a = workspace("A")
    relative(a, queue_review=True)
    receipt = await review.work_once(a, Short(), daily_tokens=25000)
    assert receipt["status"] == result and receipt["reason"] == reason
    assert not review.pending_changes(Notebook(a))
    assert not learn.current(a)["active"]
