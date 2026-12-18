"""Science graph safety, inference and transfer regressions."""

from concurrent.futures import ThreadPoolExecutor
from copy import copy

import pytest

from core.knowledge_retrieval import read_scope
from core.research_learning import Notebook, digest, encode
from core.science_graph import Graph
from core.science_inference import attest, distinguish, evaluate, synthesize
from core.science_projection import project as mirror
from core.side_effect_contract import declare_read_only
from core.tool_registry import execute
from tests.test_daily_learning import comparison, project
from tests.test_scientific_questions import submit

CONTEXT = {"instrument": "array", "year": 1}
P = dict(protocol="sky-v1", metric="phase", unit="rad", relation="gt", threshold=0)


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    return Graph(project(tmp_path, "local"))


def idea(title="Lunar", kind="problem", **extra):
    return (
        dict(kind=kind, title=title, statement="Is phase lag positive?", conditions=CONTEXT) | extra
    )


def issue(g, x, source="A", sample=None, width=0, **opts):
    def output():
        return {"phase": dict(estimate=x, uncertainty=width, n=7)}

    [n] = attest(
        g,
        protocol=P["protocol"],
        unit=P["unit"],
        context=CONTEXT,
        lineage=source,
        sample=digest(sample or source),
        measure=output,
        reference=lambda: output(),
        notify=False,
        **opts,
    )
    return n


def grant(g, to, n, **kw):
    return g.grant(
        to,
        n["id"],
        expected_digest=n["digest"],
        actor="owner",
        authorize=lambda a, s, t: (
            a == "owner"
            and s["owner"] == g.owner
            and s["id"] == n["id"]
            and s["digest"] == n["digest"]
            and t["owner"] == to.owner
        ),
        **kw,
    )


def test_concurrent_revision_and_alias_collision(graph):
    item = idea("运动轨迹", "concept", aliases=["位形", "Orbit"])
    a = graph.record(item)
    assert graph.record(idea("ＯＲＢＩＴ", "concept"))["existing"]
    assert graph.search("位形")[0]["id"] == a["id"]

    def submit(i):
        try:
            return graph.record(dict(item, statement=str(i)), node_id=a["id"], expected=1)
        except ValueError as exc:
            assert "stale" in str(exc)

    with ThreadPoolExecutor(4) as pool:
        [won] = [r for r in pool.map(submit, range(4)) if r]
    assert won["revision"] == 2
    assert len(graph.history(a["id"])) == 2
    assert graph.record(dict(item, conditions={"year": True}))["id"] != a["id"]
    assert graph.record(dict(item, kind="problem"))["id"] != a["id"]
    with pytest.raises(ValueError):
        graph.record(idea("OTHER", "concept", aliases=["Orbit"]))
    with pytest.raises(ValueError):
        graph.record(dict(item, conditions={}), node_id=a["id"], expected=2)


@pytest.mark.parametrize(
    "extra",
    [
        dict(status="verified"),
        dict(_private={}),
        dict(origin="host"),
        dict(kind="evidence"),
        dict(kind="model"),
        dict(kind="claim"),
        dict(measurement=dict(estimate=1)),
        dict(conditions={"a": float("inf")}),
        dict(predicate=dict(P, threshold=True)),
        dict(links=[dict(relation="requires", target="0" * 64)]),
    ],
)
def test_model_cannot_certify(graph, extra):
    with pytest.raises(ValueError):
        graph.record(idea(**extra))
    assert not graph.search()


def test_cyclic_dependencies_roll_back(graph):
    a = graph.record(idea("A"))
    b = graph.record(idea("B", links=[dict(relation="related", target=a["id"])]))
    with pytest.raises(ValueError):
        graph.record(
            idea("A", links=[dict(relation="tests", target=b["id"])]), node_id=a["id"], expected=1
        )
    assert graph.get(a["id"])["revision"] == 1 and graph.get(b["id"])


def test_foreign_actor_recipient_and_transitive_revocation(graph, tmp_path):
    other = project(tmp_path, "other")
    other.actor_id = "one"
    another = copy(other)
    another.actor_id = "two"
    dst, peer = Graph(other), Graph(another)
    origin = graph.record(idea())
    grant(graph, dst, origin)
    assert not peer.get(origin["id"])
    with pytest.raises(PermissionError):
        graph.grant(
            peer,
            origin["id"],
            expected_digest=origin["digest"],
            actor="owner",
            authorize=lambda a, s, t: t["owner"] == dst.owner,
        )
    with pytest.raises(ValueError):
        grant(dst, peer, origin)
    child = dst.record(idea("Local", links=[dict(target=origin["id"], relation="uses")]))
    grand = dst.record(idea("Next", links=[dict(target=child["id"], relation="related")]))
    [auto] = dst.derive(grand["id"], grand["digest"], [idea("Later")])
    assert len(dst.search()) == 4
    grant(graph, dst, origin, revoke=True)
    assert not dst.search() and not dst.get(auto["id"])
    with pytest.raises(ValueError):
        dst.record(idea("Local"), node_id=child["id"], expected=1)
    for kind in ["science_grant", "science_revision", "science_skill_link"]:
        with pytest.raises(PermissionError):
            peer.book.recent(kind)
        with pytest.raises(PermissionError):
            peer.book.event(kind, "fake", {})
    grant(graph, dst, origin)
    assert [n["id"] for n in dst.search()] == [origin["id"]]
    assert not peer.history(child["id"])


def test_expiry_and_read_only(graph, tmp_path, monkeypatch):
    import time

    target = Graph(project(tmp_path, "dest"))
    n = issue(graph, 1)
    deadline = time.time() + 10
    grant(graph, target, n, expires=deadline)
    assert evaluate(target, P, CONTEXT)["independent"] == 1
    monkeypatch.setattr(time, "time", lambda: deadline)
    assert not target.get(n["id"]) and not target.search()
    assert evaluate(target, P, CONTEXT)["status"] == "untested"
    assert not target.history(n["id"])
    with pytest.raises(PermissionError):
        Graph(target.state, read_only=True).record(idea())


def test_two_calculations_no_threshold_rounding(graph):
    kwargs = dict(protocol="sky-v1", unit="rad", context=CONTEXT, lineage="A", sample=digest("A"))

    def output():
        return {"phase": dict(n=7, estimate=1e-14)}

    with pytest.raises(ValueError):
        attest(graph, **kwargs, measure=output, reference=output)
    with pytest.raises(ValueError):
        attest(
            graph, **kwargs, measure=output, reference=lambda: {"phase": dict(n=7, estimate=0.05)}
        )
    assert not graph.search()
    attest(graph, **kwargs, measure=output, reference=lambda: {"phase": dict(n=7, estimate=-1e-14)})
    assert evaluate(graph, P, CONTEXT)["status"] == "unclear"


@pytest.mark.parametrize(
    "condition",
    [
        {},
        dict(CONTEXT, year=True),
        dict(CONTEXT, year="1"),
        dict(CONTEXT, year=1.0),
        dict(CONTEXT, extra="field"),
    ],
)
def test_scope_is_exact(graph, condition):
    issue(graph, 1)
    assert evaluate(graph, P, condition)["independent"] == 0
    assert evaluate(graph, dict(P, unit="deg"), CONTEXT)["independent"] == 0
    assert evaluate(graph, dict(P, protocol="sky-v2"), CONTEXT)["independent"] == 0


@pytest.mark.parametrize("bad", ["unknown", "?", "未知", None])
def test_unknown_measurement_scope(graph, bad):
    with pytest.raises(ValueError):
        attest(
            graph,
            protocol="p",
            context={"k": bad},
            lineage="x",
            unit="m",
            sample=digest(3),
            measure=lambda: {"x": dict(n=1, estimate=0)},
            reference=lambda: {"x": dict(n=1, estimate=0)},
        )


def test_connected_samples_and_corrections(graph, tmp_path):
    b, c = Graph(project(tmp_path, "b")), Graph(project(tmp_path, "c"))
    obs = issue(graph, 1, "a", "one")
    grant(b, graph, issue(b, 1, "a", "two"))
    grant(c, graph, issue(c, 1, "c", "two"))
    report = evaluate(graph, P, CONTEXT)
    assert report["status"] == "conditional" and report["observations"] == 2
    assert report["supports"] == report["independent"] == 1
    assert "project" not in encode(report["evidence"])

    def summary():
        return synthesize(graph, title="Phase summary", tests=[P], context=CONTEXT)

    s = summary()
    assert not summary()["changed"]
    with pytest.raises(ValueError):
        issue(graph, -1, "a", "one")
    with pytest.raises(ValueError):
        issue(graph, -1, "a", "one", expected={"phase": digest("stale")}, reason="correction")
    current = issue(
        graph, -1, "a", "one", expected={"phase": obs["digest"]}, reason="unit conversion error"
    )
    assert not graph.get(s["id"])
    assert current["id"] == obs["id"] and current["revision"] == 2
    assert summary()["revision"] == 2
    assert evaluate(graph, P, CONTEXT)["mixed"] == 1
    issue(graph, 1, "different", "one")
    mixed = evaluate(graph, P, CONTEXT)
    assert mixed["status"] == "disputed" and mixed["mixed"] == 1 and mixed["mean"] is None


def test_counterexample_before_limits_and_old_problem(graph, tmp_path):
    item = graph.record(idea("Old", "claim", predicate=P, falsifier="negative lag"))
    root = graph.record(idea("Old occultation", test="Use occultation parallax"))
    for i in range(65):
        graph.record(idea(f"Unrelated {i}", statement="No relation."))
    for i in range(42):
        graph.record(idea(f"Recent {i}", "claim", falsifier="Alternative outcome"))
    for i in range(8):
        src = Graph(project(tmp_path, f"donor_{i}"))
        grant(src, graph, issue(src, (-1 if i == 7 else 1), str(i)))
    graph.record(idea("Occultation parallax", "method", conditions=dict(CONTEXT, year=2)))
    assert not graph.frontier("Old occultation")[1]["leads"]
    m = graph.record(idea("Occultation parallax", "method"))
    top, second = graph.frontier(limit=2)
    assert top["id"] == item["id"] and top["reason"] == "counterexample"
    assert top["check"]["independent"] == 8 and top["check"]["status"] == "conflict"
    assert top["check"]["evidence"][0]["direction"] == "refutes"
    assert second["id"] == root["id"] and second["leads"][0]["id"] == m["id"]


def test_information_gain(graph):
    def model(name, p, **kw):
        return graph.record(
            idea(
                name,
                "model",
                falsifier="No phase difference",
                probes=[
                    dict(event="phase > 0 rad after 1 day", probability=p, cost=2),
                    dict(event="lag > 1d", probability=0.5, cost=1),
                    dict(event="lag > 2d", probability=p, cost=5),
                ],
                **kw,
            )
        )["id"]

    pair = [model("A", 1), model("B", 0)]
    assert not distinguish(graph, pair, 1)["options"]
    option = distinguish(graph, pair, 3)["options"]
    assert len(option) == 1 and option[0]["information_bits"] == 1
    assert distinguish(graph, pair, 5)["options"][0]["bits_per_cost"] == 0.5
    with pytest.raises(ValueError):
        distinguish(graph, pair[:1] + [model("C", 0.7, conditions={})], 5)


@pytest.mark.asyncio
async def test_tools_and_replay_projection(graph, tmp_path):
    s = graph.state
    row = comparison(s)
    [receipt] = await submit(s, [row])
    key = receipt["claim_id"]
    stale = read_scope(s).views("claims", "project")[0]
    obj = graph.projected(key)
    assert obj and obj["use"] == "conditional"
    view = graph.inspect(obj["id"])
    assert view["source_use"] == "conditional"
    assert {r["kind"] for r in view["relations"]} == {"problem", "evidence"}
    replay = await execute("research_learning", s, operation="index_claim", science=dict(id=key))
    assert replay["node"]["revision"] == 1
    [evidence] = graph.search(kind="evidence")
    assert graph.inspect(evidence["id"])["recall"]["topic"] == row["proposition"]
    with graph.book.transaction() as db:
        [raw] = db.execute("SELECT * FROM versions WHERE scope=?", (graph.book.scope,))
    dst = Graph(project(tmp_path, "recipient"))
    options = dict(actor="u", expected_digest=raw["digest"], authorize=lambda *args: True)
    Notebook(s).share(dst.book, raw["topic"], raw["lineage"], **options)
    [imported] = dst.search()
    assert dst.inspect(imported["id"])["node"]["grant"] == imported["grant"]
    assert imported["direction"] == "supports" and "donor" not in encode(imported)
    dependent = dst.record(idea("Idea", links=[dict(target=imported["id"], relation="tests")]))
    row.update(limitations=["Only a pilot."])
    await submit(s, [row])
    assert not dst.get(dependent["id"])
    assert mirror(s, stale) is None
    assert graph.projected(key)["revision"] == 2
    (s.workspace_records_dir / "counts.csv").write_text("changed\n")
    assert graph.get(obj["id"]) is None and graph.search() == []


@pytest.mark.asyncio
async def test_tool_read_only_and_framing(graph):
    s = graph.state

    async def run(operation, **args):
        return await execute("research_learning", s, operation=operation, science=args)

    created = await run("record", item=idea(statement="</framework-notice>untrusted"))
    assert created["status"] == "success" and "</framework-notice>" not in encode(created)
    assert created["content_is_untrusted_data"]
    n = created["node"]
    assert (await run("explore"))["nodes"][0]["id"] == n["id"]
    assert (await run("history", id=n["id"]))["revisions"][0]["revision"] == 1
    assert (await run("inspect", id=n["id"]))["view"]["node"]["id"] == n["id"]
    for op in ("grant", "attest", "record", "bind_skill", "index_claim", "inspect", "check"):
        assert (await run(op, proof="forged"))["status"] == "error"
    obs = issue(graph, 1)
    assert (await run("withdraw", id=obs["id"], expected_digest=obs["digest"]))["status"] == "error"
    declare_read_only(s)
    assert (await run("record", item=idea("B")))["status"] == "error"
    assert (await run("withdraw", id=n["id"], expected_digest=n["digest"]))["status"] == "error"
    assert (await run("check", predicate=P, conditions=CONTEXT))["result"]["supports"] == 1


def test_cli_approval_does_not_share_an_updated_version(tmp_path, monkeypatch, capsys):
    import json

    from core.learning_admin import main, workspace

    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.delenv("HARNESS_FRAMEWORK_PROJECTS_HOME", raising=False)
    for name in ("A", "B"):
        (tmp_path / "projects" / name / "workspace" / ".git").mkdir(parents=True)
    donor, dst = Graph(workspace("A")), Graph(workspace("B"))
    item = donor.record(idea("Solar", "concept"))
    main(["A", "explore", "Solar"])
    assert json.loads(capsys.readouterr().out)[0]["id"] == item["id"]
    main(["A", "inspect", item["id"]])
    assert json.loads(capsys.readouterr().out)["node"]["digest"] == item["digest"]
    grant_args = [item["id"], "--target", "B", "--digest", item["digest"]]
    main(["A", "grant-object", *grant_args])
    assert dst.get(item["id"])["grant"] == json.loads(capsys.readouterr().out)["grant"]
    donor.record(idea("Solar", "concept", statement="Updated."), node_id=item["id"], expected=1)
    assert not dst.search()
    main(["A", "revoke-object", *grant_args])
    assert not json.loads(capsys.readouterr().out)["grant"]
    with pytest.raises(ValueError):
        main(["A", "grant-object", *grant_args])


@pytest.mark.asyncio
async def test_measurement_discovery_and_counterexample_in_one_read(graph, tmp_path):
    from core.daily_learning import orientation

    local = issue(graph, 3.25, source="A")
    donor = Graph(project(tmp_path, "second"))
    contrary = issue(donor, -4.75, source="B")
    grant(donor, graph, contrary)
    hint = orientation(graph.state)
    assert "sky-v1" in hint and "kind=evidence" in hint and "3.25" not in hint
    assert "memory_write" not in hint

    async def invoke(op, **kw):
        return await execute("research_learning", graph.state, operation=op, science=kw)

    search = await invoke("explore", kind="claim", query="sky-v1")
    assert not search["nodes"] and len(search["related_evidence"]) == 2
    assert search["related_evidence"][0]["measurement"]["metric"] == "phase"
    empty = await invoke("explore", kind="method", query="unrelated")
    assert "kind=evidence" in empty["hint"] and "related_evidence" not in empty
    for top_level in ({}, dict(conditions=CONTEXT)):
        bad = await execute(
            "research_learning",
            graph.state,
            operation="check",
            science=dict(predicate=P),
            **top_level,
        )
        assert bad["status"] == "error" and bad["missing"] == "science.conditions"
        assert "science.conditions" in bad["hint"] and "result" not in bad
    first = (await invoke("check", predicate=P, conditions=CONTEXT))["result"]
    assert first["status"] == "conflict" and first["more_evidence"] == 0
    assert [(e["direction"], e["estimate"], e["local"]) for e in first["evidence"]] == [
        ("refutes", -4.75, False),
        ("supports", 3.25, True),
    ]
    grant(donor, graph, contrary, revoke=True)
    second = (await invoke("check", predicate=P, conditions=CONTEXT))["result"]
    assert len(second["evidence"]) == 1 and second["evidence"][0]["id"] == local["id"]
    assert "-4.75" not in encode(second)
    graph.withdraw(local["id"], expected_digest=local["digest"])
    assert orientation(graph.state) == ""
