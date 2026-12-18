"""Independent acceptance tests for the lifecycle of host-checked research cases.

All cases here are synthetic. Each verifier deliberately returns a known answer:
we test the framework's treatment of those answers, not a real verifier's quality.
Run with OPEN_SCIENCE_LOAD=1024 for the larger multi-project trial.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from threading import Barrier

import pytest

from core import inquiry
from core.research_learning import digest, encode
from core.science_graph import Graph
from tests.test_daily_learning import project

SCOPE = dict(instrument="bench", channel=1)
SPEC = dict(population="pair", relation="same")
QUERY = dict(domain="materials", protocol="audit-v1", scope=SCOPE, mode="observation")
PLAN = dict(
    question="Do the two labels coincide?",
    claim="Both channels agree.",
    rival="The second channel reverses the labels.",
    falsifier="Find an unequal pair.",
    spec=SPEC,
    probability=0.7,
)
DENIED = (PermissionError, ValueError)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    monkeypatch.delenv("HARNESS_FRAMEWORK_PROJECTS_HOME", raising=False)
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "inquiry-test")

    def workspace(name):
        st = project(tmp_path, name)
        st.actor_id = "a"
        g = Graph(st)
        assert g.book.path.resolve().is_relative_to(tmp_path.resolve())
        return g

    return workspace


def _register(g, key="plan", **options):
    return inquiry.register(g, key=key, **deepcopy(dict(QUERY, plan=PLAN) | options))


def _survey(g, **options):
    return inquiry.survey(g, **deepcopy(dict(QUERY, spec=SPEC) | options))


def _report(verdict):
    left, right = {
        "support": ("a", "a"),
        "refute": ("a", "b"),
        "unresolved": ("a", "missing"),
    }[verdict]
    return dict(
        verdict=verdict,
        summary=f"Pair of labels {left} and {right}.",
        method="Compare the two recorded labels.",
        witness=dict(left=left, right=right),
    )


def _certify(g, plan, verdict="support", family="site-a", sample="sample-a", **options):
    def primary(spec):
        assert spec == SPEC
        return _report(verdict)

    def reference(spec):
        assert spec == SPEC
        return _report(verdict)

    return inquiry.certify(
        g,
        **(
            dict(
                registration=plan["id"],
                expected_digest=plan["digest"],
                lineage=family,
                source=digest(sample),
                measure=primary,
                reference=reference,
                notify=False,
            )
            | options
        ),
    )


def _share(src, dst, row, **options):
    return src.grant(
        dst,
        row["id"],
        expected_digest=row["digest"],
        actor="operator",
        authorize=lambda actor, source, recipient: (
            actor == "operator"
            and source["id"] == row["id"]
            and source["digest"] == row["digest"]
            and source["owner"] == src.owner
            and recipient["owner"] == dst.owner
            and source["operation"] == ("revoke" if options.get("revoke") else "grant")
        ),
        **options,
    )


def _child(g, parent):
    return g.record(
        dict(
            kind="problem",
            title="Check a fresh pair",
            statement="Is the same pattern present on a second instrument?",
            links=[dict(relation="requires", target=parent["id"])],
        )
    )


def _counts(view):
    return {k: view[k] for k in ("independent", "support", "refute", "unresolved")}


def test_frozen_plan_must_be_owned_and_verified(lab):
    src, dst = lab("source"), lab("reader")
    plan = _register(src)
    with pytest.raises(DENIED):
        _register(src, plan=dict(PLAN, probability=0.02))
    with pytest.raises(DENIED):
        _certify(dst, plan)
    with pytest.raises(DENIED):
        _certify(src, plan, expected_digest=digest("old"))
    with pytest.raises(DENIED):
        _certify(src, plan, reference=lambda spec: _report("refute"))
    with pytest.raises(DENIED):
        _certify(src, plan, source="not-a-receipt")
    with pytest.raises(DENIED):
        _certify(src, plan, measure=lambda spec: dict(_report("support"), verdict="proved"))
    assert _survey(src)["independent"] == _survey(dst)["independent"] == 0
    assert src.get(plan["id"])["digest"] == plan["digest"]
    with pytest.raises(DENIED):
        _certify(Graph(src.state, read_only=True), plan)
    _certify(src, plan)
    assert _survey(src)["support"] == 1


def test_finite_refutation_needs_a_witness(lab):
    src = lab("bounded")
    plan = _register(src, mode="finite")
    with pytest.raises(DENIED):
        _certify(
            src,
            plan,
            "refute",
            measure=lambda spec: dict(_report("refute"), witness={}),
            reference=lambda spec: dict(_report("refute"), witness={}),
        )
    assert _survey(src, mode="finite")["independent"] == 0
    _certify(src, plan, "refute")
    result = _survey(src, mode="finite")
    assert result["refute"] == result["independent"] == 1
    assert not _survey(src)["independent"]


@pytest.mark.parametrize("mode", ["observation", "finite", "document"])
def test_protocol_purpose_and_typed_scope_are_part_of_the_question(lab, mode):
    src = lab("typed")
    plan = _register(src, mode=mode)
    _certify(src, plan)
    assert _survey(src, mode=mode)["independent"] == 1
    for override in (
        dict(domain="linguistics"),
        dict(protocol="audit-v2"),
        dict(mode="finite" if mode == "document" else "document"),
        dict(scope=dict(SCOPE, channel=True)),
        dict(scope=dict(SCOPE, channel="1")),
        dict(spec=dict(SPEC, relation="different")),
    ):
        query = {"mode": mode} | override
        assert not _survey(src, **query)["independent"]


def test_same_source_contradiction_is_not_independent_replication(lab):
    a, b, dst = lab("original"), lab("copy"), lab("target")
    _share(a, dst, _certify(a, _register(a)))
    summary = _survey(dst, save=True)
    _share(b, dst, _certify(b, _register(b), "refute", family="another-site"))
    disputed = _survey(dst)
    assert disputed["status"] == "disputed"
    assert disputed["independent"] <= 1
    assert not dst.get(summary["id"])


def test_connected_source_labels_collapse_transitively(lab):
    dst = lab("reader")
    for i, (family, sample) in enumerate([("a", 1), ("a", 2), ("b", 2), ("b", 3), ("c", 4)]):
        src = lab(f"origin{i}")
        _share(src, dst, _certify(src, _register(src), "support", family, sample))
    assert _counts(_survey(dst)) == dict(independent=2, support=2, refute=0, unresolved=0)


def test_actor_expiry_and_reauthorization_never_reactivate_an_old_derivative(lab, monkeypatch):
    src, dst, third = lab("one"), lab("two"), lab("three")
    peer = copy(dst.state)
    peer.actor_id = "b"
    other = Graph(peer)
    row = _certify(src, _register(src))
    deadline = time.time() + 300
    _share(src, dst, row, expires=deadline)
    summary = _survey(dst, save=True)
    child = _child(dst, summary)
    assert dst.get(child["id"])
    assert not other.get(row["id"]) and not _survey(other)["independent"]
    assert not other.get(summary["id"])
    assert not other.get(child["id"])
    assert not other.history(summary["id"])
    for item in [row, dst.get(summary["id"]), child]:
        with pytest.raises(DENIED):
            _share(dst, third, item)
    assert not _survey(third)["independent"]
    monkeypatch.setattr(time, "time", lambda: deadline)
    assert not _survey(dst)["independent"]
    for item in [row, summary, child]:
        assert not dst.get(item["id"])
    _share(src, dst, row)
    assert dst.get(row["id"])
    assert not dst.get(summary["id"]) and not dst.get(child["id"])
    again = _survey(dst, save=True)
    assert again["id"] == summary["id"]
    assert not dst.get(child["id"])


def test_new_opposing_evidence_invalidates_prior_conclusions_only_after_grant(lab):
    dst, a, b = lab("reader"), lab("a"), lab("b")
    _share(a, dst, _certify(a, _register(a)))
    source = _survey(dst, save=True)
    child = _child(dst, source)
    alt = _certify(b, _register(b), "refute", "b", "other")
    assert dst.get(source["id"]) and dst.get(child["id"])
    _share(b, dst, alt)
    assert not dst.get(source["id"]) and not dst.get(child["id"])
    assert _survey(dst)["status"] == "conflict"
    conflicting = _survey(dst, save=True)
    assert conflicting["id"] == source["id"] and dst.get(conflicting["id"])
    _share(b, dst, alt, revoke=True)
    assert not dst.get(conflicting["id"]) and not dst.get(child["id"])
    assert _survey(dst)["support"] == _survey(dst)["independent"] == 1


def test_concurrent_correction_requires_an_exact_prior_and_fresh_grant(lab):
    src, dst = lab("source"), lab("target")
    plan = _register(src)
    initial = _certify(src, plan)
    _share(src, dst, initial)
    pinned = _survey(dst, save=True)
    for options in ({}, dict(prior=digest("stale"))):
        with pytest.raises(DENIED):
            _certify(src, plan, "refute", **options)
    ready = Barrier(2, timeout=10)

    def replace(verdict):
        ready.wait()
        try:
            return _certify(src, plan, verdict, prior=initial["digest"])
        except ValueError:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(replace, ["refute", "unresolved"]))
    (winner,) = [r for r in results if r is not None]
    assert winner["id"] == initial["id"] and winner["revision"] == initial["revision"] + 1
    assert not dst.get(initial["id"]) and not dst.get(pinned["id"])
    assert not _survey(dst)["independent"]
    with pytest.raises(DENIED):
        _share(src, dst, initial)
    _share(src, dst, winner)
    now = _survey(dst)
    assert now["independent"] == 1 and now["support"] == 0
    assert not dst.get(pinned["id"])
    src.withdraw(winner["id"], expected_digest=winner["digest"])
    assert not _survey(dst)["independent"]


def test_many_authorized_cases_collapse_before_presentation_and_revocation(lab):
    size = int(os.getenv("OPEN_SCIENCE_LOAD", "16"))
    assert size >= 16 and size % 4 == 0
    dst = lab("hub")
    started = time.perf_counter()
    donors = []
    families = size // 4
    verdicts = [
        "refute" if i == 0 else "unresolved" if i % 5 == 0 else "support" for i in range(families)
    ]
    expected = dict(
        independent=families,
        support=verdicts.count("support"),
        refute=1,
        unresolved=verdicts.count("unresolved"),
    )
    audit = dict(projects=size, unique_sources=size // 2, groups=families, reads=[])

    def check(label):
        before = time.perf_counter()
        report = _survey(dst)
        audit["reads"].append(
            dict(phase=label, ms=round(1000 * (time.perf_counter() - before), 2), **_counts(report))
        )
        return report

    for i in range(size):
        src = lab(f"site{i}")
        family = i // 4
        sample = i // 2
        plan = _register(src)
        note = (verdicts[family], f"cluster-{family}", sample)
        row = _certify(src, plan, *note)
        duplicate = _certify(src, plan, *note)
        assert duplicate["id"] == row["id"]
        assert duplicate["digest"] == row["digest"]
        assert duplicate["revision"] == row["revision"] == 1
        assert not dst.get(row["id"])
        _share(src, dst, row)
        donors.append((src, row))

    audit["load_seconds"] = round(time.perf_counter() - started, 3)
    # The only refuting cluster is now older than every supporting cluster.
    assert len(dst.search(kind="evidence", limit=3)) == 3
    assert _counts(check("all")) == expected
    summary = _survey(dst, save=True)
    assert summary["status"] == "conflict"
    child = _child(dst, summary)
    stable = _survey(dst, save=True)
    assert stable["id"] == summary["id"] and stable["digest"] == summary["digest"]
    assert dst.get(child["id"])
    for phase, residues in enumerate([{1, 3}, {2}, {0}]):
        for index, (src, row) in enumerate(donors):
            if index % 4 in residues:
                _share(src, dst, row, revoke=True)
                assert not dst.get(row["id"]) and src.get(row["id"])
        view = check(f"withdraw-{phase}")
        assert not dst.get(summary["id"]) and not dst.get(child["id"])
        if phase < 2:
            assert _counts(view) == expected
            assert view["status"] == "conflict"
            renewed = _survey(dst, save=True)
            assert renewed["id"] == summary["id"]
            assert renewed["digest"] != summary["digest"]
            assert not dst.get(child["id"])
            summary = renewed
        else:
            assert all(value == 0 for value in _counts(view).values())
            assert not dst.search(kind="evidence")
    with dst.book.transaction() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("SELECT count(*) FROM science_grants").fetchone()[0]
        audit["heads"] = db.execute("SELECT count(*) FROM science_heads").fetchone()[0]
        audit["events"] = db.execute("SELECT count(*) FROM events").fetchone()[0]
        for src, row in donors:
            assert (
                db.execute(
                    "SELECT rev FROM science_heads WHERE owner=? AND id=?", (src.owner, row["id"])
                ).fetchone()[0]
                == 1
            )
    audit.update(
        duplicate_certifications=size,
        grants=size,
        revocations=size,
        counterexamples=1,
        elapsed_seconds=round(time.perf_counter() - started, 3),
        sqlite_bytes=dst.book.path.stat().st_size,
    )
    if os.getenv("OPEN_SCIENCE_LOAD"):
        print("INQUIRY_AUDIT " + encode(audit))


@pytest.mark.parametrize("same_sample", [True, False])
def test_unresolved_sibling_never_cancels_a_verified_finite_counterexample(lab, same_sample):
    dst, a, b, c = lab("reader"), lab("witness"), lab("partial"), lab("other")
    for g, sign, lineage, sample in (
        (a, "refute", "collections", 1),
        (b, "unresolved", "collections", 1 if same_sample else 2),
        (c, "support", "different", 3),
    ):
        finding = _certify(g, _register(g, mode="finite"), sign, lineage, sample)
        _share(g, dst, finding)
        result = _survey(dst, mode="finite")
        assert result["status"] == "counterexample" and result["refute"] == 1
    assert result["support"] == 1 and result["independent"] == 2


def test_actors_are_authorization_boundaries_but_not_independent_projects(lab):
    original, dst = lab("original"), lab("recipient")
    second_state = copy(original.state)
    second_state.actor_id = "second"
    peer = Graph(second_state)
    for i, g in enumerate((original, peer)):
        finding = _certify(g, _register(g), family=f"instrument-{i}", sample=i)
        assert not (original if i else peer).get(finding["id"])
        _share(g, dst, finding)
    assert _counts(_survey(dst)) == dict(independent=1, support=1, refute=0, unresolved=0)


@pytest.mark.parametrize("mode", ["document", "proof"])
def test_non_numeric_check_requires_a_witness_for_either_direction(lab, mode):
    src = lab("case")
    plan = _register(src, mode=mode)
    for sign in ("support", "refute"):
        with pytest.raises(DENIED):
            _certify(
                src,
                plan,
                measure=lambda spec, sign=sign: dict(_report(sign), witness={}),
                reference=lambda spec, sign=sign: dict(_report(sign), witness={}),
            )
    _certify(src, plan, "unresolved")
    assert _survey(src, mode=mode)["unresolved"] == 1


def test_host_rechecks_authority_after_computation_and_uses_private_spec_copies(lab):
    src = lab("one")
    plan = _register(src)

    def measure(spec):
        assert spec == SPEC
        spec["relation"] = "different"
        return _report("support")

    def reference(spec):
        assert spec == SPEC
        src.withdraw(plan["id"], expected_digest=plan["digest"])
        return _report("support")

    with pytest.raises(DENIED):
        _certify(src, plan, measure=measure, reference=reference)
    assert not _survey(src)["independent"]
    assert not src.get(plan["id"])


def test_bridged_conjecture_cannot_export_its_sources(lab):
    a, b, c = lab("source"), lab("new-domain"), lab("unrelated")
    source = _certify(a, _register(a))
    role = "A private role mapping from channel sign to textual polarity."
    bridge = dict(
        source=source["id"],
        digest=source["digest"],
        roles=role,
        mismatch="Wording may conceal the author's stance.",
        target_test="Test pairwise agreement in a separate passage.",
    )

    def adopt(**changes):
        return _register(b, domain="linguistics", mode="document", bridge=bridge | changes)

    with pytest.raises(DENIED):
        adopt()
    _share(a, b, source)
    with pytest.raises(DENIED):
        adopt(digest=digest("invented"))
    with pytest.raises(DENIED):
        adopt(mismatch="")
    proposal = adopt()
    assert _survey(b, domain="linguistics", mode="document")["independent"] == 0
    with pytest.raises(DENIED):
        _share(b, c, proposal)
    attained = _certify(b, proposal, "refute", "passages", "document")
    _share(b, c, attained)
    assert _survey(c, domain="linguistics", mode="document")["refute"] == 1
    assert not _survey(c)["independent"]
    visible = encode(c.get(attained["id"]))
    assert role not in visible and source["id"] not in visible and proposal["id"] not in visible
    _share(a, b, source, revoke=True)
    assert not b.get(proposal["id"])
    assert c.get(attained["id"])
    _share(a, b, source)
    assert not b.get(proposal["id"])
    with pytest.raises(DENIED):
        _certify(b, proposal, "support", prior=attained["digest"])


@pytest.mark.parametrize("scope", [{}, {"x": None}, {"x": "?"}, {"x": "unknown"}, {"x": "未知"}])
def test_unknown_scope_cannot_turn_into_a_shared_comparison(lab, scope):
    g = lab("case")
    with pytest.raises(DENIED):
        _register(g, scope=scope)
    with pytest.raises(DENIED):
        _survey(g, scope=scope)
    assert not g.search()


def test_refresh_of_one_unshown_grant_invalidates_the_entire_assessment(lab):
    """A display limit must not turn a changed evidence set into the same decision."""
    reader = lab("main")
    _certify(reader, _register(reader), sample="local")
    donors = []
    for i in range(8):
        src = lab(f"repeat{i}")
        case = _certify(src, _register(src), "refute", f"line-{i}", i)
        _share(src, reader, case)
        donors.append((src, case))
    [original] = inquiry.pending(reader)
    before = original["result"]
    assert before["status"] == "conflict" and before["omitted"] > 0
    src, case = next((g, row) for g, row in donors if row["id"] not in before["examples"])
    _share(src, reader, case, revoke=True)
    _share(src, reader, case)
    [current] = inquiry.pending(reader)
    assert _counts(before) == _counts(current["result"])
    assert before["examples"] == current["result"]["examples"]
    assert before["digest"] != current["result"]["digest"]
    arguments = dict(
        registration=original["registration"],
        expected_digest=original["expected_digest"],
        finding_digest=original["finding_digest"],
        stance="narrow",
        reason="Only the original pair agrees.",
        boundary="One instrument.",
        next_test="Repeat with independently transcribed labels.",
        revision=original["revision"],
    )
    with pytest.raises(DENIED):
        inquiry.reflect(reader, assessment_digest=before["digest"], **arguments)
    assert inquiry.pending(reader) == [current]
    note = inquiry.reflect(reader, assessment_digest=current["result"]["digest"], **arguments)
    assert note["assessment"] == current["result"]
    assert not inquiry.pending(reader)
