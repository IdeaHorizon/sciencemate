from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from core.research_assets import Grid, Protocol, check_reuse, ledger_reader, register
from core.research_learning import Notebook
from core.state import State


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    return State.new("analysis", tmp_path / "runs", project_id="A")


def finding(b, *, rev=0, text="measured", direction="supports", lineage="original"):
    return b.revise(
        "decay",
        lineage,
        expected=rev,
        finding=text,
        direction=direction,
        conditions={"units": "day"},
        source="series@1",
    )


def test_same_source_concurrent_writes_and_counterevidence(state):
    b = Notebook(state)
    with ThreadPoolExecutor(max_workers=10) as pool:
        receipts = list(pool.map(lambda _: finding(b), range(100)))
    assert sum(r["changed"] for r in receipts) == 1
    assert b.retrieve("decay", {})["records"] == []
    assert b.retrieve("decay", {"units": "hour"})["records"] == []
    lead = b.retrieve("decay", {"units": "day"})["records"][0]
    assert lead["use"] == "review_only" and not lead["eligible"]
    with pytest.raises(ValueError, match="stale"):
        finding(b, text="modified")
    finding(b, text="corrected", rev=1)
    finding(b, lineage="second", direction="refutes")
    result = b.retrieve("decay", {"units": "day"}, limit=1)
    assert result["status"] == "conflict" and result["independent"] == 1
    assert result["contributions"] == 2
    assert result["records"][0]["direction"] == "refutes"
    assert not any(i["eligible"] for i in b.retrieve("decay", {"units": "day"})["records"])


def test_explicit_transfer_cas_retraction_and_tenant(state):
    a = Notebook(state)
    b = Notebook(State.new("analysis", state.root.parent, project_id="B"))
    other = Notebook(State.new("analysis", state.root.parent, project_id="B", tenant_id="org"))
    branch = Notebook(replace(state, project_worktree=state.root))
    cond = {"units": "day"}
    key = finding(a)["digest"]
    assert b.retrieve("decay", cond)["independent"] == 0
    assert branch.retrieve("decay", cond)["records"] == []

    def give(target, receipt, allow=True, revoke=False):
        a.share(
            target,
            "decay",
            "original",
            expected_digest=receipt,
            actor="owner",
            authorize=lambda *args: allow,
            revoke=revoke,
        )

    with pytest.raises(PermissionError):
        give(other, key)
    with pytest.raises(PermissionError):
        give(b, key, allow=False)
    give(b, key)
    assert b.retrieve("decay", cond)["independent"] == 1
    key2 = finding(a, rev=1, text="contradicted", direction="refutes")["digest"]
    assert b.retrieve("decay", cond)["records"] == []
    with pytest.raises(ValueError):
        give(b, key)
    give(b, key2)
    assert not b.retrieve("decay", cond)["records"][0]["eligible"]
    give(b, key2, revoke=True)
    assert b.retrieve("decay", cond)["records"] == []
    withdrawal = finding(a, rev=2, direction="withdrawn")
    with pytest.raises(ValueError):
        give(b, withdrawal["digest"])


def test_forecast_is_frozen_and_unknown_is_not_failure(state):
    b = Notebook(state)
    params = dict(question="Q", choice="A", alternative="B", falsifier="measurement")
    b.decide("d", probability=0.8, **params)
    with pytest.raises(ValueError):
        b.decide("d", probability=0.2, **params)
    with pytest.raises(ValueError):
        b.decide("bad", probability=float("nan"), **params)
    with pytest.raises(ValueError):
        b.use("d", family="lag", revision="r1", stage="verified")
    with pytest.raises(ValueError):
        b.use("d", family="lag", revision="r1", stage="applied")
    kwargs = dict(family="lag", revision="r1", stage="applied", action="filter", output="trace")
    assert b.use("d", **kwargs) and not b.use("d", **kwargs)
    outcome = b.settle("d", checker="independent", output="trace", passed=None, observed=True)
    assert outcome["brier"] == pytest.approx(0.04)
    assert outcome["passed"] is None and outcome["measured"] is None
    with pytest.raises(ValueError):
        b.settle("d", checker="independent", output="trace", passed=True)


@pytest.fixture
def proto():
    return Protocol(
        ("a", "b"), "code", "py", "params", "seed", Grid(0, 100, 2, "hour"), ("T:K", "p:Pa"), "mean"
    )


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ({"inputs": ("b", "a")}, "inputs"),
        ({"code": "new"}, "code"),
        ({"seed": "2"}, "seed"),
        ({"environment": "wrong"}, "environment"),
        ({"grid": Grid(2, 102, 2, "hour")}, "range"),
        ({"grid": Grid(0, 100, 1, "hour")}, "resolution"),
        ({"grid": Grid(1, 97, 4, "hour")}, "offset"),
        ({"grid": Grid(0, 100, 4, "day")}, "unit"),
        ({"variables": ("T:C",)}, "unavailable_observable"),
    ],
)
def test_incompatible_inputs_refused_before_read(proto, patch, reason):
    m = register("series", b"real", proto)
    result, data = check_reuse(
        m,
        replace(proto, **patch),
        "reanalysis",
        authorized_read=lambda _: pytest.fail(),
        expected=m.fingerprint,
    )
    assert result["reason"] == reason and data is None


def test_real_ledger_frozen_version_only(tmp_path, proto):
    from tests.test_small_delegation_inputs import parent

    state = parent(tmp_path)
    record = state.save_artifact("analysis_report", "sample", "0,3\n2,4")
    key = record["id"]
    state.mark_frozen(key)
    head = state._worktree_store().head(key)
    read = ledger_reader(state, key, head.version)
    ref = f"{key}@{head.version}"
    m = register(ref, read(ref), proto)
    result, body = check_reuse(m, proto, "exact", authorized_read=read, expected=m.fingerprint)
    assert result["decision"] == "exact" and body == b"0,3\n2,4"
    with pytest.raises(PermissionError):
        state._worktree_store().retire(
            key, reason="retracted", by_run=state.run_id, by_node=state.node_type
        )
    stale = ledger_reader(state, key, head.version + 1)
    assert (
        check_reuse(m, proto, "exact", authorized_read=stale, expected=m.fingerprint)[0]["reason"]
        == "unavailable"
    )


def test_reuse_cost_boundary(proto):
    m = register("series", b"data", proto, allowed=("exact", "resume", "reanalysis"))

    def use(req=proto, purpose="reanalysis", data=b"data", manifest=m):
        return check_reuse(
            manifest, req, purpose, authorized_read=lambda _: data, expected=manifest.fingerprint
        )[0]

    sub = replace(proto, grid=Grid(0, 100, 4, "hour"), analysis="median")
    assert use(sub)["decision"] == "reanalysis"
    assert use(sub, "exact")["reason"] == "protocol_changed"
    assert use(purpose="replicate")["reason"] == "independent_sample_required"
    assert use(purpose="resume")["reason"] == "checkpoint_state"
    assert use(data=b"fake")["reason"] == "integrity"
    gap = replace(proto, grid=Grid(0, 100, 2, "hour", (20,)))
    assert use(sub, manifest=register("series", b"data", gap))["reason"] == "gap"


@pytest.mark.asyncio
async def test_real_tool_frozen_forecast_and_no_approval_api(state):
    from core.bootstrap import bootstrap
    from core.loader import load_harness
    from core.tool_registry import execute

    bootstrap()
    assert "research_learning" in load_harness("analysis").tools
    result = await execute(
        "research_learning",
        state,
        operation="forecast",
        decision=dict(
            id="choice", question="Q", choice="first", alternative="other", falsifier="evidence"
        ),
    )
    assert result["status"] == "success", result
    assert (await execute("research_learning", state, operation="approve"))["status"] == "error"
    assert (await execute("research_learning", state, operation="decisions"))["status"] == "success"


def test_calibration_unknowns_and_advisory_topics(state):
    b = Notebook(state)
    for i in ("a", "b", "c"):
        b.decide(
            i,
            question="event",
            choice="route A",
            alternative="other",
            falsifier="no event",
            probability=0.75,
        )
    b.settle("a", output="x", checker="tester", passed=False, observed=True)
    b.settle("b", output="y", checker="tester", passed=None)
    assert b.stats()["brier"] == pytest.approx(0.0625)
    assert b.stats()["unknown"] == 2
    assert not b.topics()
    finding(b)
    assert b.topics() == [{"topic": "decay", "conditions": {"units": "day"}}]
    finding(b, rev=1, direction="withdrawn")
    assert not b.topics()


def test_personal_cli_explicit_grant_change_and_revoke(monkeypatch, tmp_path, capsys):
    import json

    from core.learning_admin import main, workspace

    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.delenv("HARNESS_FRAMEWORK_PROJECTS_HOME", raising=False)
    for user in ("A", "B"):
        (tmp_path / "projects" / user / "workspace" / ".git").mkdir(parents=True)
    src = tmp_path / "finding.json"
    src.write_text(
        json.dumps(
            dict(
                finding="use elapsed days",
                source="obs@1",
                kind="method",
                conditions={"units": "day"},
                direction="supports",
            )
        )
    )
    main(["A", "save", "lag", "src", str(src), "--expected", "0"])
    line = json.loads(capsys.readouterr().out)
    main(["A", "preview", "lag", "src"])
    assert json.loads(capsys.readouterr().out)["digest"] == line["digest"]
    b = Notebook(workspace("B"))
    assert not b.topics()
    args = ["lag", "src", "--target", "B", "--digest", line["digest"]]
    main(["A", "grant", *args])
    assert b.topics() and not b.retrieve("lag", {"units": "day"})["records"][0]["eligible"]
    main(["A", "revoke", *args])
    assert not b.topics()
    with pytest.raises(ValueError):
        workspace("..")
    with pytest.raises(PermissionError):
        workspace("A", "unknown")
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "shared"))
    with pytest.raises(PermissionError):
        workspace("A")


@pytest.mark.asyncio
async def test_verified_application_requires_frozen_reference_and_independent_settlement(
    tmp_path, monkeypatch, capsys
):
    import json

    from core.learning_admin import main
    from core.skill_registry import Skill, record_delivery
    from shared.tools.library.research_learning import research_learning

    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.delenv("HARNESS_FRAMEWORK_PROJECTS_HOME", raising=False)
    root = tmp_path / "projects" / "science" / "workspace"
    (root / ".git").mkdir(parents=True)
    state = State(
        node_type="analysis",
        root=tmp_path / "run",
        project_id="science",
        run_id="study",
        project_root=root.parent,
        project_worktree=root,
        workspace_records_dir=root,
    )
    state.root.mkdir()
    book = Notebook(state)
    key = book.decide(
        "t1",
        question="Confirm decay",
        choice="measure",
        alternative="wait",
        falsifier="flat series",
        probability=0.6,
    )
    skill = Skill(name="method", description="Process", body_markdown="method", revision="r2")
    citation = dict(decision=key, family=skill.skill_id, revision=skill.revision)
    item = state.save_artifact(
        "analysis_report", "result", "data", {"method_citations": [citation]}
    )
    state.mark_frozen(item["id"])
    head = state._worktree_store().head(item["id"])
    application = dict(
        decision_id="t1",
        family=skill.skill_id,
        revision=skill.revision,
        artifact_id=item["id"],
        version=head.version,
    )

    async def attach():
        return await research_learning(state, "apply", application=application)

    assert (await attach())["status"] == "error"
    record_delivery(state, skill, "loaded")
    assert (await attach())["recorded"]
    assert not (await attach())["recorded"]
    assert book.stats()["method_events"] == {"loaded": 1, "applied": 1}
    assert book.unresolved()[0]["id"] == "t1"
    args = [
        "science",
        "settle",
        "t1",
        "--artifact",
        item["id"],
        "--version",
        str(head.version),
        "--passed",
        "yes",
        "--observed",
        "no",
        "--digest",
        key,
        "--sha256",
    ]
    with pytest.raises(ValueError):
        main([*args, "incorrect"])
    assert book.stats()["outcomes"] == 0
    main([*args, head.sha256])
    main([*args, head.sha256])
    assert not book.unresolved()
    assert book.stats()["brier"] == pytest.approx(0.36)
    assert book.stats()["passed"] == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["checker"].startswith(
        "manual:"
    )


def test_late_counterexample_in_popular_topic(state):
    book = Notebook(state)
    for i in range(260):
        finding(book, lineage=str(i))
    view = book.retrieve("decay", {"units": "day"})
    assert view["independent"] == 1 and view["contributions"] == 260
    finding(book, lineage="last", direction="refutes")
    result = book.retrieve("decay", {"units": "day"}, limit=1)
    assert result["status"] == "conflict" and result["independent"] == 1
    assert result["contributions"] == 261
    assert result["records"][0]["direction"] == "refutes"


def test_pending_workspace_rebind_aborts_before_commit(state, tmp_path):
    import json

    state.project_worktree = tmp_path / "folder"
    marker = state.project_worktree / ".research/workspace.json"
    marker.parent.mkdir(parents=True)

    def select(id):
        marker.write_text(json.dumps(dict(version=1, workspace_id=id, project_id="A")))

    select("first")
    book = Notebook(state)
    with pytest.raises(PermissionError):
        with book.transaction(write=True) as db:
            book._append(db, "test", "t1", {"record": "A"})
            select("second")
    select("first")
    assert book.recent("test") == []
