"""Acceptance through the real notebook, graph, host checks and model tool."""

import pytest

from core.research_landscape import landscape
from core.research_learning import Notebook, encode
from core.science_actions import execute
from core.science_graph import Graph
from tests.test_daily_learning import comparison, project, submit
from tests.test_inquiry_stress import QUERY, SCOPE, _certify, _register, _share
from tests.test_inquiry_stress import lab as lab


def test_read_is_inert_and_scope_is_exact(lab):
    recipient = lab("recipient")
    empty = landscape(recipient)
    assert not empty["questions"] and not empty["observations"]
    for index, verdict in enumerate(["support", "support", "refute"]):
        donor = lab(f"donor{index}")
        finding = _certify(donor, _register(donor), verdict, str(index), str(index // 2))
        _share(donor, recipient, finding)
    args = dict(domain=QUERY["domain"], conditions=SCOPE, query="unequal missing labels", limit=1)
    view = execute(recipient.state, "landscape", args)
    assert view["status"] == "success"
    (result,) = view["landscape"]["questions"]
    assert result["independent"] == 2 and result["status"] == "conflict"
    assert result["forecast"]["scored"] == 2
    assert result["forecast"]["brier"] == pytest.approx(0.29)
    assert set(result["witnesses"]) == {"support", "refute"}
    assert not landscape(recipient, conditions=dict(SCOPE, channel=True))["questions"]
    assert not landscape(recipient, domain="other")["questions"]
    _share(donor, recipient, finding, revoke=True)
    (result,) = landscape(recipient)["questions"]
    assert result["status"] == "bounded_support"
    assert finding["id"] not in encode(result)


def test_disputed_same_sample_never_calibrates(lab):
    recipient = lab("receiver")
    for label in ("support", "refute"):
        donor = lab(label)
        _share(donor, recipient, _certify(donor, _register(donor), label))
    (view,) = landscape(recipient)["questions"]
    assert view["status"] == "disputed"
    assert view["forecast"] == dict(scored=0, unscored=1, brier=None, bias=None)


def test_partial_input_overlap_transitive():
    rows = [
        (dict(scope=str(i)), dict(proof=dict(inputs=list(ids))))
        for i, ids in enumerate(["ab", "cd", "bc", "e"])
    ]
    assert sorted(map(len, Notebook.source_groups(rows))) == [1, 3]


@pytest.mark.asyncio
async def test_ordinary_workspaces_recheck_bytes_and_permissions(tmp_path):
    receiver = Graph(project(tmp_path, "recipient"))
    for i in range(2):
        state = project(tmp_path, f"donor{i}")
        answer = comparison(state)
        await submit(state, [answer])
        book = Notebook(state)
        with book.transaction() as db:
            (head,) = db.execute("SELECT * FROM versions WHERE scope=?", (book.scope,))
        book.share(
            receiver.book,
            head["topic"],
            head["lineage"],
            actor="owner",
            expected_digest=head["digest"],
            authorize=lambda *_: True,
        )
    view = landscape(receiver, query="score")
    (row,) = view["observations"]
    assert row["source_groups"] == 1 and row["support"] == 1
    assert "donor" not in encode(view)
    assert not landscape(receiver, domain="trial")["observations"]
    assert not landscape(receiver, conditions={"month": 6})["observations"]
    (state.workspace_records_dir / "counts.csv").write_text("deleted")
    assert landscape(receiver)["fingerprint"] != view["fingerprint"]
    assert len(landscape(receiver)["observations"]) == 1
    assert execute(receiver.state, "landscape", dict(limit=True))["status"] == "error"


def test_budget_only_displays_linked_discriminating_predictions(lab):
    g = lab("reason")

    def hypothesis(title, p, links):
        return g.record(
            dict(
                kind="model",
                title=title,
                statement=title,
                conditions=SCOPE,
                falsifier="Independent bench calibration.",
                probes=[dict(event="one day offset > 3 mm", cost=2, probability=p)],
                links=links,
            )
        )

    first = hypothesis("calibration", 0.8, [])
    hypothesis("reference drift", 0.3, [dict(relation="competes", target=first["id"])])
    hypothesis("unrelated", 0.99, [])
    (pair,) = landscape(g, budget=1)["competing_models"]
    assert not pair["tests"]
    (pair,) = landscape(g, budget=2)["competing_models"]
    assert pair["tests"][0]["cost"] == 2 and not pair["event_identity_verified"]
    assert not landscape(g, budget=2, conditions=dict(SCOPE, channel=2))["competing_models"]
    g.withdraw(first["id"], expected_digest=first["digest"])
    assert not landscape(g, budget=2)["competing_models"]


@pytest.mark.asyncio
async def test_audit_has_scoped_projections_without_disclosing_content(tmp_path):
    from copy import copy

    from shared.tools.library.audit import _curator_audit

    state = project(tmp_path, "audit")
    state.actor_id = "actor-a"
    answer = comparison(state)
    await submit(state, [answer])
    audit = await _curator_audit(state=state, action="log")
    assert audit["learning"]["index_heads"]["projection"] >= 1
    assert not audit["learning"]["review_complete"]
    assert answer["proposition"] not in encode(audit)
    other = copy(state)
    other.actor_id = "actor-b"
    assert not (await _curator_audit(state=other, action="log"))["learning"]["index_heads"]
