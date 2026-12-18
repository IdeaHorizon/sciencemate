"""Real graph with invented observations, no remote transport."""

import json
from types import SimpleNamespace

import pytest

from benchmarks.open_science import trial as t
from core.research_learning import digest

A = dict(x="a")
B = dict(x="b")
C = dict(domain="A", lineage="source", brief="Investigate A", schema={}, anchor=A, id="first")
P = dict(
    question="What changes?",
    claim="It broke",
    rival="It drifted",
    falsifier="A blinded repeat",
    spec=B,
    probability=0.75,
    anchor_p=0.25,
)


def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "benchmark")
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    monkeypatch.setenv("HARNESS_FRAMEWORK_ORG_HOME", str(tmp_path / "org"))

    def build(case, arm, w, library):
        dst = tmp_path / (case["id"] + arm)
        dst.mkdir()
        st = t.d.workspace(tmp_path, dst.name)
        return t.Project(tmp_path, dst, st, case, w, arm, library)

    return build


@pytest.mark.asyncio
async def test_open_workflow(tmp_path, monkeypatch):
    build = lab(tmp_path, monkeypatch)
    a = build(C, "full", 1, [])
    observed = []

    def confirm(folder, k, test):
        assert (a.path / "lock.json").exists()
        observed.append(test)
        return dict(
            method="independent scoring",
            source=digest(k),
            verdict="refute",
            summary="Held out example failed",
        )

    monkeypatch.setattr(
        t.empirical, "probe", lambda *a: dict(verdict="support", summary="Example worked")
    )
    monkeypatch.setattr(t.empirical, "confirm", confirm)
    assert not a.invoke("consult", dict(query=""))["cases"]
    with pytest.raises(ValueError):
        a.invoke("freeze", P)
    a.invoke("explore", dict(tests=[A, B]))
    with pytest.raises(ValueError):
        a.invoke("freeze", dict(P, spec=A))
    assert not observed
    a.invoke("freeze", P)
    with pytest.raises(ValueError):
        a.invoke("freeze", dict(P, probability=0.1))
    assert observed == [B, B]
    a.invoke(
        "reflect",
        dict(
            stance="withdraw",
            reason="Blind refutation",
            boundary="Discovery data",
            next_test="Repeat",
        ),
    )
    from tests.test_science_curator import Reader

    class Silent(Reader):
        usage = []

        def __init__(self):
            pass

        def spawn_silent(self):
            return self

        async def chat(self, *args, **kwargs):
            return SimpleNamespace(
                content=json.dumps(
                    dict(
                        action="derive",
                        items=[
                            dict(
                                kind="method",
                                title="Blind repeat",
                                statement="Repeat on a new instrument",
                            )
                        ],
                    )
                ),
                usage={"total_tokens": 11},
            )

    row = await a.finish(Silent())
    assert row[0]["review"]["status"] == "curated"
    assert observed == [B, B, A, A]
    case = dict(C, id="second", lineage="other", domain="B")
    b = build(case, "cross", 2, [row])
    consult = b.invoke("consult", dict(query="repeat"))
    assert len(consult["cases"]) == 1
    assert consult["cases"][0]["critique"]["title"] == "Blind repeat"
    opts = dict(
        card=1,
        roles="Instrument becomes rater",
        mismatch="Paired data",
        target_test="Check disagreement",
    )
    b.invoke("explore", dict(tests=[B]))
    b.invoke("freeze", dict(P, bridge=opts))
    assert b.log["bridge"]["from_domain"] == "A"
    assert not build(case, "cold", 2, [row]).invoke("consult", dict(query=""))["cases"]
    assert not t.eligible(C, "cross", 2, row[0])
    assert not t.eligible(dict(case, lineage="source"), "full", 2, row[0])
    assert not t.eligible(case, "early", 3, dict(row[0], wave=2))


def test_nontrivial_discrete_identity():
    anchor = dict(terms=[dict(feature="i", weight=1), dict(feature="j", weight=-1)], offset=1)
    other = dict(terms=[dict(feature="j", weight=-2), dict(feature="i", weight=2)], offset=2)
    case = dict(anchor=anchor)
    assert t.identity(case, anchor) == t.identity(case, other)
