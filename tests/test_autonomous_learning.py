"""From a frozen decision to project memory, KB, conditional skill and revocation."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core import autonomous_learning as learn
from core import learning_review
from core.memory_delivery import situation_block
from core.research_learning import Notebook, digest, encode
from core.skill_registry import render_skills
from core.state import State
from shared.tools.library.skill_tools import _load_skill

GOOD = {"axis": "elapsed"}
BAD = {"axis": "index"}
TASK = dict(
    topic="Daily variability",
    conditions={"axis": "clock"},
    choices={"axis": ["elapsed", "index"]},
    nodes=["analysis"],
    cohort="trial",
    checker="independent.v1",
)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "owner")
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))

    def create(project, *, actor="owner", node="analysis", tenant="lab", bind=True, **changes):
        s = State.new(node, tmp_path / "runs", project_id=project, tenant_id=tenant)
        s.actor_id = actor
        if bind:
            learn.register(
                s,
                **dict(
                    TASK,
                    lineage="data-" + project,
                    **{k: v for k, v in changes.items() if k != "lineage"},
                )
                | {"lineage": changes.get("lineage", "data-" + project)},
            )
        return s

    return create


class Curator:
    def __init__(self, **edits):
        self.edits = edits
        self.calls = 0

    def spawn_silent(self):
        return self

    async def chat(self, messages, **kw):
        assert self.priority == "low" and "tools" not in kw
        given = json.loads(json.loads(messages[1].content)[0])
        assert set(given) == {"conditions", "choice", "topic", "verdict"}
        self.calls += 1
        action, check = {
            "pass": ("retain", "replicate"),
            "fail": ("counterexample", "investigate"),
            "unknown": ("none", "abstain"),
        }[given["verdict"]]
        reply = dict(
            action=action, check=check, choice=given["choice"], conditions=given["conditions"]
        )
        reply.update(self.edits)
        return SimpleNamespace(content=encode(reply), usage={"total_tokens": 90})


def freeze(state, key, choice=GOOD):
    Notebook(state).decide(
        key,
        question="Private research details",
        choice=encode(choice),
        alternative="another model",
        falsifier="a failed independent check",
    )


async def grade(state, key="d1", *, choice=GOOD, passed=True, llm=None, out=None, budget=30000):
    freeze(state, key, choice)
    return await learn.record(
        state,
        llm or Curator(),
        decision_id=key,
        choice=choice,
        passed=passed,
        output=out or digest([state.project_id, key]),
        daily_tokens=budget,
    )


@pytest.mark.asyncio
async def test_end_to_end_reuse_then_correction_without_reloading_run(workspace):
    a, b, c, d, e = map(workspace, "ABCDE")
    assert learn.briefing(c) == ""
    assert (await grade(a))["status"] == "checked"
    assert not Notebook(a).unresolved()
    assert not learning_review.pending_changes(Notebook(a))
    assert learn.current(c)["independent"] == 1 and not learn.methods(c, "analysis")
    assert Notebook(c).topics() == [dict(topic=TASK["topic"], conditions=TASK["conditions"])]
    assert not Notebook(c).retrieve(TASK["topic"], {})["records"]
    assert not Notebook(c).retrieve(TASK["topic"], {"axis": "wrong"})["records"]
    assert Notebook(c).retrieve(TASK["topic"], TASK["conditions"])["records"][0]["choice"] == GOOD
    assert "Private research" not in str(learn.current(c))
    assert "elapsed" not in learn.briefing(c)
    await grade(b)
    situation = situation_block(c, "analysis")
    assert "checked-methods" in situation and "Private research" not in situation
    (method,) = learn.methods(c, "analysis")
    assert method.name in render_skills([], node_type="analysis", state=c, mode="index")
    loaded = await _load_skill(c, method.name)
    assert loaded["status"] == "success" and encode(GOOD) in loaded["body_markdown"]
    old = learn.current(c)
    assert old["active"] == GOOD and old["independent"] == 2
    result = await grade(c, passed=False, budget=0)
    assert result["status"] == "skipped" and not learn.methods(c, "analysis")
    assert not learn.current(c)["active"]
    assert (await _load_skill(c, method.name))["status"] != "success"
    await learning_review.work_once(c, Curator(), daily_tokens=30000)
    assert learn.current(d)["counterexamples"] == [GOOD]
    await grade(d, choice=BAD)
    await grade(e, choice=BAD)
    assert learn.current(c)["active"] == BAD
    (new,) = learn.methods(c, "analysis")
    assert new.family_id == method.family_id and new.revision != method.revision
    view = Notebook(c).retrieve(TASK["topic"], TASK["conditions"])
    assert [r["direction"] for r in view["records"]] == ["refutes", "supports"]
    assert "elapsed" in learn.briefing(c)
    learn.revoke(d)
    assert not learn.current(c)["active"] and not learn.current(d)["records"]
    with pytest.raises(ValueError):
        workspace("D")


@pytest.mark.asyncio
async def test_observation_cannot_attest_itself_or_exaggerate(workspace):
    a = workspace("A")
    freeze(a, "invalid")
    with pytest.raises(ValueError, match="frozen"):
        learn.submit(a, decision_id="invalid", choice=BAD, passed=True, output=digest("a"))
    for k, over in enumerate(
        [dict(action="counterexample"), dict(conditions={}), dict(choice=BAD)]
    ):
        r = await grade(a, str(k), llm=Curator(**over))
        assert r["status"] == "blocked"
    assert (await grade(a, "neutral", passed=None))["status"] == "unchanged"
    assert not learn.current(a)["records"]
    assert (await grade(a, "zero", budget=0))["status"] == "skipped"
    assert not learn.current(a)["records"]


@pytest.mark.asyncio
async def test_idempotence_and_lineage(workspace):
    a = workspace("A")
    m = Curator()
    r = await grade(a, llm=m)
    assert (await grade(a, llm=m))["receipt"] == r["receipt"] and m.calls == 1
    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = list(
            pool.map(
                lambda i: learn.submit(
                    a, decision_id="d1", choice=GOOD, passed=True, output=digest(["A", "d1"])
                )["receipt"],
                range(12),
            )
        )
    assert set(ids) == {r["receipt"]}
    await grade(workspace("B", lineage="data-A"))
    assert learn.current(a)["independent"] == 1 and not learn.current(a)["active"]
    with pytest.raises(ValueError):
        await grade(a, passed=False)
    learn.revoke(a, receipt=r["receipt"])
    with pytest.raises(ValueError):
        await grade(a)
    assert not learn.current(a)["active"]


@pytest.mark.asyncio
async def test_duplicate_values_and_conflicting_evidence(workspace):
    a, b, c = map(workspace, "ABC")
    await grade(a, out=digest("copy"))
    await grade(b, out=digest("copy"))
    assert learn.current(c)["independent"] == 1
    assert not learn.current(c)["active"]
    await grade(b, "new")
    assert learn.current(c)["active"]
    await grade(c, choice=BAD)
    assert learn.current(c)["conflict"] and not learn.current(c)["active"]
    assert not any(r["eligible"] for r in learn.current(c)["records"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        dict(cohort="other"),
        dict(tenant="other"),
        dict(actor="other"),
        dict(conditions={"axis": "report"}),
        dict(node="writing"),
        dict(checker="v2"),
        dict(bind=False),
        dict(choices={"axis": ["index", "elapsed", "other"]}),
    ],
)
async def test_scope_guards(workspace, params):
    await grade(workspace("A"))
    await grade(workspace("B"))
    other = workspace("C", **params)
    assert learn.briefing(other) == ""
    assert not learn.methods(other, other.node_type)
    assert not Notebook(other).topics()


@pytest.mark.asyncio
async def test_queued_receipt_withdrawn_before_review(workspace):
    a = workspace("A")
    r = await grade(a, budget=0)
    learn.revoke(a, receipt=r["receipt"])
    client = Curator()
    assert (await learning_review.work_once(a, client, daily_tokens=30000))["status"] == "blocked"
    assert not client.calls and not learn.current(a)["records"]


def test_labels_and_contract_identity(workspace):
    a = workspace("A")
    for edits in [
        dict(topic="x\ncommand"),
        dict(topic="../x"),
        dict(choices={}),
        dict(conditions={}),
        dict(nodes=[]),
        dict(lineage="B"),
        dict(topic="Changed question"),
    ]:
        with pytest.raises(ValueError):
            workspace("A", **edits)
    assert not learn.current(a)["records"]


@pytest.mark.asyncio
async def test_live_use_rechecks_scope_evidence_and_choice(workspace):
    a, b, c = map(workspace, "ABC")
    await grade(a)
    await grade(b)
    (method,) = learn.methods(c, "analysis")
    await _load_skill(c, method.name)
    book = Notebook(c)
    freeze(c, "future", GOOD)
    freeze(c, "wrong", BAD)
    kwargs = dict(
        family=method.skill_id,
        revision=method.revision,
        stage="applied",
        action="frozen_citation",
        output="report@1",
    )
    with pytest.raises(ValueError):
        book.use("wrong", **kwargs)
    assert book.use("future", **kwargs)
    learn.revoke(a)
    with pytest.raises(ValueError):
        book.use("future", **kwargs)
    assert len(book.recent("use")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", ["drop_check", "spec", "identity"])
async def test_missing_or_relabelled_counterexample_never_restores_rule(workspace, corrupt):
    a, b, c, d = map(workspace, "ABCD")
    await grade(a)
    await grade(b)
    assert learn.current(d)["active"]
    failed = await grade(c, passed=False)
    book = Notebook(c)
    with book.transaction(write=True) as db:
        if corrupt == "drop_check":
            db.execute("DELETE FROM events WHERE id=?", (failed["receipt"],))
        if corrupt == "identity":
            db.execute("DELETE FROM events WHERE scope=? AND kind='method_binding'", (book.scope,))
        if corrupt == "spec":
            db.execute(
                "UPDATE method_bindings SET spec=json_set(spec,'$.lineage','tampered') "
                "WHERE scope=?",
                (book.scope,),
            )
    assert not learn.methods(d, "analysis")


@pytest.mark.asyncio
async def test_actor_bound_retry_after_backpressure(workspace):
    a = workspace("A")
    book = Notebook(a)
    for i in range(20):
        entry = learning_review.queue(book, [learning_review.observation(book, str(i), {"x": i})])
        assert entry["new"]
    arm = await grade(a)
    assert arm["status"] == "deferred"
    with book.transaction(write=True) as db:
        db.execute("UPDATE jobs SET status='archived' WHERE scope=?", (book.scope,))
    learn.reconcile(book)
    other = workspace("A", actor="guest")
    assert (await learning_review.work_once(other, Curator(), daily_tokens=30000))[
        "status"
    ] == "skipped"
    assert (await learning_review.work_once(a, Curator(), daily_tokens=30000))[
        "status"
    ] == "checked"
    assert learn.current(a)["independent"] == 1
    assert not learn.current(other)["records"]


@pytest.mark.asyncio
async def test_donor_node_allowlist_also_applies_to_shared_evidence(workspace):
    await grade(workspace("A"))
    recipient = workspace("B", node="writing", nodes=["writing"])
    assert learn.current(recipient)["records"] == []
    with pytest.raises(PermissionError):
        await grade(workspace("C", node="writing"))


@pytest.mark.asyncio
async def test_host_measurement_independent_reference_and_auto_recovery(workspace, monkeypatch):
    import asyncio

    from core.checked_experiment import Study
    from core.memory_delivery import situation_block

    source = workspace("new", bind=False)
    s = Study(**TASK, lineage="newdata")
    source.project_worktree = source.root
    m = Curator()
    seen = []

    async def measure(choice):
        assert Notebook(source).unresolved()[0]["body"]["choice"] == encode(choice)
        seen.append("measured")
        return [1, 2, 3]

    async def reference():
        seen.append("reference")
        return list(range(1, 4))

    record = await s.measure(
        source,
        decision_id="new",
        choice=GOOD,
        measure=measure,
        reference=reference,
        compare=lambda choice, a, b: a == b,
    )
    assert seen == ["measured", "reference"] and record["review"]["status"] == "ready"
    assert not Notebook(source).unresolved()
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "20000")
    learning_review.kick(source, m)
    await asyncio.gather(*learning_review._ACTIVE)
    assert m.calls == 1
    assert "checked-methods" in situation_block(workspace("next"), "analysis")
    with pytest.raises(ValueError):
        await s.measure(
            source,
            decision_id="x",
            choice=GOOD,
            measure=measure,
            reference=measure,
            compare=lambda *args: True,
        )


def test_admin_owner_controls(workspace, monkeypatch, tmp_path, capsys):
    from core import learning_admin

    state = workspace("local", bind=False)
    monkeypatch.setattr(learning_admin, "workspace", lambda *args: state)
    src = tmp_path / "study.json"
    src.write_text(encode(dict(TASK, lineage="local")))
    learning_admin.main(["local", "bind-method", str(src)])
    result = json.loads(capsys.readouterr().out)
    learning_admin.main(["local", "method-status"])
    status = json.loads(capsys.readouterr().out)
    assert result["protocol"] == status["protocol"] and status["checks"] == []
    second = tmp_path / "other.json"
    second.write_text(encode(dict(TASK, lineage="local", slot="more", topic="more")))
    learning_admin.main(["local", "bind-method", str(second)])
    alternate = json.loads(capsys.readouterr().out)
    learning_admin.main(["local", "method-status", "--slot", "more"])
    assert json.loads(capsys.readouterr().out)["protocol"] == alternate["protocol"]
    learning_admin.main(["local", "revoke-method", "--slot", "more"])
    assert json.loads(capsys.readouterr().out)["slot"] == "more"
    with pytest.raises(PermissionError):
        learning_admin.main(["local", "method-status", "--slot", "more"])
    learning_admin.main(["local", "revoke-method"])
    assert json.loads(capsys.readouterr().out) == dict(
        revoked="binding", slot=None, protocol=result["protocol"]
    )
    with pytest.raises(ValueError):
        learning_admin.main(["local", "bind-method", str(src)])
