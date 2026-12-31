"""Method navigation is a local, revocable view of the ordinary claim ledger."""

from copy import copy, deepcopy

import pytest

from core.autonomous_learning import methods
from core.daily_learning import orientation
from core.research_learning import Notebook, encode
from core.science_graph import Graph
from core.side_effect_contract import declare_read_only
from core.tool_registry import execute
from tests.test_daily_learning import comparison, project
from tests.test_scientific_questions import measured, submit


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["supports", "refutes"])
async def test_native_claim_to_method_without_curator_or_copied_measurement(
    tmp_path, monkeypatch, direction
):
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    state = project(tmp_path, "alpha")
    row = comparison(state)
    obs = row["observations"][0]
    obs["calculation"].update(
        arm_column="private_group", pair_column="private_pair", threshold=0.125
    )
    row["proposition"] = (
        "paired_mean_difference(private_metric,private_group,treatment,control,private_pair)"
        " < 0.125"
    )
    estimate = -3.25 if direction == "supports" else 3.25
    obs.update(metric="private_metric", estimate=estimate)
    if direction == "refutes":
        row["status"] = "refuted"
        obs["relation"] = "challenges"
    (state.workspace_records_dir / "counts.csv").write_text(
        "private_pair,private_group,private_metric\n"
        f"1,treatment,{estimate}\n1,control,0\n2,treatment,{estimate}\n2,control,0\n"
    )
    await submit(state, [row])
    declare_read_only(state)
    assert "kind=method" in orientation(state)
    found = await execute(
        "research_learning",
        state,
        operation="explore",
        science=dict(kind="method", query="配对均值差"),
    )
    [preview] = found["nodes"]
    assert preview["origin"] == "calculation" and direction in preview["excerpt"]
    assert preview["claim_direction"] == direction
    assert preview["conditions"] == row["scope_dimensions"]
    result = await execute(
        "research_learning", state, operation="inspect", science={"id": preview["id"]}
    )
    view = result["view"]
    node = view["node"]
    assert node["conditions"] == row["scope_dimensions"]
    assert node["claim_direction"] == direction
    assert node["recipe"]["operation"] == "paired_mean_difference"
    assert node["status"] == "recomputed_arithmetic"
    assert view["use"] == "review_only" and not view["skills"]
    assert not methods(state, "analysis")
    miss = await execute(
        "research_learning",
        state,
        operation="explore",
        science=dict(kind="method", query="private_metric"),
    )
    assert not miss["nodes"] and "related_evidence" not in miss
    for private in ("private_", "treatment", "control", "counts.csv", "3.25", "0.125", "n_used"):
        assert private not in encode([found, result, miss])
    graph = Graph(state, read_only=True)
    [evidence] = graph.search(kind="evidence")
    assert node["observation"] == evidence["id"]
    with graph._db() as db:
        assert not db.execute("SELECT 1 FROM science_heads WHERE origin='calculation'").fetchone()


@pytest.mark.asyncio
async def test_support_and_refutation_are_about_separate_claims_not_method_votes(tmp_path):
    state = project(tmp_path, "sides")
    support = comparison(state)
    refutation = deepcopy(support)
    refutation.update(
        id="H2", status="refuted", proposition=support["proposition"].replace("<", ">")
    )
    refutation["observations"][0]["relation"] = "challenges"
    refutation["observations"][0]["calculation"]["comparison"] = ">"
    await submit(state, [support, refutation])
    graph = Graph(state)
    with graph._db(write=True) as db:
        # A pre-upgrade graph has all the observations, without the optional lookup index.
        db.execute("DROP INDEX science_observation_version")
    left, right = Graph(state, read_only=True).search(kind="method")
    assert left["observation"] != right["observation"]
    assert left["recipe"] == right["recipe"]
    assert {left["claim_direction"], right["claim_direction"]} == {"supports", "refutes"}
    assert not methods(state, "analysis")


@pytest.mark.asyncio
async def test_revision_invalidation_reaches_dependents_without_reindex(tmp_path):
    state = project(tmp_path, "revision")
    row = comparison(state)
    await submit(state, [row])
    graph = Graph(state)
    [method] = graph.search("paired_mean_difference", kind="method")
    dependency = graph.record(
        dict(
            kind="problem",
            title="Repeat",
            statement="Repeat this analysis?",
            links=[dict(target=method["id"], relation="uses")],
        )
    )
    await submit(state, [row])
    assert graph.get(method["id"]) == method
    assert graph.decision_version(dependency["id"])
    row["limitations"] = ["New caveat."]
    await submit(state, [row])
    assert graph.get(method["id"]) is None and not graph.decision_version(dependency["id"])
    [updated] = graph.search(kind="method")
    assert updated["id"] != method["id"]
    (state.workspace_records_dir / "counts.csv").write_text("changed\n")
    assert graph.inspect(updated["id"]) is None
    assert graph.search(kind="method") == []


@pytest.mark.asyncio
async def test_shared_observation_is_not_a_method_grant(tmp_path):
    state = project(tmp_path, "source")
    await submit(state, [comparison(state)])
    graph, target = Graph(state), Graph(project(tmp_path, "destination"))
    [method] = graph.search(kind="method")
    [row] = graph.book.inventory()
    authority = dict(actor="u", authorize=lambda *_: True)
    Notebook(state).share(
        target.book, row["topic"], row["lineage"], expected_digest=row["digest"], **authority
    )
    assert target.search(kind="evidence")
    assert not target.search(kind="method") and not target.get(method["id"])
    preview = await execute(
        "research_learning", target.state, operation="explore", science={"kind": "method"}
    )
    assert not preview["nodes"] and "treatment" not in encode(preview)
    other = copy(state)
    other.actor_id = "other"
    assert not Graph(other).get(method["id"])
    with pytest.raises(ValueError):
        graph.grant(target, method["id"], expected_digest=method["digest"], **authority)


@pytest.mark.asyncio
async def test_legacy_single_pair_requires_real_recomputation(tmp_path):
    state = project(tmp_path, "legacy")
    (state.workspace_records_dir / "counts.csv").write_text("arm,ncoll\nalgebraic,38\nother,38\n")
    row = measured()
    row.update(status="refuted", proposition="algebraic is strictly lower than other")
    row["observations"][0]["estimate"] = 99
    await submit(state, [row])
    graph = Graph(state)
    assert not graph.search(kind="method")
    row["observations"][0]["estimate"] = 0
    await submit(state, [row])
    [method] = graph.search(kind="method")
    assert method["claim_direction"] == "refutes"
    assert "algebraic" not in encode(method)
