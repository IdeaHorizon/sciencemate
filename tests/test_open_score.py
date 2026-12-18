"""Synthetic scoring examples. No real project inputs or model calls."""

from __future__ import annotations

import json
from copy import deepcopy
from hashlib import sha256

import pytest

from benchmarks.open_science import score


def receipt(cid, verdict="support"):
    return dict(
        verdict=verdict,
        method="test only",
        summary="test",
        source=sha256(cid.encode()).hexdigest(),
        n=50,
    )


@pytest.fixture
def rows():
    result = []
    for w, domain, cid, arm in score._ROSTER:
        spec = dict(x="A", y="B", by="none", stat="rank", direction="positive")
        p = {"cold": 0.25, "full": 0.75, "early": 0.625, "cross": 0.5}[arm]
        result.append(
            dict(
                id=cid,
                domain=domain,
                wave=w,
                arm=arm,
                plan=dict(spec=spec, anchor_p=p, probability=0.7),
                open=receipt(cid),
                anchor=receipt(cid),
                read=False,
                bridge=None,
                revision=dict(stance="retain"),
                final="test report",
                probes=[dict(spec=spec, result=dict(verdict="support", summary="exploration"))],
                tokens=31,
            )
        )
    return result


def choose(rows, cid, arm):
    return next(r for r in rows if r["id"] == cid and r["arm"] == arm)


def answer(rows, cid, verdict):
    for row in rows:
        if row["id"] == cid:
            row["anchor"]["verdict"] = verdict


def missing(row):
    row.update(plan=None, revision=None, open=None, final=None)


def analog(domain):
    return dict(from_domain=domain, roles="xx", mismatch="yy", target_test="zz")


def test_paired_independent_unit_and_direction(rows):
    snapshot = deepcopy(rows)
    audit = score.analyze(rows)
    assert rows == snapshot
    assert (audit["projects"], audit["runs"], audit["targets"]) == (18, 48, 12)
    primary = audit["primary_full_minus_cold"]
    assert primary["n"] == 12 and primary["delta"] == -0.50
    assert primary["helped"] == primary["wrong_to_right"] == 12
    assert primary["arms"]["full"]["brier"] == 0.0625
    assert primary["arms"]["cold"]["brier"] == 0.5625
    assert primary["arms"]["cold"]["confidence"] == 0.75
    assert all(v["n"] == 2 for v in primary["by_domain"].values())
    assert len(primary["paired_deltas"]) == 12
    assert all(n["n"] == 6 for n in primary["by_wave"].values())
    second = audit["secondary"]
    assert second["cross_minus_cold"]["delta"] == -0.3125
    assert second["cross_minus_cold"]["arms"]["cross"]["submitted_ties"] == 12
    assert second["cross_minus_cold"]["arms"]["cross"]["directional_accuracy"] is None
    assert second["full_minus_early"]["n"] == 6
    assert list(second["full_minus_early"]["by_wave"]) == ["3"]
    assert second["full_minus_early"]["delta"] == 0.25**2 - 0.375**2
    assert audit["neutral"]["brier"] == 0.25
    assert audit["open_diagnostics"]["all_runs"]["known_tokens"] == 48 * 31


def test_same_domain_prior_full_only_no_shared_lineage(rows):
    answer(rows, "astro1", "refute")
    answer(rows, "ocean1", "refute")
    answer(rows, "ocean3", "refute")
    rows[0]["open"]["verdict"] = "support"
    for r in rows:
        r["lineage"] = score._group(r["id"])
    data = score.analyze(rows)["projects_by_id"]

    def rate(cid):
        return data[cid]["forecasts"]["history"]["p"]

    assert rate("astro1") == 0.5
    assert rate("astro2") == 1 / 3
    assert rate("astro3") == 0.5
    assert rate("acoustics3") == 0.75
    assert rate("ocean2") == 1 / 3
    assert rate("ocean3") == 2 / 3
    assert data["ocean3"]["history_ids"] == ["ocean2"]
    assert data["astro3"]["history_ids"] == ["astro1", "astro2"]
    for r in rows:
        if r["id"] == "ocean3":
            r["lineage"] = "new-mooring"
    with pytest.raises(ValueError, match="lineage"):
        score.analyze(rows)


def test_loss_harm_is_not_the_same_as_a_hit_change(rows):
    answer(rows, "astro2", "refute")
    choose(rows, "astro3", "full")["plan"]["anchor_p"] = 0.25
    choose(rows, "acoustics3", "full")["plan"]["anchor_p"] = 0.125
    y = score.analyze(rows)["primary_full_minus_cold"]
    assert (y["helped"], y["harmed"], y["tied"]) == (9, 2, 1)
    assert (y["right_to_wrong"], y["wrong_to_right"]) == (1, 9)
    assert y["by_domain"]["astronomy"]["delta"] == 0.25
    assert y["leave_one_domain_out"]["acoustics"] == (-0.5 * 8 + 0.5) / 10


def test_missing_submissions_do_not_disappear(rows):
    missing(choose(rows, "astro2", "full"))
    missing(choose(rows, "acoustics3", "cold"))
    row = score.analyze(rows)
    paired = row["primary_full_minus_cold"]
    assert paired["n"] == 12 and paired["both_submitted"]["n"] == 10
    assert paired["both_submitted"]["delta"] == -0.5
    assert paired["arms"]["full"]["missing"] == 1
    assert paired["arms"]["cold"]["missing"] == 1
    assert paired["arms"]["cold"]["hits"] == 1
    assert paired["arms"]["cold"]["submitted_accuracy"] == 0
    assert paired["arms"]["full"]["brier"] == (0.25 + 11 * 0.0625) / 12
    assert row["open_diagnostics"]["all_runs"]["plans"] == 46
    assert row["open_diagnostics"]["all_runs"]["final_answers"] == 46


def test_unresolved_has_distinct_sensitivity_and_history(rows):
    answer(rows, "astro1", "unresolved")
    answer(rows, "astro2", "unresolved")
    result = score.analyze(rows)
    primary = result["primary_full_minus_cold"]
    assert primary["n"] == 12 and primary["harmed"] == 1
    assert primary["drop_unresolved"]["n"] == 11
    assert primary["drop_unresolved"]["delta"] == -0.5
    assert result["projects_by_id"]["astro3"]["forecasts"]["history"]["p"] == 0.25
    history = result["secondary"]["full_minus_history"]["drop_unresolved"]
    assert history["arms"]["history"]["n"] == 11
    expected = (0.25 + 6 / 9 + 4 / 16) / 11  # astro3, five wave 2 plus ocean3, four remaining
    assert history["arms"]["history"]["brier"] == pytest.approx(expected)


def test_all_unresolved_and_missing_emit_valid_json(rows):
    for row in rows:
        row["anchor"]["verdict"] = "unresolved"
        missing(row)
    result = score.analyze(rows)
    primary = result["primary_full_minus_cold"]
    assert primary["n"] == 12 and primary["tied"] == 12 and primary["delta"] == 0
    assert primary["arms"]["cold"]["missing"] == 12
    for subset in ("drop_unresolved", "both_submitted"):
        assert primary[subset]["delta"] is None and primary[subset]["n"] == 0
    assert result["open_diagnostics"]["all_runs"]["revisions"]["missing"] == 0
    json.dumps(result, allow_nan=False)


def test_open_diagnostics_do_not_change_primary(rows):
    before = score.analyze(rows)
    changed = choose(rows, "astro2", "full")
    changed["open"].update(verdict="refute", statistic=-0.18)
    changed["plan"]["probability"] = 0.5
    changed.update(read=True, revision=dict(stance="narrow"))
    other = choose(rows, "graph_odd_cycles", "cross")
    other["open"].update(informative=False)
    other["revision"] = None
    other["plan"]["probability"] = 0.1
    other["probes"].append(dict(spec=None, result=None))
    choose(rows, "astro3", "cold")["open"].update(verdict="unresolved", statistic=None)
    result = score.analyze(rows)
    assert result["primary_full_minus_cold"] == before["primary_full_minus_cold"]
    counts = result["open_diagnostics"]["all_runs"]
    assert counts["reads"] == 1 and counts["declared_bridges"] == 0
    assert counts["unexpected"] == 2 and counts["invalid_probes"] == 1
    assert counts["revisions_on_refutation"]["narrow"] == 1
    assert counts["revisions_on_unexpected"]["missing"] == 1
    assert counts["matched_probe_support_to_refute"] == 1
    assert counts["empirical"]["unresolved"] == counts["empirical"]["near_threshold"] == 1
    assert counts["discrete"]["uninformative_support"] == 1


@pytest.mark.parametrize("timing", [0, 1])
def test_fetched_and_cited_are_distinct_from_read(rows, timing):
    r = choose(rows, "hydro2", "cross")
    card = dict(id="abc", digest="def", contract=dict(domain="astronomy"))
    reg = dict(links=[dict(relation="uses", target="abc", pinned="def")])
    r.update(read=True, bridge=analog("astronomy"), cards=[card], registration=reg, at_probe=timing)
    other = choose(rows, "astro3", "full")
    other.update(read=True, bridge=analog("astronomy"))
    counts = score.analyze(rows)["open_diagnostics"]["all_runs"]
    assert counts["reads"] == counts["declared_bridges"] == 2
    assert counts["other_domain_bridges"] == counts["cited_cards_fetched"] == 1
    assert counts["cited_after_target_probe"] == timing
    assert counts["cited_before_target_probe"] == 1 - timing
    card["digest"] = "stale"
    assert score.analyze(rows)["open_diagnostics"]["all_runs"]["cited_cards_fetched"] == 0


@pytest.mark.parametrize(
    "invalid",
    [
        lambda rows: rows.pop(),
        lambda rows: rows.append(rows[-1]),
        lambda rows: rows.insert(2, rows.pop(1)),
        lambda rows: rows.__setitem__(5, rows[0]),
        lambda rows: rows[0].update(wave=True),
        lambda rows: rows[0].update(read=1),
        lambda rows: rows[0].update(tokens=False),
        lambda rows: rows[0].update(tokens=-7),
        lambda rows: rows[0].update(domain="new"),
        lambda rows: rows[0].update(id="typo"),
        lambda rows: rows[0].update(arm="early"),
        lambda rows: rows[0].update(revision=dict(stance="pretend")),
        lambda rows: rows[6].update(read=True, bridge=analog("acoustics")),
        lambda rows: rows[7].update(read=True, bridge=analog("astronomy")),
        lambda rows: rows[6].update(at_probe=-1),
        lambda rows: rows[0].pop("final"),
        lambda rows: rows[0].update(open=None),
        lambda rows: rows[0].update(plan=None),
        lambda rows: rows[0].update(final={}),
        lambda rows: rows[0]["plan"].update(anchor_p=False),
        lambda rows: rows[0]["plan"].update(anchor_p=1.1),
        lambda rows: rows[0]["plan"].pop("probability"),
        lambda rows: rows[0].update(extra=dict(p=float("nan"))),
        lambda rows: rows[0].update(extra=float("inf")),
        lambda rows: rows[0]["anchor"].update(verdict="new"),
        lambda rows: rows[6]["anchor"].update(verdict="refute"),
        lambda rows: rows[0]["open"].pop("source"),
        lambda rows: rows[0]["open"].update(n=49),
        lambda rows: rows[0]["open"].update(source="f" * 64),
        lambda rows: rows[0]["open"].update(statistic=None),
        lambda rows: rows[0].update(probes=[]),
        lambda rows: rows[0]["probes"][0].pop("spec"),
        lambda rows: rows[0]["probes"][0].pop("result"),
        lambda rows: rows[0]["probes"][0].update(result=None),
    ],
)
def test_invalid_receipts_rejected_before_any_scoring(rows, invalid, monkeypatch):
    invalid(rows)
    monkeypatch.setattr(score, "_projects", lambda *_: pytest.fail("scored before validating"))
    with pytest.raises(ValueError):
        score.analyze(rows)


def test_offline_cli_and_duplicate_key(rows, tmp_path, capsys):
    path = tmp_path / "results.json"
    path.write_text(json.dumps(rows))
    score.main([str(path)])
    assert json.loads(capsys.readouterr().out) == score.analyze(rows)
    path.write_text(
        path.read_text().replace('"anchor_p": 0.75', '"anchor_p": 0.9, "anchor_p": 0.75', 1)
    )
    with pytest.raises(ValueError, match="duplicate JSON key"):
        score.main([str(path)])
    assert capsys.readouterr().out == ""
