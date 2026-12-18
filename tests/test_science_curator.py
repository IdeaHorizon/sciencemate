"""Isolation, revision safety and end-to-end lifecycle of background graph reviews."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from core import learning_review as reviews
from core import science_curator as curator
from core.research_learning import Notebook, encode
from core.science_graph import Graph
from core.side_effect_contract import declare_read_only
from core.state import State


@pytest.fixture
def study(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "owner")
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "20000")
    root = tmp_path / "branch"
    (root / ".research").mkdir(parents=True)
    (root / ".research/workspace.json").write_text(
        encode(dict(version=1, workspace_id="branch", project_id="A"))
    )
    s = State.new("analysis", tmp_path / "runs", project_id="A")
    s.project_worktree = root
    s.actor_id = "alice"
    return s


def claim(**extras):
    return (
        dict(
            kind="claim",
            title="Radial drift",
            statement="Velocity rises with radius.",
            falsifier="Negative gradient",
            conditions={"phase": "inner"},
        )
        | extras
    )


def model(**extras):
    return (
        dict(
            kind="model",
            title="Outer plateau",
            statement="Velocity flattens beyond the break.",
            prediction="Outer gradient is zero within measurement error.",
            falsifier="A nonzero outer gradient above noise.",
            test="Fit a blinded outer sample with a new instrument.",
        )
        | extras
    )


def problem():
    return dict(kind="problem", title="Radial break", statement="Where does the gradient change?")


class Reader:
    """Scripted transport only. No credentials, network, tools or model APIs."""

    def __init__(self, response=None):
        self.response = response or {"action": "derive", "items": [model(), problem()]}
        self.inputs = []

    def spawn_silent(self):
        return self

    async def chat(self, messages, **kwargs):
        assert self.priority == "low" and "tools" not in kwargs
        assert kwargs["temperature"] == 0 and kwargs["max_retries"] == 0 and kwargs["_no_cache"]
        assert kwargs["max_tokens"] == (4096 if messages[0].content == curator.PROMPT else 1536)
        assert len(messages[0].content.encode()) <= len(reviews._PROMPT.encode())
        assert len(messages[1].content.encode()) <= reviews._MAX_INPUT
        payload = json.loads(json.loads(messages[-1].content)[0])
        self.inputs.append(payload)
        data = self.response(payload) if callable(self.response) else self.response
        return SimpleNamespace(content=encode(data), usage={"total_tokens": 120})


def derived(graph):
    return [node for node in graph.search(limit=30) if node["origin"] == "curator"]


@pytest.mark.asyncio
async def test_independent_worker_association_dedup_and_withdrawal(study):
    graph = Graph(study)
    old = graph.record(problem())
    source = graph.record(claim(links=[dict(target=old["id"], relation="addresses")]))
    assert not curator.enqueue(study, source)["new"]

    def proposal(payload):
        [target] = payload["neighbors"]
        assert old["id"] not in encode(payload)
        item = model(links=[dict(target=target["label"], relation="related")])
        return dict(
            action="derive",
            items=[
                item,
                dict(item, title="Another label"),
                dict(kind="problem", title="Instrument drift", statement="Is calibration stable?"),
            ],
        )

    client = Reader(proposal)
    reviews.kick(study, client)
    await asyncio.gather(*reviews._ACTIVE)
    assert len(client.inputs) == 1
    assert Notebook(study).stats()["reviews"] == {"curated": 1}
    assert not reviews.pending_changes(Notebook(study))
    items = derived(graph)
    assert len(items) == 2 and {i["status"] for i in items} == {"hypothesis", "open"}
    assert all(i["conditions"] == source["conditions"] for i in items)
    hypothesis = next(i for i in items if i["kind"] == "model")
    assert {e["target"]: e["pinned"] for e in hypothesis["links"]} == {
        source["id"]: source["digest"],
        old["id"]: old["digest"],
    }
    assert not curator.enqueue(study, hypothesis)
    assert not await reviews.drain(study, client, daily_tokens=20000)
    assert not Notebook(study).topics()
    graph.withdraw(old["id"], expected_digest=old["digest"])
    # Both suggestions saw the withdrawn material, even the one that omitted
    # it from its explicit citations. The source itself is pinned too.
    assert graph.get(hypothesis["id"]) is None and not derived(graph)
    assert graph.get(source["id"]) is None
    graph.withdraw(source["id"], expected_digest=source["digest"])
    assert not derived(graph)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        model(status="validated"),
        model(kind="evidence"),
        model(proof="confirmed"),
        model(conditions={"phase": "outer"}),
        model(links=[dict(target="made_up", relation="related")]),
        model(links=[dict(target="unknown", relation="supports")]),
        model(test=model()["prediction"]),
        model(falsifier=""),
        model(prediction=""),
        model(statement="x" * 1201),
        model(body_markdown="Run me"),
        model(kind="method", revision="active"),
    ],
)
async def test_model_cannot_certify_its_work_or_partially_commit(study, value):
    graph = Graph(study)
    graph.record(claim())
    client = Reader(dict(action="derive", items=[problem(), value]))
    assert (await reviews.work_once(study, client, daily_tokens=20000))["status"] == "blocked"
    assert not derived(graph)
    assert not Notebook(study).topics()


@pytest.mark.asyncio
async def test_stale_source_before_and_during_review(study):
    graph = Graph(study)
    first = graph.record(claim())
    current = graph.record(claim(statement="Weak upward trend."), node_id=first["id"], expected=1)
    assert curator.enqueue(study, first)["status"] == "archived"

    def interfere(_):
        graph.withdraw(current["id"], expected_digest=current["digest"])
        return {"action": "derive", "items": [problem()]}

    client = Reader(interfere)
    assert (await reviews.work_once(study, client, daily_tokens=20000))["status"] == "blocked"
    assert client.inputs[0]["source"]["statement"] == current["statement"]
    assert not derived(graph)


def test_expired_lease_cannot_write_a_proposal(study):
    graph = Graph(study)
    graph.record(claim())
    book = Notebook(study)
    now = time.time()
    job = reviews.lease(book, daily_tokens=20000, now=now - 200)
    body = reviews._read(book, study, job["payload"])
    assert reviews.lease(book, daily_tokens=20000, now=now)
    with pytest.raises(PermissionError):
        curator.derive(book, job, encode({"action": "derive", "items": [problem()]}), body)
    assert not derived(graph)


@pytest.mark.asyncio
async def test_actor_budget_read_only_and_abstention(study, monkeypatch):
    graph = Graph(study)
    monkeypatch.delenv("HARNESS_LEARNING_REVIEW")
    original = graph.record(claim())
    assert not Notebook(study).stats()["reviews"]
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    curator.enqueue(study, original)
    client = Reader({"action": "none"})
    study.actor_id = "bob"
    assert not await reviews.drain(study, client, daily_tokens=20000)
    study.actor_id = "alice"
    assert not await reviews.drain(study, client, daily_tokens=reviews._SCIENCE_RESERVE - 1)
    assert not client.inputs
    assert (await reviews.work_once(study, client, daily_tokens=reviews._SCIENCE_RESERVE))[
        "status"
    ] == "unchanged"
    assert not derived(graph)
    graph.record(claim(title="Independent result"))
    declare_read_only(study)
    assert not await reviews.drain(study, client, daily_tokens=20000)
    assert not curator.enqueue(study, original)
    assert len(client.inputs) == 1


@pytest.mark.asyncio
async def test_large_source_refused_without_truncating(study):
    graph = Graph(study)
    graph.record(claim(statement="测" * 1200, limitations="窗" * 500))
    client = Reader()
    assert (await reviews.work_once(study, client, daily_tokens=20000))["status"] == "blocked"
    assert not client.inputs


@pytest.mark.asyncio
async def test_revisions_replace_one_set_and_no_recursive_jobs(study):
    graph = Graph(study)
    client = Reader()
    head = graph.record(claim())
    for revision in range(1, 7):
        [receipt] = await reviews.drain(study, client, daily_tokens=20000)
        assert receipt["derived"] == 2
        ids = {i["id"] for i in derived(graph)}
        if revision == 1:
            expected = ids
        assert ids == expected
        head = graph.record(
            claim(statement=f"Correction {revision}"), node_id=head["id"], expected=revision
        )
        assert not derived(graph)
    [receipt] = await reviews.drain(
        study, Reader({"action": "derive", "items": [model()]}), daily_tokens=20000
    )
    assert receipt["derived"] == 1 and len(derived(graph)) == 1


@pytest.mark.asyncio
async def test_granted_neighbor_does_not_flow_to_another_curator(study, tmp_path):
    other = State.new("analysis", tmp_path / "runs", project_id="B")
    other.actor_id = "alice"
    donor, local = Graph(other), Graph(study)
    secret = donor.record(claim(title="Radial drift proprietary"))
    donor.grant(
        local,
        secret["id"],
        expected_digest=secret["digest"],
        actor="alice",
        authorize=lambda *args: True,
    )
    shared = local.get(secret["id"])
    assert shared and not shared["local"] and not curator.enqueue(study, shared)
    local.record(claim(links=[dict(target=secret["id"], relation="related")]))
    client = Reader()
    [receipt] = await reviews.drain(study, client, daily_tokens=20000)
    assert receipt["status"] == "curated"
    assert "proprietary" not in encode(client.inputs)
    assert not client.inputs[0]["neighbors"]


def _method(**args):
    return (
        dict(kind="method", title="Grid decision", statement="Estimate sampling coverage.") | args
    )


def _draft(study, prior=None):
    from core import skill_governance as governance
    from tests.test_skill_governance import recipe

    skill = recipe(applies_to_nodes=["analysis"], guard={"axis": "clock"})
    if prior:
        skill["body_markdown"] += " Repeat on a second grid."
    doc = dict(
        id="candidate", extra={"skill": skill}, proposed_by_run_id="author", expected_head=prior
    )
    receipt = governance.save_draft(study, doc)
    return {"family": receipt["family_id"], "revision": receipt["revision"]}


def test_qualified_skill_live_revision_matching_rejected_stale_and_revoked(study):
    from core import skill_governance as governance
    from tests.test_skill_governance import verify

    graph = Graph(study)
    node = graph.record(_method(conditions={"axis": "clock"}))

    def bind(info):
        return curator.bind_skill(study, node["id"], expected_digest=node["digest"], **info)

    old = _draft(study)
    assert verify(study, old["revision"])["passed"]
    study.hook_state["skill_conditions"] = {"axis": "clock"}
    with pytest.raises(ValueError):
        bind(old)
    governance.activate_candidate(study, old["revision"], expected_head=None, actor_id="alice")
    assert bind(old)["changed"] and not bind(old)["changed"]
    assert not (study.root / "method_snapshot.json").exists()
    assert curator.skills(study, node)[0]["revision"] == old["revision"]
    assert curator.methods_for_skill(study, **old)[0]["digest"] == node["digest"]
    study.hook_state["skill_conditions"] = {}
    assert not curator.skills(study, node)
    study.hook_state["skill_conditions"] = {"axis": "clock"}
    new = _draft(study, old["revision"])
    assert verify(study, new["revision"])["passed"]
    governance.activate_candidate(
        study, new["revision"], expected_head=old["revision"], actor_id="alice"
    )
    assert not curator.skills(study, node) and not curator.methods_for_skill(study, **old)
    with pytest.raises(ValueError):
        bind(old)
    assert bind(new)["changed"]
    assert not curator.unbind_skill(study, node["id"], expected_digest=node["digest"], **old)[
        "changed"
    ]
    assert curator.skills(study, node)[0]["revision"] == new["revision"]
    governance.restrict_candidate(
        study, new["revision"], condition={}, reason="new issue", actor_id="alice"
    )
    assert not curator.skills(study, node)
    assert curator.unbind_skill(study, node["id"], expected_digest=node["digest"], **new)["changed"]
    assert not curator.methods_for_skill(study, **new)


@pytest.mark.asyncio
async def test_checked_parameter_skill_requires_two_sources_and_fails_closed(study, tmp_path):
    from core import autonomous_learning as learn
    from tests.test_autonomous_learning import TASK, grade

    graph = Graph(study)
    node = graph.record(_method(conditions=TASK["conditions"]))
    learn.register(study, **TASK, lineage="current")
    for name in ("donor1", "donor2"):
        other = State.new("analysis", tmp_path / "runs", project_id=name)
        other.actor_id = "alice"
        learn.register(other, **TASK, lineage=name)
        await grade(other)
    [skill] = learn.methods(study, "analysis")
    identity = {"family": skill.family_id, "revision": skill.revision}
    link = curator.bind_skill(study, node["id"], expected_digest=node["digest"], **identity)
    assert not link["eligible"] and link["use"] == "reference_only"
    assert len(curator.methods_for_skill(study, **identity)) == 1
    study.actor_id = "bob"
    assert not curator.skills(study, node)
    study.actor_id = "alice"
    wrong = graph.record(_method(title="Other grid", conditions={"axis": "index"}))
    with pytest.raises(ValueError):
        curator.bind_skill(study, wrong["id"], expected_digest=wrong["digest"], **identity)
    [derived_method] = graph.derive(node["id"], node["digest"], [_method(title="Copied")])
    with pytest.raises(ValueError):
        curator.bind_skill(
            study, derived_method["id"], expected_digest=derived_method["digest"], **identity
        )
    changed = graph.record(
        _method(statement="New instructions", conditions=TASK["conditions"]),
        node_id=node["id"],
        expected=1,
    )
    assert not curator.skills(study, node)
    assert not curator.skills(study, changed)
    assert not curator.methods_for_skill(study, **identity)
    curator.bind_skill(study, changed["id"], expected_digest=changed["digest"], **identity)
    assert curator.skills(study, changed)
    await grade(study, passed=False, budget=0)
    assert not curator.skills(study, changed)
    assert not curator.methods_for_skill(study, **identity)
    declare_read_only(study)
    with pytest.raises(PermissionError):
        curator.unbind_skill(study, changed["id"], expected_digest=changed["digest"], **identity)


@pytest.mark.asyncio
async def test_under_load_one_dispatch_per_head_and_charged_attempt(study):
    """Use SCIENCE_CURATOR_SCALE=256 to reproduce the full local load test."""
    import os
    from collections import Counter
    from statistics import median

    size = int(os.getenv("SCIENCE_CURATOR_SCALE", "24"))
    assert 8 <= size <= 2048
    graph = Graph(study)
    book = Notebook(study)

    def reply(payload):
        index = int(payload["source"]["title"].split()[-1])
        if index % 11 == 0:
            return dict(action="derive", items=[model(status="certified")])
        if index % 7 == 0:
            return dict(action="none")
        item = model(title=f"Outer plateau {index}", statement=f"A plateau in sample {index}.")
        question = problem() | {"title": f"Radial edge {index}"}
        return dict(action="derive", items=[item, question, dict(item, title="Duplicate")])

    def status(i):
        return "blocked" if i % 11 == 0 else ("unchanged" if i % 7 == 0 else "curated")

    client = Reader(reply)
    submitted = time.perf_counter()
    heads = []
    for i in range(size):
        node = graph.record(claim(title=f"Drift sample {i}"))
        assert not curator.enqueue(study, node)["new"]
        heads.append(node)
    queued = book.stats()["reviews"]
    assert queued.get("ready", 0) == min(size, reviews._QUEUE_LIMIT)
    assert queued.get("deferred", 0) == max(0, size - reviews._QUEUE_LIMIT)
    ready = time.perf_counter()
    budget = reviews._SCIENCE_RESERVE + 120 * 3
    batches = await asyncio.gather(
        *(reviews.drain(study, client, daily_tokens=budget) for _ in range(8))
    )
    outcomes = [entry for batch in batches for entry in batch]
    assert len(outcomes) == 4
    assert not await reviews.drain(study, client, daily_tokens=budget)
    durations = []

    async def remaining():
        for _ in range(size + 1):
            start = time.perf_counter()
            result = await reviews.work_once(study, client, daily_tokens=3_000_000)
            if result["status"] == "skipped":
                return
            durations.append((time.perf_counter() - start) * 1000)
            outcomes.append(result)
        pytest.fail("unbounded recursive review")

    await remaining()
    reviewed = time.perf_counter()
    assert len(outcomes) == len(client.inputs) == size
    revised = list(range(0, size, 4))
    for i in revised:
        heads[i] = graph.record(
            claim(title=f"Drift sample {i}", statement="Revised slope."),
            node_id=heads[i]["id"],
            expected=1,
        )
        assert not curator.enqueue(study, heads[i])["new"]
    await remaining()
    retired = list(range(0, size, 5))
    for i in retired:
        graph.withdraw(heads[i]["id"], expected_digest=heads[i]["digest"])
    assert len(client.inputs) == len(outcomes) == size + len(revised)
    assert len({r["job_id"] for r in outcomes}) == len(outcomes)
    counts = Counter(r["status"] for r in outcomes)
    assert counts == Counter(status(i) for i in [*range(size), *revised])
    with book.transaction() as db:
        spent = db.execute("SELECT sum(spent) FROM budget WHERE scope=?", (book.scope,)).fetchone()[
            0
        ]
        rows = db.execute(
            "SELECT id FROM science_heads WHERE owner=? AND origin='curator'", (graph.owner,)
        ).fetchall()
        assert len(rows) == sum((status(i) == "curated") * 2 for i in range(size))
        visible = sum(graph._read(db, r["id"]) is not None for r in rows)
    assert visible == sum((status(i) == "curated" and i not in retired) * 2 for i in range(size))
    assert spent == 120 * len(outcomes) and not book.topics()
    if os.getenv("SCIENCE_CURATOR_SCALE"):
        print(
            "CURATOR_AUDIT "
            + encode(
                dict(
                    transport="scripted, 120 synthetic tokens per request",
                    initial_heads=size,
                    duplicate_notifications=size + len(revised),
                    initial_queue=queued,
                    revisions=len(revised),
                    withdrawn=len(retired),
                    status=dict(counts),
                    initial_concurrent_drainers=8,
                    initial_budget=budget,
                    initial_budget_calls=4,
                    calls=len(client.inputs),
                    synthetic_tokens_charged=spent,
                    unique_curator_ids=len(rows),
                    surviving_live_nodes=visible,
                    eligible_evidence_topics=0,
                    queue_seconds=ready - submitted,
                    first_pass_seconds=reviewed - ready,
                    worker_ms_p50=median(durations),
                    worker_ms_p95=sorted(durations)[int(0.95 * len(durations))],
                    total_seconds=time.perf_counter() - submitted,
                )
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [True, False])
async def test_projected_question_one_call_and_cascade(study, reject):
    from tests.test_scientific_questions import measured, submit

    study.workspace_records_dir = study.project_worktree / "plan"
    study.workspace_records_dir.mkdir()
    csv = study.workspace_records_dir / "counts.csv"
    csv.write_text("arm,ncoll\nalgebraic,38\nother,38\n")
    projection = await submit(study, [measured()])
    graph = Graph(study)
    [claim_id] = [p["claim_id"] for p in projection if p.get("claim_id")]
    source = graph.projected(claim_id)
    assert source and source["origin"] == "projection"
    assert not Notebook(study).stats()["reviews"]
    proposal = dict(
        kind="model",
        title="Construction sensitivity",
        statement="A different seed can reverse the order.",
        prediction="At least one new pair has the opposite ordering.",
        falsifier="All pairs in the preregistered list retain the ordering.",
        test="Repeat the enumeration with unseen seeds.",
    )
    client = Reader(
        dict(
            action="question",
            finding="Unresolved comparison",
            boundary="Single sample",
            check="Compare new pairs",
            items=[proposal],
        )
    )
    summary = {"kb_claim_projection": projection}
    for _ in range(2):
        reviews.kick(study, client, summary)
        await asyncio.gather(*reviews._ACTIVE)
    assert len(client.inputs) == 1
    [change] = reviews.pending_changes(Notebook(study))
    [child] = derived(graph)
    assert child["status"] == "hypothesis" and child["conditions"] == source["conditions"]
    assert change["suggestion"]["derived"][0]["digest"] == child["digest"]
    reviews.decide_change(
        study, change["id"], expected=change["approval_digest"], actor="alice", accept=not reject
    )
    assert bool(derived(graph)) is not reject
    csv.write_text("source changed")
    assert not derived(graph)


@pytest.mark.asyncio
async def test_new_budget_does_not_starve_legacy_jobs(study):
    book = Notebook(study)
    Graph(study).record(claim())
    reviews.queue(book, [reviews.observation(book, "verified", {"x": 1})])
    result = await reviews.work_once(
        study, Reader({"action": "none"}), daily_tokens=reviews._RESERVE
    )
    assert result["mode"] == "review"
    client = Reader()
    assert not await reviews.drain(study, client, daily_tokens=reviews._SCIENCE_RESERVE)
    [receipt] = await reviews.drain(study, client, daily_tokens=reviews._SCIENCE_RESERVE + 120)
    assert receipt["mode"] == "science" and receipt["status"] == "curated"
    with book.transaction() as db:
        entries = db.execute("SELECT reserved FROM jobs WHERE scope=?", (book.scope,)).fetchall()
    assert sorted(r[0] for r in entries) == [reviews._RESERVE, reviews._SCIENCE_RESERVE]


@pytest.mark.asyncio
async def test_no_worktree_graph_dispatch_leaves_other_jobs_alone(study):
    study.project_worktree = None
    book = Notebook(study)
    reviews.queue(book, [reviews.observation(book, "unrelated", {"private": 1})])
    graph = Graph(study)
    graph.record(claim())
    client = Reader()
    reviews.kick(study, client, {"artifacts": [{"type": "analysis_report", "id": "ignored"}]})
    await asyncio.gather(*reviews._ACTIVE)
    assert len(client.inputs) == 1 and "private" not in encode(client.inputs)
    assert book.stats()["reviews"] == {"ready": 1, "curated": 1}


@pytest.mark.asyncio
async def test_attested_uncertainty_not_hidden_and_no_generated_measurement(study):
    from core.research_learning import digest
    from core.science_inference import attest

    graph = Graph(study)
    [src] = attest(
        graph,
        protocol="test",
        unit="m",
        context={"phase": "inner"},
        lineage="telescope",
        sample=digest("local sample"),
        measure=lambda: {"width": dict(n=3, estimate=2, uncertainty=0.3)},
        reference=lambda: {"width": dict(n=3, estimate=2, uncertainty=0.3)},
    )
    client = Reader()
    [receipt] = await reviews.drain(study, client, daily_tokens=20000)
    assert receipt["derived"] == 2
    assert client.inputs[0]["source"]["measurement"]["uncertainty"] == 0.3
    assert "telescope" not in encode(client.inputs)
    assert [i["id"] for i in graph.search(kind="evidence")] == [src["id"]]
    assert all(
        "predicate" not in i and graph.inspect(i["id"])["use"] == "review_only"
        for i in derived(graph)
    )


@pytest.mark.asyncio
async def test_synthesis_correction_replaces_one_curated_set(study):
    from core.research_learning import digest
    from core.science_inference import attest, synthesize

    graph = Graph(study)
    context = {"instrument": "alpha"}
    test = dict(protocol="width", metric="diameter", unit="m", relation="lt", threshold=10)

    def observe(value, **kwargs):
        data = {"diameter": {"estimate": value, "n": 2, "uncertainty": 0.2}}
        [reading] = attest(
            graph,
            protocol="width",
            unit="m",
            context=context,
            lineage="test",
            sample=digest("sample"),
            measure=lambda: dict(data),
            reference=lambda: dict(data),
            notify=False,
            **kwargs,
        )
        return reading["digest"]

    first = observe(2)
    source = synthesize(graph, title="Independent examples", tests=[test], context=context)
    assert not synthesize(graph, title="Independent examples", tests=[test], context=context)[
        "changed"
    ]
    client = Reader()
    [receipt] = await reviews.drain(study, client, daily_tokens=30000)
    assert receipt["derived"] == 2
    ids = {n["id"] for n in derived(graph)}
    assert client.inputs[0]["source"]["results"][0]["supports"] == 1
    observe(12, expected={"diameter": first}, reason="recalibration")
    assert graph.get(source["id"]) is None and not derived(graph)
    new = synthesize(graph, title="Independent examples", tests=[test], context=context)
    assert new["id"] == source["id"] and new["digest"] != source["digest"]
    [receipt] = await reviews.drain(study, client, daily_tokens=30000)
    assert receipt["derived"] == 2
    assert client.inputs[1]["source"]["results"][0]["refutes"] == 1
    assert {n["id"] for n in derived(graph)} == ids
