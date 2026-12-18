import json
from types import SimpleNamespace

import pytest

from benchmarks.open_science import guided
from tests.test_open_trial import A, B, C, P, lab


def names(project):
    _, schema = guided.menu(project.case, project.log, len(project.log["turns"]))
    return [d["function"]["name"] for d in schema]


@pytest.mark.asyncio
async def test_feasible_actions_no_prediction_hint(tmp_path, monkeypatch):
    host = lab(tmp_path, monkeypatch)(C, "full", 1, [])
    from benchmarks.open_science import trial

    project = guided.Guided(tmp_path, host.path, host.g.state, C, 1, "full", [])
    monkeypatch.setattr(trial.empirical, "probe", lambda *a: {"ok": True})
    monkeypatch.setattr(
        trial.empirical,
        "confirm",
        lambda *a: dict(method="recount", source="a" * 64, verdict="support", summary="Matched"),
    )
    assert names(project) == ["consult", "explore"]
    review = dict(stance="retain", reason="confirmed", boundary="only locally", next_test="repeat")
    calls = [
        [("consult", dict(query="")), ("explore", dict(tests=[A]))],
        [("explore", dict(tests=[A, B, B]))],
        [("freeze", P), ("reflect", review)],
        [("reflect", review)],
        [],
    ]

    class Model:
        usage = []
        offers = []

        async def chat(self, messages, *, tools):
            tools = [d["function"] for d in tools or ()]
            self.offers.append([d["name"] for d in tools])
            if len(self.usage) == 2:
                fields = tools[0]["parameters"]["properties"]
                assert "bridge" not in fields and fields["spec"]["enum"] == [B]
            self.usage.append({"tokens": 42})
            return SimpleNamespace(
                content="test",
                finish_reason="stop",
                tool_calls=[
                    dict(id=str(i), function=dict(name=k, arguments=json.dumps(v)))
                    for i, (k, v) in enumerate(calls.pop(0))
                ],
            )

    client = Model()
    await project.investigate(client)
    assert client.offers == [["consult", "explore"], ["explore"], ["freeze"], ["reflect"], []]
    for i in [0, 2]:
        assert project.log["turns"][i]["calls"][1]["result"] == dict(
            error="not offered on this turn"
        )
    assert project.log["revision"] == review
    assert project.log["stop"] == "answer"
    assert len((host.path / "responses.jsonl").read_text().splitlines()) == 5


def test_optional_final_without_legal_question():
    log = dict(
        read=True,
        cards=[],
        plan=None,
        revision=None,
        probes=[dict(spec=A, result=dict(observed=1))] * 3,
    )
    assert guided.menu(C, log, 3)[1] == []
