"""Real tools and active receipt checks. Everything lives in isolated pytest workspaces."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core import autonomous_learning as learn
from core import continuity_memory as cm
from core import memory, study_runtime
from core.bootstrap import bootstrap
from core.checked_experiment import Study
from core.directives_loader import _profile_path
from core.memory_delivery import SITUATION_BYTE_CAP, situation_block
from core.memory_preferences import Inbox
from core.research_learning import Notebook, digest
from core.science_graph import Graph
from core.state import State
from core.tool_registry import execute
from tests.test_daily_learning import project
from tests.test_scientific_judgment import attach, target

NOTE = dict(
    text="Use matched dates",
    reason="Unbalanced sampling changes the estimate",
    next_step="Recheck missing days",
    expected_revision=0,
)


@pytest.fixture
def st(tmp_path, monkeypatch, mem_worktree):
    bootstrap()
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "alice")
    marker = mem_worktree / ".research" / "workspace.json"
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(json.dumps(dict(version=1, project_id="field", workspace_id="field-1")))
    s = State.new(
        "_orchestrator", tmp_path / "runs", project_id="field", project_worktree=mem_worktree
    )
    s.actor_id = "alice"
    return s


def reopened(st):
    clone = State.new(
        st.node_type,
        st.root.parent,
        project_id=st.project_id,
        project_worktree=st.project_worktree,
        session_id="fresh",
    )
    clone.actor_id = st.actor_id
    return clone


def tag(st, model="model1", binding=None):
    cm.observe_model(st, SimpleNamespace(response_model=model, model_binding=binding))


async def read(st, section):
    result = await execute("memory_recall", st, section=section)
    assert result["status"] == "success", result
    return result["snapshot"]


async def write(st, **changes):
    return await execute("memory_write", st, section="project", **{**NOTE, **changes})


@pytest.mark.asyncio
async def test_handoff_cold_reopen_update_old_cas_and_forget(st):
    assert (await read(st, "project"))["revision"] == 0
    ack = await write(st)
    assert ack["status"] == "success"
    new = reopened(st)
    assert (await read(new, "project"))["memory_id"] == ack["memory_id"]
    assert NOTE["reason"] in situation_block(new, new.node_type)
    ep = (await read(new, "episodes"))["items"][0]
    assert ep["episode_id"] == ack["episode_id"] and ep["current"]
    assert (await write(new))["code"] == "stale_project_revision"
    assert not (await write(new, expected_revision=1))["changed"]
    ack2 = await write(
        new, text="Revert the estimator", reason="Sampling is balanced", expected_revision=1
    )
    assert ack2["revision"] == 2 and ack2["memory_id"] == ack["memory_id"]
    assert NOTE["reason"] not in json.dumps(await read(st, "episodes"))
    with pytest.raises(ValueError):
        cm.forget_project(st, expected_revision=1)
    assert cm.forget_project(st, expected_revision=2) == 3
    assert not (await read(new, "project"))["effective"]
    assert not (await read(new, "episodes"))["items"]
    assert (await write(new))["code"] == "stale_project_revision"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["actor_id", "tenant_id", "project_worktree", "workspace_id", "account"]
)
async def test_scope_is_account_actor_tenant_and_workspace(st, field, tmp_path, monkeypatch):
    await write(st)
    cm.finish_run(st, "completed")
    if field == "project_worktree":
        st.project_worktree = tmp_path / "other-worktree"
        st.project_worktree.mkdir()
    elif field == "workspace_id":
        marker = st.project_worktree / ".research/workspace.json"
        marker.write_text(json.dumps(dict(version=1, project_id=st.project_id, workspace_id="new")))
    elif field == "account":
        monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "another")
    else:
        setattr(st, field, "another")
    assert not (await read(st, "project"))["effective"]
    assert not (await read(st, "episodes"))["items"]
    assert NOTE["text"] not in (situation_block(st, st.node_type) or "")


@pytest.mark.asyncio
async def test_user_inbox_cannot_leak_and_live_profile_invalidates_plan(st):
    await write(st)
    row = dict(
        id="example",
        target_id="owner",
        extra=dict(
            section="## Notes", operation="append", new_content="My scientific units", scope="user"
        ),
    )
    inbox = Inbox(_profile_path(), "alice")
    inbox.propose(row)
    assert "scientific units" not in json.dumps(await read(st, "user"))
    assert (await read(st, "project"))["effective"]
    inbox.resolve(row["id"], inbox.pending()[0]["digest"], accept=True)
    assert "scientific units" in (await read(reopened(st), "user"))["text"]
    assert (await read(st, "project"))["stale"] == "instructions_changed"
    assert NOTE["text"] not in situation_block(st, st.node_type)
    inbox.update("Replacement")
    assert (await read(st, "user"))["text"] == "Replacement"
    assert "scientific units" not in json.dumps(await read(st, "episodes"))


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["withdraw", "revision"])
async def test_graph_reference_is_a_live_pointer_not_a_conclusion(st, op):
    graph = Graph(st)
    item = dict(kind="problem", title="Changing sample policy", statement="Are weekdays balanced?")
    source = graph.record(item)
    ack = await write(st, science_id=source["id"])
    assert ack["status"] == "success"
    assert (await read(st, "episodes"))["items"][0]["science_id"] == source["id"]
    if op == "withdraw":
        graph.withdraw(source["id"], expected_digest=source["digest"])
    else:
        graph.record(
            dict(item, statement="Are weekends balanced?"), node_id=source["id"], expected=1
        )
    assert (await read(st, "project"))["stale"] == "science_reference_unavailable"
    assert NOTE["reason"] not in (situation_block(st, st.node_type) or "")
    assert source["id"] not in json.dumps(await read(st, "episodes"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        dict(text="token=long-sensitive-content"),
        dict(text="我偏好英文报告"),
        dict(reason=""),
        dict(expected_revision=True),
        dict(next_step="渲" * 180),
        dict(science_id="f" * 64),
        dict(science_id="not-a-link"),
        dict(derived_from=["wrong route"]),
    ],
)
async def test_bad_payload_never_writes_a_rule_or_handoff(st, change):
    assert (await write(st, **change))["status"] == "error"
    assert not memory.laws(st)
    assert (await read(st, "project"))["revision"] == 0


@pytest.mark.asyncio
async def test_identity_permissions_and_read_only(st):
    from core.side_effect_contract import declare_read_only

    st.node_type = "analysis"
    assert (await write(st))["code"] == "not_the_owner"
    assert (await execute("memory_recall", st, section="user"))["status"] == "error"
    st.node_type = "_orchestrator"
    declare_read_only(st, said_by="user", quote="Read only")
    assert (await write(st))["status"] == "error"
    cm.finish_run(st, "completed")
    assert not (await read(st, "episodes"))["items"]


@pytest.mark.asyncio
async def test_working_alias_one_run_only_and_never_imported_from_chat(st):
    result = await execute("memory_write", st, section="working", text="temporary-835")
    assert result["status"] == "success"
    assert (await read(st, "working"))["text"] == st.scratchpad == "temporary-835"
    assert not (await read(reopened(st), "working"))["text"]
    assert "temporary-835" not in memory.read_document(st)
    cm.finish_run(st, "incomplete")
    cm.finish_run(st, "incomplete")
    assert not (await read(st, "working"))["text"]
    result = await read(st, "episodes")
    assert len(result["items"]) == 1
    assert "temporary-835" not in json.dumps(result)
    assert "前次流程" in situation_block(reopened(st), st.node_type)


def test_stale_model_and_unknown_terminal_are_not_evidence(st):
    tag(st)
    assert cm.measurement_origin(st)
    st.run_id = "different"
    assert not cm.measurement_origin(st)
    cm.finish_run(st, "THIS_IS_A_MODEL_ANSWER")
    assert not cm.episodes(st)["items"]
    tag(st, None)
    assert cm.self_assessment(st)["status"] == "unavailable"


def test_corrupt_learning_store_does_not_break_an_ordinary_response(st):
    book = Notebook(st)
    book.path.write_bytes(b"bad database")
    cm.finish_run(st, "completed")
    assert cm.self_assessment(st)["attempts"] == 0
    assert cm.briefing(st) == []
    assert len((situation_block(st, st.node_type) or "").encode()) <= SITUATION_BYTE_CAP


def protocol(st, *, checker="v1", cohort="forecast"):
    study = Study(
        cohort,
        "snow",
        {"grid": "daily"},
        {"method": ["A", "B"]},
        st.project_id,
        checker,
        ["analysis"],
    )

    async def measure(choice):
        return choice["method"]

    async def ref():
        return "B"

    study_runtime.bind(
        st,
        study,
        key="trial",
        measure=measure,
        reference=ref,
        compare=lambda _, actual, expected: actual == expected,
        attempts=2,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["actor", "model", "binding", "cohort", "checker", "identical"])
async def test_dynamic_self_knowledge_never_combines_other_models_or_protocols(tmp_path, switch):
    a = project(tmp_path, "one")
    b = project(tmp_path, "two")
    if switch == "actor":
        b.actor_id = "different-user"
    protocol(a)
    protocol(
        b,
        checker="other" if switch == "checker" else "v1",
        cohort="other" if switch == "cohort" else "forecast",
    )
    tag(a)
    await study_runtime.execute(a, dict(method="A"))
    await study_runtime.execute(a, dict(method="B"))
    tag(
        b,
        "other" if switch == "model" else "model1",
        {"model": "x"} if switch == "binding" else None,
    )
    b.hook_state["fictional_model_report"] = {"hard_pass": 100}
    stats = cm.self_assessment(b)
    assert stats["attempts"] == (2 if switch == "identical" else 0)
    if switch == "identical":
        assert stats["lineages"] == 1 and stats["hard_pass"] == stats["hard_fail"] == 1
        assert "one" not in json.dumps(stats)
        learn.revoke(a)
        assert cm.self_assessment(b)["attempts"] == 0


@pytest.mark.asyncio
async def test_corrected_measurement_replaces_prior_failure_in_episode_and_self(tmp_path):
    s = project(tmp_path, "correction")
    tag(s)
    protocol(s)
    await study_runtime.execute(s, dict(method="A"))
    cm.finish_run(s, "completed")
    assert cm.self_assessment(s)["hard_fail"] == 1
    assert cm.episodes(s)["items"][0]["measurements"] == {"fail": 1}
    c = Notebook(s).recent("procedure_check")[0]["id"]
    update = learn.correct(
        s, receipt=c, passed=True, output=digest("corrected"), reason="fixed checker"
    )
    assert cm.self_assessment(s)["hard_pass"] == 1
    assert cm.episodes(s)["items"][0]["measurements"] == {"pass": 1}
    learn.revoke(s, receipt=update["receipt"])
    assert cm.self_assessment(s)["attempts"] == 0
    assert not cm.episodes(s)["items"][0]["measurements"]


@pytest.mark.asyncio
async def test_live_brier_and_retirement_of_a_single_pair(tmp_path):
    a = attach(tmp_path, "alpha")
    b = attach(tmp_path, "beta")
    different = attach(tmp_path, "gamma", context=replace(target(), context={"regime": "dry"}))
    for s in (a, b, different):
        tag(s)
    await study_runtime.execute(a, {"method": "b"}, probability=0.7)
    stats = cm.self_assessment(b)
    assert stats["calibrated"] == stats["attempts"] == 1
    assert stats["brier"] == pytest.approx(0.09)
    assert stats["mean_gain_over_local"] > 0
    assert cm.self_assessment(different)["attempts"] == 0
    pair = Notebook(a).recent("method_comparison")[0]["id"]
    learn.revoke(a, receipt=pair)
    assert cm.self_assessment(b)["calibrated"] == 0


@pytest.mark.asyncio
async def test_executor_picks_up_provider_response_and_ends_episode(tmp_path):
    from core.executor import execute_node
    from core.harness import NodeHarness
    from core.llm import LLMResponse

    bootstrap()
    captured = []

    class Agent:
        count = 0

        async def chat(self, messages, **kwargs):
            self.count += 1
            if self.count == 1:
                args = dict(operation="measure", choice={"lag": "1"})
                return LLMResponse(
                    content="",
                    finish_reason="tool_calls",
                    usage={},
                    response_model="one",
                    tool_calls=[
                        {
                            "id": "trial",
                            "type": "function",
                            "function": dict(name="research_learning", arguments=json.dumps(args)),
                        }
                    ],
                )
            return LLMResponse(
                content="Done.", finish_reason="stop", usage={}, response_model="one", tool_calls=[]
            )

    async def measure(choice):
        return 1

    async def ref():
        return 1

    study = Study(
        "test", "snow", {"grid": "daily"}, {"lag": ["1", "2"]}, "sample", "v1", ["experiment"]
    )
    result = await execute_node(
        "experiment",
        project_id="snapshot",
        state_dir=tmp_path / "runs",
        harness_override=NodeHarness(
            node_type="experiment", tools=["research_learning"], max_turns=3
        ),
        node_inputs={"task": "Test lag"},
        llm=Agent(),
        on_state_ready=captured.append,
        checked_study=dict(
            study=study, key="one", measure=measure, reference=ref, compare=lambda _, x, y: x == y
        ),
    )
    assert result["status"] == "completed"
    assert cm.self_assessment(captured[-1])["hard_pass"] == 1
    assert cm.episodes(captured[-1])["items"][0]["measurements"] == {"pass": 1}


@pytest.mark.asyncio
async def test_user_profile_requires_authenticated_owner(st):
    Inbox(_profile_path(), "alice").update("Do not expose to another actor")
    st.actor_id = "eve"
    result = await execute("memory_recall", st, section="user")
    assert result["code"] == "not_the_owner"
    assert "another actor" not in json.dumps(result)


@pytest.mark.asyncio
async def test_guest_link_invalid_after_revoke_and_regrant(st, tmp_path):
    source = project(tmp_path, "evidence")
    source.actor_id = st.actor_id
    graph = Graph(source)
    g = Graph(st)
    obj = graph.record(dict(kind="concept", title="Cross station", statement="training test"))
    grant = dict(actor="alice", authorize=lambda *args: True, expected_digest=obj["digest"])
    assert (await write(st, science_id=obj["id"]))["status"] == "error"
    graph.grant(g, obj["id"], **grant)
    ack = await write(st, science_id=obj["id"])
    assert ack["revision"] == 1
    assert (await read(st, "project"))["effective"]
    graph.grant(g, obj["id"], revoke=True, **grant)
    assert not (await read(st, "project"))["effective"]
    graph.grant(g, obj["id"], **grant)
    assert not (await read(st, "project"))["effective"]


@pytest.mark.asyncio
async def test_explicit_law_change_stales_old_handoff(st):
    assert (await write(st))["status"] == "success"
    memory.append_law(st, text="Follow the revised units", derived_from=["Use revised units"])
    assert (await read(st, "project"))["stale"] == "instructions_changed"
    assert NOTE["reason"] not in json.dumps(await read(st, "episodes"))


@pytest.mark.asyncio
async def test_dynamic_memory_reads_are_never_served_by_generic_cache(st):
    from core.tool_call_cache import is_cacheable
    from core.tool_registry import is_read_only

    assert not is_cacheable("memory_recall")
    assert is_read_only("memory_recall", {"section": "project"})
    tag(st)
    assert (await read(st, "self"))["status"] == "unavailable"
    assert (await execute("memory_write", st, section="episodes", text="it passed"))[
        "status"
    ] == "error"


@pytest.mark.asyncio
async def test_unattributed_procedures_never_count_as_model_skill(tmp_path):
    state = project(tmp_path, "source")
    protocol(state)
    await study_runtime.execute(state, dict(method="B"))
    tag(state)
    assert cm.self_assessment(state)["attempts"] == 0


@pytest.mark.asyncio
async def test_duplicate_measurements_are_not_counted_twice(tmp_path):
    state = project(tmp_path, "source")
    protocol(state)
    tag(state, "first")
    await study_runtime.execute(state, dict(method="B"))
    tag(state, "second")
    ack = await study_runtime.execute(state, dict(method="B"))
    assert ack["repeated"] and not cm.self_assessment(state)["attempts"]
    tag(state, "first")
    assert cm.self_assessment(state)["attempts"] == 1


@pytest.mark.asyncio
async def test_private_profile_redirect_fails_closed(st, tmp_path):
    other = tmp_path / "not-a-profile"
    other.write_text("something private")
    _profile_path().symlink_to(other)
    ack = await execute("memory_recall", st, section="user")
    assert ack["status"] == "error" and "something private" not in json.dumps(ack)


@pytest.mark.asyncio
async def test_last_operational_status_survives_multiple_plan_updates(st):
    st.tokens_used = 83
    st.tool_calls_made = 4
    cm.finish_run(st, "incomplete")
    for i in range(4):
        await write(st, text=f"step {i}", expected_revision=i)
    last = (await read(st, "project"))["last_run"]
    assert last["status"] == "incomplete"
    episode = (await read(st, "episodes"))["items"][-1]
    assert episode["episode_id"] == last["episode_id"]
    assert episode["tokens_used"] == 83 and episode["tool_calls"] == 4


@pytest.mark.asyncio
async def test_evidence_change_invalidates_handoff_without_rewriting_hypothesis(st):
    from core.science_inference import attest

    graph = Graph(st)
    context = {"field": "outer"}
    predicate = dict(
        protocol="instrument", metric="amplitude", unit="m", relation="gt", threshold=0
    )
    original = graph.record(
        dict(
            kind="claim",
            title="Amplitude sign",
            statement="Investigate positive residual",
            conditions=context,
            predicate=predicate,
            falsifier="Negative residual.",
        )
    )
    item = graph.record(
        dict(
            kind="problem",
            title="Can we replicate?",
            statement="Next run",
            links=[dict(relation="tests", target=original["id"])],
        )
    )
    await write(st, science_id=item["id"])
    assert (await read(st, "project"))["effective"]
    values = {"amplitude": dict(estimate=-3, n=8)}
    attest(
        graph,
        protocol="instrument",
        context=context,
        unit="m",
        sample=digest("first sample"),
        lineage="independent data",
        measure=lambda: values,
        reference=lambda: values.copy(),
        notify=False,
    )
    assert graph.get(item["id"])["revision"] == 1
    result = await read(reopened(st), "project")
    assert result["stale"] == "science_reference_unavailable" and "decision" not in result
    assert graph.inspect(original["id"])["check"]["status"] == "counterevidence"
    # No intervening write is needed for live, authorized counterevidence.
    assert result["evidence_check"]["readings"][0]["estimate"] == -3
    from core.memory_delivery import current_handoff

    notice, disputed = current_handoff(st)
    assert disputed and "已失效" in notice and "counterevidence" in notice
    assert NOTE["reason"] not in notice and '"estimate":-3' in notice
    assert result["revision"] == 1 and not result["effective"]
    ack = await write(st, science_id=item["id"], expected_revision=1)
    assert ack["text_withheld"] == "counterevidence"
    current = await read(reopened(st), "project")
    assert current["evidence_check"]["readings"][0]["estimate"] == -3
    assert NOTE["reason"] not in str(current) and current["decision"] is None
    # The restriction follows this specific evidence and does not affect ordinary plans.
    assert (await write(st, expected_revision=2))["changed"]
    fresh = await read(reopened(st), "project")
    assert fresh["reason"] == NOTE["reason"] and "text_withheld" not in fresh
    assert "readings" not in str(await read(reopened(st), "episodes"))


@pytest.mark.asyncio
async def test_conflict_brief_uses_measurements_and_withdrawal_erases_entire_view(st):
    from core.science_inference import attest, synthesize

    graph = Graph(st)
    context = {"split": "late"}
    spec = dict(protocol="residual", unit="m", relation="lt", threshold=0)
    nodes = []
    for site, n, x in [("alpha", 7, -0.7), ("beta", 8, 3.9)]:
        values = dict(delta=dict(estimate=x, n=n), bias=dict(estimate=-1, n=n))
        nodes.extend(
            attest(
                graph,
                protocol="residual",
                context=context,
                unit="m",
                sample=digest(site),
                lineage=site,
                measure=lambda values=values: values,
                reference=lambda values=values: values.copy(),
                notify=False,
            )
        )
    summary = synthesize(
        graph,
        title="Does the effect persist?",
        context=context,
        tests=[dict(spec, metric=k) for k in ("bias", "delta")],
    )
    question = graph.record(
        dict(
            kind="problem",
            title="Test transfer",
            statement="Why do estimates differ?",
            links=[dict(relation="requires", target=summary["id"])],
        )
    )
    note = dict(
        text="Wrong across all sites", reason="Identical n at both sites", science_id=question["id"]
    )
    ack = await write(st, **note)
    check = ack["evidence_check"]
    assert check["status"] == "conflict"
    assert check["additional_comparisons"] == 1 and check["predicate"]["metric"] == "delta"
    assert sorted((r["n"], r["estimate"], r["direction"]) for r in check["readings"]) == [
        (7, -0.7, "supports"),
        (8, 3.9, "refutes"),
    ]
    # Never let mutations of a returned dict act as edits to the stored evidence.
    again = await write(st, **note, expected_revision=1)
    assert not again["changed"] and again["evidence_check"] == check
    assert ack["delivery"] == again["delivery"]
    assert "当前工作区" in ack["delivery"] and "text_withheld" in ack["delivery"]
    again["evidence_check"]["readings"].clear()
    other = reopened(st)
    current = await read(other, "project")
    current_episode = (await read(other, "episodes"))["items"][0]
    for view in (ack, again, current, current_episode):
        assert view["text_withheld"] == "conflict"
        for field in ("decision", "reason", "next_step"):
            assert view.get(field) is None
    for view in (current, current_episode):
        assert view["science_id"] == question["id"] and view["evidence_check"] == check
        assert not any(v in str(view) for v in (note["text"], note["reason"], NOTE["next_step"]))
    assert current["effective"] and current_episode["current"]
    assert "已隔离" in check["interpretation"]
    brief = situation_block(other, other.node_type)
    assert all(s in brief for s in ("conflict", '"n":7', '"n":8', "限制推广"))
    assert all(v not in brief for v in note.values() if v != question["id"])
    assert len(brief.encode()) <= SITUATION_BYTE_CAP
    graph.withdraw(nodes[-1]["id"], expected_digest=nodes[-1]["digest"])
    stale = await read(other, "project")
    assert stale["stale"] == "science_reference_unavailable"
    history = (await read(other, "episodes"))["items"]
    assert all("evidence_check" not in row and "reason" not in row for row in [stale, *history])
    assert "conflict" not in situation_block(other, other.node_type)


@pytest.mark.asyncio
async def test_handoff_limit_reports_byte_constraint_without_echo(st):
    phrase = "暂存决策" * 50
    response = await write(st, text=phrase)
    assert response["code"] == "short_decision_reason_and_next_step_required"
    assert "512 UTF-8" in response["error"] and phrase not in str(response)
    assert (await read(st, "project"))["revision"] == 0


@pytest.mark.asyncio
async def test_live_context_does_not_freeze_or_replay_a_private_plan_after_revocation(st):
    from core.context_engine import build_messages
    from core.harness import NodeHarness
    from core.loop_hooks import HookContext, list_hooks, run_on_turn_start

    assert (await write(st))["status"] == "success"
    harness = NodeHarness(node_type="_orchestrator", tools=["memory_recall"])
    ctx = HookContext(harness, st, build_messages(harness, st, {}), 1)
    assert NOTE["reason"] not in ctx.messages[0].content
    hooks = list_hooks(["memory_delta", "memory_onboarding"])

    async def current():
        ctx.messages.extend(await run_on_turn_start(hooks, ctx))
        ctx.turn += 1
        return [m.content for m in ctx.messages if m.context_slot == "memory_handoff"]

    [initial] = await current()
    assert NOTE["reason"] in initial
    assert (await write(st, reason="New verified reason", expected_revision=1))["revision"] == 2
    [updated] = await current()
    assert "New verified reason" in updated and NOTE["reason"] not in updated
    memory.append_law(st, text="Use latest station data", derived_from=["Quote"])
    [expired] = await current()
    assert "已失效" in expired and "New verified reason" not in expired
    assert cm.forget_project(st, expected_revision=2) == 3
    assert await current() == []
