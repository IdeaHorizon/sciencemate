"""Cold-session integration of case transfer, independent review and project handoffs.

Uses real dispatch, grants, worker queues and notebook transactions. Only the
reviewer transport and host-supplied samples are simulated. No network calls.
"""

import shutil
from copy import copy, deepcopy

import pytest

from core import inquiry, learning_review
from core.bootstrap import bootstrap
from core.memory_delivery import situation_block
from core.research_learning import digest, encode
from core.science_graph import Graph
from core.side_effect_contract import declare_read_only
from core.state import State
from core.tool_registry import execute
from tests.test_daily_learning import project
from tests.test_science_curator import Reader

METHOD = dict(
    kind="method",
    title="Blinded label audit",
    statement="Compare paired records before collapsing the independent groups.",
    test="Hide all labels from the second reader and measure disagreement.",
)
DOMAIN = dict(domain="geology", mode="observation", protocol="pair-v1", scope={"period": "late"})
SPEC = dict(pair="A-B", test="same-label")
PLAN = dict(
    question="Do both analysts assign the same sediment label?",
    claim="Private conjecture about visible strata.",
    rival="Analysts infer different sediment boundaries.",
    falsifier="An independent reader disagrees.",
    spec=SPEC,
    probability=0.9,
)
NOTE = dict(
    text="Unique provisional plan",
    reason="Confident but unverified prose",
    next_step="Retrieve a third core",
)
DENIED = (PermissionError, ValueError)
pytestmark = pytest.mark.asyncio


@pytest.fixture
def lab(tmp_path, monkeypatch, mem_worktree):
    bootstrap()
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "0")
    monkeypatch.delenv("HARNESS_FRAMEWORK_PROJECTS_HOME", raising=False)
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "alice")

    def workspace(name):
        base = project(tmp_path, name)
        shutil.copytree(mem_worktree, base.project_worktree, dirs_exist_ok=True)
        base.actor_id = "alice"
        return reopen(base, "start")

    return workspace


def reopen(state, session="restarted"):
    fresh = State.new(
        "_orchestrator",
        state.root.parent,
        project_id=state.project_id,
        project_worktree=state.project_worktree,
        session_id=session,
    )
    fresh.actor_id = state.actor_id
    return fresh


async def science(state, operation, *, denied=False, **kwargs):
    view = await execute("research_learning", state, operation=operation, science=deepcopy(kwargs))
    assert view["status"] == ("error" if denied else "success"), view
    return view


async def recall(st, section="project"):
    row = await execute("memory_recall", st, section=section)
    assert row["status"] == "success", row
    return row["snapshot"]


async def handoff(st, case, revision=0):
    return await execute(
        "memory_write",
        st,
        section="project",
        **NOTE,
        expected_revision=revision,
        science_id=case["id"],
    )


async def register(st, *, key="probe", plan=PLAN, fields=DOMAIN, **options):
    result = await science(st, "inquire", key=key, plan=plan, **fields, **options)
    return result["node"]


def attest(st, reg, verdict="support", **options):
    def result(spec):
        assert spec == reg["contract"]["spec"]
        pair = ["silt", "silt" if verdict == "support" else "sand"]
        return dict(
            verdict=verdict,
            summary=" vs ".join(pair),
            method="Read labels on both records.",
            witness=dict(pair=pair),
        )

    return inquiry.certify(
        Graph(st),
        registration=reg["id"],
        expected_digest=reg["digest"],
        source=digest(st.project_id),
        lineage=st.project_id,
        measure=result,
        reference=lambda spec: result(spec),
        **options,
    )


def authorize(source, target, node, *, parent=None, revoke=False, allow=True):
    a, b = Graph(source), Graph(target)

    def guard(actor, src, dst):
        assert actor == "operator"
        assert (src["owner"], src["scope"]) == (a.owner, a.book.scope)
        assert (dst["owner"], dst["scope"]) == (b.owner, b.book.scope)
        assert src["operation"] == ("revoke" if revoke else "grant")
        assert (src["id"], src["digest"]) == (node["id"], node["digest"])
        assert src.get("parent_grant") == parent
        return allow

    return a.grant(
        b,
        node["id"],
        actor="operator",
        expected_digest=node["digest"],
        authorize=guard,
        parent_grant=parent,
        revoke=revoke,
    )


async def reviewed(src):
    reg = await register(src)
    finding = attest(src, reg)
    reader = Reader(dict(action="derive", items=[METHOD]))
    [receipt] = await learning_review.drain(src, reader, daily_tokens=20000, science_only=True)
    assert receipt["status"] == "curated" and receipt["derived"] == 1
    [packet] = reader.inputs
    assert packet["neighbors"] == []
    assert PLAN["claim"] not in encode(packet)
    assert packet["source"]["contract"] == finding["contract"]
    assert not await learning_review.drain(src, reader, daily_tokens=20000, science_only=True)
    [method] = (await science(src, "explore", kind="method"))["nodes"]
    assert method["origin"] == "curator"
    return finding, method


async def lesson(st):
    [case] = (await science(st, "lessons", domain=DOMAIN["domain"]))["cases"]
    return case


async def test_advice_requires_own_grant_and_matching_parent_approval(lab, monkeypatch):
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    src, dst, third = lab("one"), lab("two"), lab("three")
    other_actor = copy(dst)
    other_actor.actor_id = "bob"
    finding, method = await reviewed(src)
    with pytest.raises(PermissionError):
        authorize(src, dst, finding, allow=False)
    with pytest.raises(DENIED):
        authorize(src, dst, method, parent=digest("made-up"))
    assert not (await science(dst, "lessons"))["cases"]
    parent = authorize(src, dst, finding)
    assert (await lesson(dst))["proposal"] is None
    for invalid in (None, digest("wrong-approval")):
        with pytest.raises(DENIED):
            authorize(src, dst, method, parent=invalid)
    with pytest.raises(PermissionError):
        authorize(src, dst, method, parent=parent, allow=False)
    assert (await lesson(dst))["proposal"] is None
    assert not (await science(dst, "explore", kind="method"))["nodes"]
    approval = authorize(src, dst, method, parent=parent)
    assert (await lesson(reopen(dst)))["proposal"]["id"] == method["id"]
    assert (await lesson(dst))["proposal"]["statement"] == METHOD["statement"]
    assert (await science(dst, "survey", **DOMAIN, spec=SPEC))["result"]["independent"] == 1
    assert not await learning_review.drain(dst, Reader(), daily_tokens=20000, science_only=True)
    for stranger in [other_actor, third]:
        assert not (await science(stranger, "lessons"))["cases"]
        await science(stranger, "inspect", id=method["id"], denied=True)
        assert not (await science(stranger, "history", id=method["id"]))["revisions"]
    with pytest.raises(DENIED):
        authorize(dst, third, method, parent=parent)
    # Approval for one recipient must never be reused for another.
    authorize(src, third, finding)
    with pytest.raises(DENIED):
        authorize(src, third, method, parent=parent)
    assert (await lesson(third))["proposal"] is None
    authorize(src, dst, method, revoke=True)
    assert (await lesson(dst))["proposal"] is None
    assert (await lesson(dst))["id"] == finding["id"]
    assert authorize(src, dst, method, parent=parent) != approval
    assert (await lesson(dst))["proposal"]["id"] == method["id"]
    assert (await lesson(third))["proposal"] is None


async def test_source_regrant_does_not_revive_review_or_its_dependents(lab, monkeypatch):
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    src, dst = lab("one"), lab("two")
    finding, method = await reviewed(src)
    parent = authorize(src, dst, finding)
    authorize(src, dst, method, parent=parent)
    issue = (
        await science(
            dst,
            "record",
            item=dict(
                kind="problem",
                title="Is a second reader needed?",
                statement="Compare replicates.",
                links=[dict(relation="requires", target=method["id"])],
            ),
        )
    )["node"]
    assert (await handoff(dst, issue))["case_check"]["independent"] == 1
    authorize(src, dst, finding, revoke=True)
    assert not (await science(dst, "lessons"))["cases"]
    replacement = authorize(src, dst, finding)
    assert parent != replacement and (await lesson(dst))["proposal"] is None
    for item in (method, issue):
        await science(dst, "inspect", id=item["id"], denied=True)
    with pytest.raises(DENIED):
        authorize(src, dst, method, parent=parent)
    authorize(src, dst, method, parent=replacement)
    assert (await lesson(dst))["proposal"]["id"] == method["id"]
    await science(dst, "inspect", id=issue["id"], denied=True)
    assert (await recall(reopen(dst)))["stale"] == "science_reference_unavailable"
    assert (await lesson(src))["proposal"]["id"] == method["id"]


async def test_multiple_private_dependencies_are_not_an_exportable_review(lab):
    src, dst = lab("one"), lab("two")
    host = Graph(src)
    finding = attest(src, await register(src))
    private = (
        await science(
            src,
            "record",
            item=dict(
                kind="concept",
                title="Private notes",
                statement="Not shared",
            ),
        )
    )["node"]
    [method] = host.derive(finding["id"], finding["digest"], [METHOD], neighbors=[private["id"]])
    parent = authorize(src, dst, finding)
    with pytest.raises(DENIED):
        authorize(src, dst, method, parent=parent)
    assert (await lesson(dst))["proposal"] is None
    assert not (await science(dst, "explore", kind="concept"))["nodes"]


async def reflection(st, pending, *, denied=False, **changes):
    fields = dict(
        registration=pending["registration"],
        expected_digest=pending["expected_digest"],
        finding_digest=pending["finding_digest"],
        assessment_digest=pending["assessment_digest"],
        revision_number=pending["revision"],
        stance="retain",
        reason="Local labels agree on the reported sample.",
        boundary="Do not extrapolate beyond this panel.",
        next_test="Independent blind double coding of a new passage.",
    )
    return await science(st, "reflect", denied=denied, **(fields | changes))


async def test_cross_domain_bridge_freezes_roles_and_requires_a_new_check(lab):
    source, target = lab("outcrop"), lab("passage")
    reg = await register(source)
    record = attest(source, reg)
    context = dict(domain="history", mode="document", protocol="label-v1", scope={"era": 1700})
    plan = dict(
        PLAN,
        question="Do the catalogs use the same genre label?",
        claim="The genre tags agree across printings.",
        rival="A catalog copyist edited the genre.",
    )
    transfer = dict(
        roles="Map sediment readers to independent catalogers and classifications to genre tags.",
        mismatch="A common predecessor would break the independence assumption.",
        target_test="Compare two blind transcriptions of the document.",
        source=record["id"],
        digest=record["digest"],
    )
    fields = dict(key="adopt", plan=plan, bridge=transfer, **context)
    await science(target, "inquire", denied=True, **fields)
    authorize(source, target, record)
    for bad in (
        dict(transfer, roles=""),
        dict(transfer, digest=digest("old")),
        {k: v for k, v in transfer.items() if k != "mismatch"},
    ):
        await science(target, "inquire", denied=True, **(fields | dict(bridge=bad)))
    adopted = (await science(target, "inquire", **fields))["node"]
    assert adopted["bridge"]["from_domain"] == DOMAIN["domain"]
    assert adopted["links"][0]["target"] == record["id"]
    assert adopted["links"][0]["pinned"] == record["digest"]
    again = (await science(target, "inquire", **fields))["node"]
    assert not again["changed"] and again["digest"] == adopted["digest"]
    modified = fields | dict(bridge=dict(transfer, target_test="Select confirming catalogs."))
    await science(target, "inquire", denied=True, **modified)
    assert not (await science(target, "pending"))["questions"]
    assert not (await science(target, "survey", **context, spec=SPEC))["result"]["independent"]
    finding = attest(target, adopted, "refute")
    assert finding["forecast"] == plan["probability"]
    readings = (await science(target, "lessons", limit=2))["cases"]
    assert {row["id"] for row in readings} == {record["id"], finding["id"]}
    [question] = (await science(target, "pending"))["questions"]
    assert question["result"]["refute"] == question["result"]["independent"] == 1
    assert question["registration"] == adopted["id"] and question["revision"] == 0
    reply = await reflection(
        target,
        question,
        stance="withdraw",
        reason="The inspected passage has inconsistent tags.",
    )
    assert reply["node"]["status"] == "interpretation"
    assert not (await science(target, "pending"))["questions"]
    assert (await handoff(target, reply["node"]))["text_withheld"] == "counterevidence"
    authorize(source, target, record, revoke=True)
    await science(target, "inspect", id=adopted["id"], denied=True)
    await science(target, "inspect", id=reply["node"]["id"], denied=True)
    assert (await recall(target))["stale"] == "science_reference_unavailable"
    [local] = (await science(target, "lessons"))["cases"]
    assert local["id"] == finding["id"] and local["local"]
    assert transfer["roles"] not in encode(local)


async def test_new_evidence_reopens_a_reflection_without_rewriting_the_original_belief(lab):
    local, remote = lab("here"), lab("elsewhere")
    frozen = await register(local)
    own = attest(local, frozen)
    [first] = (await science(local, "pending"))["questions"]
    assert first["forecast"] == 0.9 and first["result"]["support"] == 1
    for change in (dict(finding_digest=digest("stale")), dict(expected_digest=digest("stale"))):
        await reflection(local, first, denied=True, **change)
    view = (await reflection(local, first))["node"]
    assert not (await science(local, "pending"))["questions"]
    assert view["revision"] == 1 and view["assessment"]["status"] == "bounded_support"
    ack = await handoff(local, view)
    assert ack["case_check"]["independent"] == 1
    opened = reopen(local)
    assert (await recall(opened))["reason"] == NOTE["reason"]
    contrary = attest(remote, await register(remote), verdict="refute")
    assert not (await science(opened, "pending"))["questions"]
    authorize(remote, local, contrary)
    await science(opened, "inspect", id=view["id"], denied=True)
    assert (await recall(opened))["stale"] == "science_reference_unavailable"
    [second] = (await science(opened, "pending"))["questions"]
    assert second["finding_digest"] == own["digest"]
    assert second["revision"] == 1 and second["result"]["status"] == "conflict"
    await reflection(opened, first, denied=True)
    changed = (
        await reflection(
            opened,
            second,
            stance="narrow",
            reason="Only one of two sites agrees.",
        )
    )["node"]
    assert changed["id"] == view["id"] and changed["revision"] == 2
    assert changed["assessment"]["independent"] == 2
    assert not (await science(opened, "pending"))["questions"]
    proof = (await science(opened, "history", id=view["id"]))["revisions"]
    assert [x["revision"] for x in proof] == [2, 1]
    assert Graph(opened).get(frozen["id"])["digest"] == frozen["digest"]
    assert Graph(opened).get(own["id"])["forecast"] == 0.9
    summary = (await science(opened, "summarize_cases", **DOMAIN, spec=SPEC))["result"]
    assert summary["digest"] == changed["assessment"]["digest"]
    receipt = await handoff(opened, summary, revision=1)
    assert receipt["revision"] == 2 and receipt["text_withheld"] == "conflict"
    reopened = reopen(opened, "handover")
    plan = await recall(reopened)
    episodes = (await recall(reopened, "episodes"))["items"]
    [current] = [e for e in episodes if e["current"]]
    for result in (plan, current):
        assert result["case_check"] == receipt["case_check"]
        assert result["case_check"]["support"] == result["case_check"]["refute"] == 1
        assert result["case_check"]["contract"]["domain"] == DOMAIN["domain"]
        assert result["text_withheld"] == "conflict"
        assert all(result[k] is None for k in ("decision", "reason", "next_step"))
    prompt = situation_block(reopened, reopened.node_type)
    assert "conflict" in prompt
    assert all(v not in encode([prompt, plan, episodes]) for v in NOTE.values())
    authorize(remote, local, contrary, revoke=True)
    after = await recall(reopened)
    assert after["stale"] == "science_reference_unavailable"
    assert "case_check" not in after and "science_id" not in after
    assert "case_check" not in encode(await recall(reopened, "episodes"))
    assert "conflict" not in situation_block(reopened, reopened.node_type)
    [third] = (await science(reopened, "pending"))["questions"]
    assert third["revision"] == 2 and third["result"]["independent"] == 1


async def test_finite_counterexample_does_not_flow_to_other_queries_or_grant_access(lab):
    src = lab("combinatorics")
    domain = dict(DOMAIN, mode="finite")
    checked = attest(src, await register(src, fields=domain), "refute")
    receipt = await handoff(src, checked)
    assert receipt["text_withheld"] == "counterexample"
    assert receipt["case_check"]["contract"]["mode"] == "finite"
    assert not (await science(src, "survey", **DOMAIN, spec=SPEC))["result"]["independent"]
    [job] = (await science(src, "pending"))["questions"]
    readonly = reopen(src)
    declare_read_only(readonly, said_by="user", quote="Read only")
    await reflection(readonly, job, denied=True)
    await science(readonly, "summarize_cases", **domain, spec=SPEC, denied=True)
    await science(readonly, "inquire", key="other", plan=PLAN, **domain, denied=True)
    assert (await science(readonly, "survey", **domain, spec=SPEC))["result"]["refute"] == 1
    for op in ("grant", "certify", "attest"):
        await science(src, op, id=checked["id"], denied=True)
    await science(src, "withdraw", id=checked["id"], expected_digest=checked["digest"], denied=True)
    assert Graph(src).get(checked["id"])


async def test_approval_of_old_view_cannot_close_a_new_counterexample(lab):
    target, donor = lab("archive"), lab("replicate")
    attest(target, await register(target))
    foreign = attest(donor, await register(donor), verdict="refute")
    [first] = (await science(target, "pending"))["questions"]
    assert first["result"]["status"] == "bounded_support"
    authorize(donor, target, foreign)
    [current] = (await science(target, "pending"))["questions"]
    assert current["result"]["status"] == "conflict"
    assert first["result"]["digest"] != current["result"]["digest"]
    for item in (first, current):
        assert item["assessment_digest"] == item["result"]["digest"]
    for key in ("registration", "expected_digest", "finding_digest", "revision"):
        assert current[key] == first[key]
    denied = await reflection(target, first, denied=True, reason="No contrary evidence.")
    assert denied["reason"] == "evidence changed since review"
    await science(
        target,
        "reflect",
        registration=first["registration"],
        expected_digest=first["expected_digest"],
        finding_digest=first["finding_digest"],
        stance="retain",
        reason="Omitting a reference is not a valid way to accept unseen evidence.",
        boundary="One site.",
        next_test="Check a second site.",
        revision_number=first["revision"],
        denied=True,
    )
    assert (await science(reopen(target), "pending"))["questions"] == [current]
    await reflection(target, current, stance="narrow", reason="The sites disagree.")
    assert not (await science(target, "pending"))["questions"]
