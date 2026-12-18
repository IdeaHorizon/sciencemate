"""Offline daily workflow through the tool dispatcher, host grants and live checks.

The instrument readings and the transport replies are fixtures. State, projects,
profile review, grants, jobs, receipts, tool calls and read paths are real.
"""

import asyncio
import csv
import json
import math
import shutil
from collections import Counter
from fractions import Fraction
from statistics import fmean
from types import SimpleNamespace

import pytest

from core import autonomous_learning as methods
from core import continuity_memory, learning_review, memory
from core.bootstrap import bootstrap
from core.memory_delivery import constitution_block, situation_block
from core.research_intake import record_human_input
from core.research_learning import digest, encode
from core.science_graph import Graph
from core.science_inference import attest
from core.state import State
from core.tool_registry import execute
from shared.tools.library.profile_tools import personal_inbox

SCOPE = {"bench": "ambient"}
TEST = dict(protocol="offset-v1", metric="offset", unit="mm", relation="gt", threshold=0)
CHOICE = {"adjust": "subtract-one"}
PREFERENCE = "所有项目的报告都附上有效样本数"
RULE = "本项目以后图题注明测量单位"


class OfflineReviewer:
    """Only the chat transport is scripted. The replies confer no measured facts."""

    def __init__(self):
        self.routes = Counter()

    def spawn_silent(self):
        return self

    async def chat(self, messages, **kwargs):
        assert self.priority == "low" and "tools" not in kwargs and kwargs["max_retries"] == 0
        raw = messages[-1].content
        assert PREFERENCE not in raw and RULE not in raw
        payload = json.loads(json.loads(raw)[0])
        if "verdict" in payload:
            self.routes["procedure"] += 1
            ok = payload["verdict"] == "pass"
            data = dict(
                action="retain" if ok else "counterexample",
                check="replicate" if ok else "investigate",
                conditions=payload["conditions"],
                choice=payload["choice"],
            )
        elif payload["source"]["status"] == "evidence_summary":
            self.routes["synthesis"] += 1
            assert kwargs["max_tokens"] == 4096
            data = dict(
                action="derive",
                items=[
                    dict(
                        kind="problem",
                        title="Calibration drift",
                        statement="Does the offset change under reversed polarity?",
                        test="Repeat the reference scan after swapping leads.",
                    ),
                    dict(
                        kind="model",
                        title="Polarity hypothesis",
                        statement="Readout orientation may explain the sign.",
                        prediction="The signed difference reverses on switching the leads.",
                        falsifier="Independent reversal leaves the same sign.",
                        test="Blind the operator to the recorded orientation and repeat.",
                    ),
                ],
            )
        else:
            self.routes["abstain"] += 1
            data = dict(action="none")
        return SimpleNamespace(content=encode(data), usage={"total_tokens": 140})


@pytest.fixture
def lab(tmp_path, monkeypatch, mem_worktree):
    bootstrap()
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path))
    monkeypatch.setenv("HARNESS_FRAMEWORK_USER_ID", "alice")
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "100000")
    workspaces = {}
    for project in ("meter-a", "meter-b", "meter-c", "replication"):
        root = shutil.copytree(mem_worktree, tmp_path / project)
        (root / ".research").mkdir(exist_ok=True)
        (root / ".research/workspace.json").write_text(
            encode(dict(version=1, workspace_id=project + "-workspace", project_id=project))
        )
        workspaces[project] = root

    def open_run(project="replication", node="analysis", actor="alice"):
        state = State.new(
            node,
            tmp_path / "runs",
            project_id=project,
            project_worktree=workspaces[project],
            session_id="session-" + project,
        )
        state.actor_id = actor
        return state

    return open_run


def measurement(state, errors, prior=None):
    """Trusted two-reader check. The correction preserves a stable physical sample ID."""
    path = state.project_worktree / "readings.csv"
    if prior:
        with path.open() as stream:
            observations = [
                (int(row["reading"]), int(row["reference"])) for row in csv.DictReader(stream)
            ]
        assert [b - a for a, b in observations] == errors
    else:
        observations = [(i * 10, i * 10 + err) for i, err in enumerate(errors, 1)]
    path.write_text("reference,reading\n" + "".join(f"{a},{b}\n" for a, b in observations))

    def primary():
        with path.open() as stream:
            differences = [
                int(row["reading"]) - int(row["reference"]) for row in csv.DictReader(stream)
            ]
        return dict(offset=dict(estimate=fmean(differences), n=len(differences)))

    def independent():
        rows = path.read_bytes().splitlines()[1:]
        nominal, actual = zip(*(map(int, row.split(b",")) for row in rows), strict=True)
        mean = Fraction(sum(actual) - sum(nominal), len(rows))
        return dict(offset=dict(estimate=float(mean), n=len(rows)))

    extra = (
        {}
        if not prior
        else dict(
            expected={"offset": prior["digest"]},
            reason="Reference and readout columns transposed in the fixture.",
        )
    )
    [node] = attest(
        Graph(state),
        protocol=TEST["protocol"],
        unit=TEST["unit"],
        context=SCOPE,
        sample=digest([state.project_id, "scan-1"]),
        lineage=state.project_id,
        measure=primary,
        reference=independent,
        notify=False,
        **extra,
    )
    return node


def exchange(source, target, node, *, revoke=False):
    src, dst = Graph(source), Graph(target)

    def authorize(actor, origin, recipient):
        return (
            actor == "alice"
            and origin
            == dict(
                scope=src.book.scope,
                owner=src.owner,
                id=node["id"],
                digest=node["digest"],
                operation="revoke" if revoke else "grant",
                expires=None,
            )
            and recipient == dict(scope=dst.book.scope, owner=dst.owner)
            and source.project_id in {"meter-a", "meter-b", "meter-c"}
            and target.project_id == "replication"
        )

    return src.grant(
        dst,
        node["id"],
        expected_digest=node["digest"],
        authorize=authorize,
        actor="alice",
        revoke=revoke,
    )


class Dispatcher:
    def __init__(self):
        self.calls = Counter()
        self.timeline = []
        self.reviewer = OfflineReviewer()

    async def tool(self, state, tool, *, error=False, **kwargs):
        result = await execute(tool, state, **kwargs)
        assert result["status"] == ("error" if error else "success"), (tool, kwargs, result)
        self.calls[kwargs.get("operation", tool)] += 1
        return result

    async def graph(self, state, operation, *, error=False, **args):
        return await self.tool(
            state, "research_learning", operation=operation, science=args, error=error
        )

    async def recall(self, state, section):
        return (await self.tool(state, "memory_recall", section=section))["snapshot"]

    async def count(self, state, phase, support, refute):
        data = (await self.graph(state, "check", predicate=TEST, conditions=SCOPE))["result"]
        assert (data["supports"], data["refutes"], data["independent"]) == (
            support,
            refute,
            support + refute,
        )
        self.timeline.append(
            dict(phase=phase, status=data["status"], support=support, refute=refute)
        )
        return data["status"]

    async def summarize(self, state):
        node = (
            await self.graph(
                state,
                "synthesize",
                title="Ambient instrument offsets",
                tests=[TEST],
                conditions=SCOPE,
            )
        )["node"]
        learning_review.kick(state, self.reviewer)
        await asyncio.gather(*learning_review._ACTIVE)
        [question] = (await self.graph(state, "frontier", query="Calibration drift"))["questions"]
        assert question["origin"] == "curator" and question["use"] == "review_only"
        rows = (await self.graph(state, "explore", query="Polarity hypothesis", kind="model"))[
            "nodes"
        ]
        [model] = [i for i in rows if i["origin"] == "curator"]
        detail = (await self.graph(state, "inspect", id=model["id"]))["view"]
        assert detail["node"]["falsifier"] and detail["use"] == "review_only"
        assert any(
            e["id"] == node["id"] and e["relation"] == "requires" for e in detail["relations"]
        )
        return node, model

    async def handoff(self, state, summary, revision, label):
        result = await self.tool(
            state,
            "memory_write",
            section="project",
            text=label,
            reason="Review only the current scoped instrument summary",
            next_step="Repeat a blinded calibration",
            science_id=summary["id"],
            expected_revision=revision,
        )
        assert result["revision"] == revision + 1
        continuity_memory.finish_run(state, "completed")

    async def grade(self, state, errors):
        frozen = await self.tool(
            state,
            "research_learning",
            operation="forecast",
            decision=dict(
                id="offset-trial",
                question="Does correction reduce error?",
                choice=encode(CHOICE),
                alternative="No adjustment",
                falsifier="Corrected absolute error is no smaller.",
            ),
        )
        residuals = [x - 1 for x in errors]
        passed = sum(map(abs, residuals)) < sum(map(abs, errors))
        response = await methods.record(
            state,
            self.reviewer,
            decision_id=frozen["decision_id"],
            choice=CHOICE,
            passed=passed,
            output=digest([errors, residuals]),
        )
        assert response["status"] == "checked"
        return passed


async def preferences(api, owner, lab):
    memory.ensure_skeleton(owner)
    record_human_input(owner, "以后" + PREFERENCE + "。")
    proposal = await api.tool(
        owner,
        "propose_profile_update",
        scope="user",
        section="## 汇报方式",
        new_content=PREFERENCE,
        reasoning="User requested a personal reporting convention.",
    )
    assert PREFERENCE not in (await api.recall(owner, "user"))["text"]
    inbox = personal_inbox(owner)
    [row] = inbox.pending()
    assert row["id"] == proposal["proposal_id"]
    inbox.resolve(row["id"], row["digest"], accept=True)
    record_human_input(owner, RULE)
    await api.tool(
        owner, "memory_write", section="law", text="图题注明测量单位", derived_from=[RULE]
    )
    assert "测量单位" in constitution_block(lab(node="_orchestrator"))
    donor = lab("meter-a", "_orchestrator")
    assert PREFERENCE in (await api.recall(donor, "user"))["text"]
    assert "图题注明测量单位" not in (constitution_block(donor) or "")
    await api.tool(
        lab(node="_orchestrator", actor="other"), "memory_recall", section="user", error=True
    )


async def choose_test(api, state):
    """Compare two proposed explanations before checking the original acquisition log."""
    reversal = "Swapping the leads flips the offset sign on a repeat 100 mm scan"
    ideas = []
    for title, probability in (("Lead reversal", 0.95), ("Readout transcription", 0.05)):
        item = dict(
            kind="model",
            title=title,
            statement=title + " can reverse the reported sign.",
            conditions=SCOPE,
            falsifier="The raw acquisition log excludes " + title,
            probes=[
                dict(event=reversal, probability=probability, cost=2),
                dict(event="Positive offset on a new meter", probability=0.5, cost=1),
                dict(event="Sign disagreement in another lab", probability=probability, cost=20),
            ],
        )
        ideas.append((await api.graph(state, "record", item=item))["node"]["id"])
    result = (await api.graph(state, "distinguish", ids=ideas, budget=2))["result"]
    [option] = result["options"]
    expected = 1 + 0.95 * math.log2(0.95) + 0.05 * math.log2(0.05)
    assert option["event"] == reversal and option["information_bits"] == pytest.approx(expected)
    no_test = (await api.graph(state, "distinguish", ids=ideas, budget=1))["result"]
    assert not no_test["options"]
    return option["information_bits"]


@pytest.mark.asyncio
async def test_scientific_continuity_across_fresh_runs(lab):
    api = Dispatcher()
    owner = lab(node="_orchestrator")
    await preferences(api, owner, lab)
    a, b, c = [lab("meter-" + key) for key in "abc"]
    target = lab()
    for state in (a, b, target):
        methods.register(
            state,
            cohort="calibration",
            topic="Offset correction",
            conditions=SCOPE,
            lineage=state.project_id,
            choices={"adjust": ["subtract-one", "raw"]},
            checker="absolute-error",
            nodes=["analysis"],
        )
    # A and B have disjoint held-out procedure checks. C will contribute an exception.
    A = measurement(a, [2, 1, 3])
    B = measurement(b, [3, 2, 4])
    C = measurement(c, [-1, -2, -3])
    assert await api.count(target, "before_grants", 0, 0) == "untested"
    assert not (await api.graph(target, "explore", kind="evidence"))["nodes"]
    assert await api.grade(a, [3, 4, 5])
    assert not (await api.tool(target, "list_skills", origin_filter="method"))["skills"]
    assert await api.grade(b, [2, 3, 4])
    [skill] = (await api.tool(target, "list_skills", origin_filter="method"))["skills"]
    identity = dict(family=skill["family_id"], revision=skill["revision"])
    load = await api.tool(target, "load_skill", name=identity["family"])
    assert encode(CHOICE) in load["body_markdown"]
    exchange(a, target, A)
    exchange(b, target, B)
    stranger = (await api.graph(lab(actor="other"), "check", predicate=TEST, conditions=SCOPE))[
        "result"
    ]
    assert stranger["status"] == "untested"
    assert await api.count(target, "two_sources", 2, 0) == "conditional"
    wrong = (await api.graph(target, "check", predicate=TEST, conditions={"bench": "heated"}))[
        "result"
    ]
    assert wrong["status"] == "untested"
    first, hypothesis = await api.summarize(target)
    await api.handoff(owner, first, 0, "Prepare matched ambient controls")
    reopened = lab(node="_orchestrator")
    assert (await api.recall(reopened, "project"))["science_id"] == first["id"]
    assert "Prepare matched" in situation_block(reopened, reopened.node_type)
    assert not (await api.recall(lab("meter-b", "_orchestrator"), "project"))["effective"]
    method = (
        await api.graph(
            target,
            "record",
            item=dict(
                kind="method",
                title="Correct instrument zero",
                statement="Subtract one millimetre when validated on separate controls.",
                conditions=SCOPE,
                links=[dict(relation="requires", target=first["id"])],
            ),
        )
    )["node"]
    link_args = dict(id=method["id"], expected_digest=method["digest"], **identity)
    assert (await api.graph(target, "bind_skill", **link_args))["binding"]["changed"]
    assert not (await api.graph(target, "bind_skill", **link_args))["binding"]["changed"]
    [reverse] = (await api.graph(target, "methods_for_skill", **identity))["methods"]
    assert reverse["id"] == method["id"] and not reverse["eligible"]
    fresh = lab()
    [direct] = (await api.graph(fresh, "inspect", id=method["id"]))["view"]["skills"]
    assert direct["revision"] == identity["revision"]
    exchange(c, target, C)
    assert await api.count(fresh, "new_counterexample", 2, 1) == "conflict"
    for stale in (first, hypothesis, method):
        await api.graph(fresh, "inspect", id=stale["id"], error=True)
    assert not (await api.graph(fresh, "methods_for_skill", **identity))["methods"]
    assert (await api.recall(reopened, "project"))["stale"] == "science_reference_unavailable"
    assert "Prepare matched" not in situation_block(reopened, reopened.node_type)
    conflict, _ = await api.summarize(fresh)
    assert conflict["id"] == first["id"] and conflict["revision"] > first["revision"]
    await api.handoff(reopened, conflict, 1, "Pause and check meter orientation")
    info = await choose_test(api, fresh)
    # Fix the reversed reading/reference columns. A new source revision requires a fresh grant.
    corrected = measurement(c, [1, 2, 3], prior=C)
    assert corrected["id"] == C["id"] and corrected["digest"] != C["digest"]
    with pytest.raises(ValueError, match="current"):
        exchange(c, fresh, C)
    assert await api.count(fresh, "correction_not_yet_granted", 2, 0) == "conditional"
    assert (await api.recall(reopened, "project"))["stale"] == "science_reference_unavailable"
    exchange(c, fresh, corrected)
    assert await api.count(fresh, "correction_granted", 3, 0) == "conditional"
    fixed, latest_hypothesis = await api.summarize(fresh)
    assert fixed["id"] == first["id"] and latest_hypothesis["id"] == hypothesis["id"]
    assert fixed["revision"] == 3 and latest_hypothesis["revision"] == 3
    assert not (await api.recall(reopened, "project"))["effective"]
    await api.handoff(lab(node="_orchestrator"), fixed, 2, "Validate on another instrument")
    assert await api.count(fresh, "curator_not_evidence", 3, 0) == "conditional"
    revised_method = (
        await api.graph(
            fresh,
            "record",
            id=method["id"],
            expected=method["revision"],
            item=dict(
                kind="method",
                title=method["title"],
                statement="Repeat a one millimetre correction on new controls.",
                conditions=SCOPE,
                links=[dict(relation="requires", target=fixed["id"])],
            ),
        )
    )["node"]
    await api.graph(fresh, "bind_skill", error=True, **link_args)
    updated = dict(link_args, expected_digest=revised_method["digest"])
    assert (await api.graph(fresh, "bind_skill", **updated))["binding"]["changed"]
    assert len((await api.graph(fresh, "inspect", id=method["id"]))["view"]["skills"]) == 1
    assert not await api.grade(fresh, [-1, -2, -3])
    await api.tool(fresh, "load_skill", name=identity["family"], error=True)
    assert not (await api.graph(fresh, "inspect", id=method["id"]))["view"]["skills"]
    assert not (await api.graph(fresh, "methods_for_skill", **identity))["methods"]
    exchange(a, fresh, A, revoke=True)
    assert await api.count(fresh, "grant_revoked", 2, 0) == "conditional"
    final = lab(node="_orchestrator")
    assert (await api.recall(final, "project"))["stale"] == "science_reference_unavailable"
    assert PREFERENCE in (await api.recall(final, "user"))["text"]
    assert "测量单位" in constitution_block(final)
    assert "Validate on another" not in encode(await api.recall(final, "episodes"))
    exchange(a, fresh, A)
    assert await api.count(fresh, "new_grant", 3, 0) == "conditional"
    assert not (await api.recall(final, "project"))["effective"]
    await api.graph(fresh, "inspect", id=fixed["id"], error=True)
    revalidated, _ = await api.summarize(fresh)
    assert revalidated["revision"] == 4
    assert not (await api.recall(final, "project"))["effective"]
    await api.handoff(final, revalidated, 3, "Recheck operating range")
    owner_again = lab(node="_orchestrator")
    assert (await api.recall(owner_again, "project"))["effective"]
    update = "本项目图题改为注明单位和量程"
    record_human_input(owner_again, update)
    await api.tool(
        owner_again,
        "memory_write",
        section="law",
        text="图题注明单位和量程",
        replaces="图题注明测量单位",
        derived_from=[update],
    )
    assert (await api.recall(owner_again, "project"))["stale"] == "instructions_changed"
    current = constitution_block(lab(node="_orchestrator"))
    assert "单位和量程" in current and "图题注明测量单位" not in current
    assert api.reviewer.routes["synthesis"] == 4 and api.reviewer.routes["procedure"] == 3
    print(
        "JOURNEY_TRACE "
        + encode(
            dict(
                phases=api.timeline,
                tool_counts=dict(api.calls),
                scripted_reviewer=dict(api.reviewer.routes),
                summary_revisions=4,
                estimated_information_bits=round(info, 6),
                changed_rule_invalidated_handoff=True,
                skill_failed_closed=True,
                handoff_reactivated_after_regrant=False,
            )
        )
    )
