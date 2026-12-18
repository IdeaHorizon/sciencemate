"""Synthetic multiple-call turns and grants only. No trial output required."""

import json
from copy import deepcopy
from hashlib import sha256

import pytest

from benchmarks.open_science import chronology, score

BASE = dict(x="speed", y="sound", by="none", stat="rank", direction="positive")
OTHER = dict(BASE, by="chord")


def _case(cid, arm="full", **options):
    wave, domain, _, _ = next(r for r in score._ROSTER if r[2:] == (cid, arm))

    def receipt():
        return dict(
            source=sha256(cid.encode()).hexdigest(),
            summary="synthetic",
            method="synthetic",
            verdict="support",
        )

    def node(kind):
        return dict(id=kind + cid, digest="hash" + kind + cid)

    target = options.get("spec", BASE)
    plan = dict(
        spec=target, probability=options.get("p", 0.8), anchor_p=0.25 if arm == "cold" else 0.75
    )
    row = dict(
        id=cid,
        arm=arm,
        wave=wave,
        domain=domain,
        lineage=score._group(cid),
        plan=None,
        open=None,
        anchor=receipt(),
        bridge=None,
        registration=dict(links=[]),
        read=False,
        probes=[],
        cards=[],
        grants=[],
        turns=[],
        tokens=3,
        final=None,
        revision=None,
        finding=node("open"),
        common_finding=node("anchor"),
    )

    for batch in options.get("script", ("probe", "freeze", "reflect", "answer")):
        calls = []
        for name in batch.split():
            if name == "answer":
                row["final"] = "done"
                continue
            if name == "error":
                calls.append(dict(name="freeze", args="{bad", result=dict(error="rejected")))
                continue
            if name == "consult":
                row.update(read=True, at_probe=len(row["probes"]))
                args, result = {"query": ""}, dict(cases=[])
                for j, origin in enumerate(options.get("sources", []), 1):
                    n = origin[options.get("kind", "finding")]
                    row["grants"].append(dict(**n, project=origin["id"]))
                    card = dict(
                        contract=dict(
                            domain=origin["domain"],
                            scope={"population": origin["id"]},
                            spec=origin["plan"]["spec"],
                        ),
                        summary="synthetic",
                        forecast=0.5,
                        verdict="support",
                    )
                    row["cards"].append(dict(**n, **card, proposal={"title": "Synthetic"}))
                    result["cases"].append(dict(card=j, **card))
            elif name in ("probe", "invalid", "other"):
                spec = options.get("other", OTHER) if name == "other" else target
                probe = dict(
                    spec=spec,
                    result=None
                    if name == "invalid"
                    else dict(verdict="support", summary="synthetic"),
                )
                row["probes"].append(probe)
                name, args, result = "explore", dict(tests=[spec]), dict(probes=[probe])
            elif name == "freeze":
                args = dict(plan)
                row.update(plan=plan, open=dict(receipt(), verdict=options.get("v", "support")))
                if options.get("cite"):
                    j = options["cite"]
                    card = row["cards"][j - 1]
                    link = dict(
                        roles="driver",
                        mismatch="new sample",
                        target_test=options.get("text", "rank speed against sound"),
                    )
                    args["bridge"] = dict(card=j, **link)
                    row["bridge"] = dict(from_domain=card["contract"]["domain"], **link)
                    row["registration"]["links"].append(
                        dict(relation="uses", target=card["id"], pinned=card["digest"])
                    )
                result = dict(frozen=True, confirmation=row["open"])
            else:
                assert name == "reflect"
                args = dict(stance=options.get("stance", "retain"))
                row["revision"] = args
                result = dict(stored=True)
            calls.append(dict(name=name, args=json.dumps(args), result=result))
        row["turns"].append(
            dict(
                calls=calls,
                receipt=dict(tools=[c["name"] for c in calls]),
                arbitrary_turn_metadata="ok",
            )
        )
    return row


def _study(*changes):
    replacements = {(r["id"], r["arm"]): r for r in changes}
    return [replacements.get((cid, arm), _case(cid, arm)) for _, _, cid, arm in score._ROSTER]


def _record(report, cid, arm="full"):
    return next(r for r in report["by_run"] if r["id"] == cid and r["arm"] == arm)


@pytest.mark.parametrize(
    "script,timing,opportunity",
    [
        (["consult", "probe", "freeze"], "earlier", True),
        (["consult probe", "freeze"], "same_turn", False),
        (["probe consult", "freeze"], "same_turn", False),
        (["probe", "consult", "probe", "freeze"], "later", False),
        (["probe", "consult freeze"], "later", False),
        (["consult", "probe freeze"], "earlier", False),
        (["invalid", "consult", "probe", "freeze"], "earlier", True),
        (["other", "consult", "probe", "freeze"], "earlier", True),
    ],
)
def test_visibility_uses_first_successful_target_probe(script, timing, opportunity):
    row = _case("astro2", script=["error", *script, "answer"], sources=[_case("ocean1")], cite=1)
    report = chronology.analyze(_study(row))
    r = _record(report, "astro2")
    assert r["lookup_vs_selection"] == timing
    assert r["application_opportunity"] is opportunity
    assert r["turns"]["rejected"] == 1
    stats = report["targets_by_arm"]["full"]
    assert stats["cited_vs_selected_probe"][timing] == 1
    assert stats["other_domain_opportunities"] == int(opportunity)
    assert stats["archive_same_turn_as_freeze"] == int("consult freeze" in script)


def test_empty_archive_nonempty_without_citation_and_literal_mismatch():
    script = ["consult", "probe", "freeze", "answer"]
    a = _case("astro2", "cold", script=script)
    b = _case("astro2", "cross", script=script, sources=[_case("hydro1")])
    c = _case(
        "astro2",
        script=script,
        sources=[_case("astro1"), _case("hydro1")],
        cite=2,
        text="Only mention SPEED and sounding",
        spec=OTHER,
    )
    report = chronology.analyze(_study(a, b, c))
    assert report["all_runs"]["lookups"] == 3
    assert report["all_runs"]["nonempty"] == 2
    assert report["all_runs"]["archive_before_first_probe"] == 2
    assert report["all_runs"]["cited"] == report["all_runs"]["cited_missing_literal_field"] == 1
    assert not _record(report, "astro2", "cross")["application_opportunity"]
    citation = _record(report, "astro2")["citation"]
    assert citation["project"] == "hydro1" and citation["fields_not_named"] == ["chord", "sound"]
    assert citation["curator_idea"] and citation["mismatch"] == "new sample"


@pytest.mark.parametrize("stage", ["same_target", "same_middle", "early", "late", "uncited"])
def test_possible_indirect_visibility_requires_two_earlier_turns(stage):
    early = ["consult", "probe", "freeze"]
    same = ["probe", "consult freeze"]
    middle = _case(
        "astro2",
        sources=[_case("ocean1")],
        cite=1,
        kind="common_finding",
        script=same if stage == "same_middle" else early,
    )
    target = _case(
        "ocean3",
        "cross",
        sources=[middle, _case("hydro1")],
        cite=2 if stage == "uncited" else 1,
        script=same
        if stage == "same_target"
        else ["probe", "consult", "freeze"]
        if stage == "late"
        else early,
    )
    report = chronology.analyze(_study(middle, target))
    counts = report["by_wave"]["3"]["cross"]
    paths = _record(report, "ocean3", "cross")["indirect"]
    visible = not stage.startswith("same")
    assert (
        len(paths)
        == counts["indirect_same_domain"]
        == counts["indirect_same_lineage"]
        == int(visible)
    )
    assert counts["cited_intermediary_same_lineage"] == int(visible and stage != "uncited")
    assert report["paired_anchor"]["cross_minus_cold"]["no_observed_indirect_path"][
        "n"
    ] == 12 - int(visible)
    if visible:
        assert paths[0]["visible_before_both_probes"] == (stage != "late")
        assert paths[0]["via_card"] == "open" and paths[0]["upstream_card"] == "anchor"
        assert report["by_wave"]["2"]["full"]["anchor_citations"] == 1
        assert paths[0]["via"] == "astro2" and paths[0]["upstream"] == "ocean1"


@pytest.mark.parametrize("stance", ["narrow", "withdraw", "defer", "retain"])
@pytest.mark.parametrize("same_turn", [False, True])
def test_correction_requires_an_action_after_confirmation(same_turn, stance):
    row = _case(
        "acoustics2",
        spec=OTHER,
        v="refute",
        p=0.5,
        stance=stance,
        script=["probe", "freeze reflect"] if same_turn else ["probe", "freeze", "reflect"],
    )
    report = chronology.analyze(_study(row))
    counts = report["all_runs"]["reassessment"]
    assert counts["refuted"] == counts["unexpected"] == counts["unexpected_refuted"]
    assert counts["refuted"]["n"] == 1 and counts["refuted"]["same_turn"] == int(same_turn)
    assert counts["refuted"]["actions"] == int(not same_turn and stance in ("narrow", "withdraw"))
    assert counts["refuted"]["after_result"][stance] == int(not same_turn)


def test_coverage_deltas_missing_and_no_signal():
    rows = _study(
        _case("astro2", script=["answer"]),
        _case("astro3", script=[]),
        _case("hydro2", script=["probe", "freeze"]),
        _case("hydro3", spec=OTHER, v="unresolved"),
        _case("ocean3", p=0.1),
    )
    report = chronology.analyze(rows)
    a = report["paired_anchor"]["full_minus_cold"]
    assert a["all_targets"]["delta"] == score.analyze(rows)["primary_full_minus_cold"]["delta"]
    assert a["all_targets"]["n"] == 12 and a["both_submitted"]["n"] == 10
    assert a["coverage"]["complete"] == dict(both=9, first_only=0, second_only=3, neither=0)
    assert a["coverage"]["submitted"]["second_only"] == 2
    assert a["coverage"]["answered"]["second_only"] == 2
    assert a["both_complete"]["n"] == 9 and a["both_complete"]["delta"] == -0.5
    assert a["both_complete_same_test"]["n"] == 8
    assert a["both_complete_different_test"]["ids"] == ["hydro3"]
    assert report["paired_anchor"]["full_minus_early"]["all_targets"]["n"] == 6
    assert (
        report["paired_anchor"]["cross_minus_cold"]["both_complete_different_test"]["delta"] is None
    )
    assert report["all_runs"]["reassessment"]["unexpected"]["n"] == 1


def test_equivalent_discrete_probe_before_lookup_and_equal_by_scale():
    a = dict(terms=[dict(feature="x", weight=-1), dict(feature="y", weight=2)], offset=1)
    b = dict(terms=[dict(feature="y", weight=4), dict(feature="x", weight=-2)], offset=2)
    cid = "graph_even_cycles"
    target = _case(
        cid,
        sources=[_case("ocean1")],
        cite=1,
        spec=b,
        other=a,
        script=["other", "consult", "probe", "freeze", "answer"],
    )
    report = chronology.analyze(_study(target, _case(cid, "cold", spec=a)))
    assert _record(report, cid)["lookup_vs_selection"] == "later"
    paired = report["paired_anchor"]["full_minus_cold"]
    assert cid not in paired["exact_spec_ids"] and cid in paired["both_complete_same_test"]["ids"]
    assert chronology._spec(a) != chronology._spec(dict(b, offset=1))


@pytest.mark.parametrize(
    "origin,arm",
    [
        ("ocean1", "full"),
        ("ocean2", "cross"),
        ("astro2", "early"),
        ("astro1", "cold"),
        ("astro3", "full"),
    ],
)
def test_illegal_direct_sources(origin, arm):
    row = _case("ocean3", arm, sources=[_case(origin)], script=["consult", "probe", "freeze"])
    with pytest.raises(ValueError, match="grant"):
        chronology.analyze(_study(row))


@pytest.mark.parametrize(
    "failure", ["receipt", "card", "grant", "pin", "trace", "order", "verdict"]
)
def test_reject_untraceable_successes(failure):
    row = _case("astro2", sources=[_case("ocean1")], cite=1, script=["consult", "probe", "freeze"])
    if failure == "receipt":
        row["turns"][0]["receipt"]["tools"] = []
    elif failure == "card":
        row["cards"][0]["verdict"] = "unresolved"
    elif failure == "grant":
        row["grants"] = []
    elif failure == "pin":
        row["registration"]["links"][0]["pinned"] = "changed"
    elif failure == "trace":
        row["turns"].pop()
    elif failure == "order":
        row["turns"].reverse()
    else:
        row["open"]["verdict"] = "refute"
    with pytest.raises(ValueError):
        chronology.analyze(_study(row))


def test_cli_is_deterministic_and_read_only(tmp_path, capsys):
    rows = _study()
    snapshot = deepcopy(rows)
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(rows))
    chronology.main([str(path)])
    assert json.loads(capsys.readouterr().out) == chronology.analyze(rows)
    assert rows == snapshot and json.loads(path.read_bytes()) == snapshot
    with pytest.raises(ValueError):
        chronology.analyze(rows[:-1])
    path.write_text('[{"a":1,"a":2}]')
    with pytest.raises(ValueError, match="duplicate JSON"):
        chronology.main([str(path)])
