"""Facts bound to the assigned review, without importing earlier opinions."""

from dataclasses import replace
from types import SimpleNamespace
import io

import pytest

from core import materials
from core.decision_context import DecisionContext, MissingContext
from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
from core.project_review_scope import bind
from core.state import State
from nodes.writing.tests.test_rebuttable_review import _bound_author, _reviewer

SLOT = "review_evidence"


async def _context(reviewer, previous=()):
    ctx = HookContext(
        SimpleNamespace(node_type=reviewer.node_type),
        reviewer,
        list(previous),
        2 if previous else 1,
    )
    ctx.messages.extend(await run_on_turn_start(list_hooks([SLOT]), ctx))
    return ctx


@pytest.mark.asyncio
async def test_frozen_checks_keep_negative_observations_and_explicit_gaps(tmp_path):
    author = _bound_author(tmp_path)
    study = [
        {
            "test_id": "primary",
            "comparison": "treatment vs control",
            "sources_current": True,
            "conformance": "passed",
            "observations": [
                {
                    "attempt": 1,
                    "rule": "gain",
                    "threshold": 0.2,
                    "value": 0.05,
                    "counts": {"control": {"numerator": 3, "denominator": 24}},
                    "conformance": "failed",
                },
                {"attempt": 2, "threshold": 0.2, "value": 0.25, "conformance": "passed"},
            ],
            "assessment": "previous judgment",
            "decision_history": ["secret rebuttal"],
        },
        {"test_id": "secondary", "sources_current": False, "observations": []},
    ]
    record = author.save_artifact(
        "manuscript",
        "study",
        "Data summary",
        metadata={
            "review_request": {"kind": "full"},
            "evidence_manifest": {"study_comparisons": study},
            "revision_context": {"opinion": "old review"},
        },
    )
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {
        "source_node_type": "writing",
        "artifact_id": record["id"],
        "subject_version": record["version"],
        "independent_read": True,
    }
    ctx = await _context(reviewer)
    (packet,) = ctx.messages
    assert '"denominator":24' in packet.content and '"value":0.05' in packet.content
    assert '"value":0.25' in packet.content and "no bound measurement" in packet.content
    assert "denominators unavailable" in packet.content
    assert all(
        x not in packet.content for x in ("previous judgment", "secret rebuttal", "old review")
    )
    with pytest.raises(MissingContext, match="required_reader_unavailable"):
        DecisionContext.capture(ctx, [])
    decision = DecisionContext.capture(ctx, [{"function": {"name": "read_artifact"}}])
    changed = replace(packet, content=packet.content.replace("0.05", "0.06"))
    assert decision.verify([changed])[0][0] == packet
    assert (await _context(reviewer, [changed])).messages == [packet]
    assert (await _context(reviewer)).messages == [packet]
    reviewer.hook_state["node_inputs"]["subject_version"] += 1
    assert "0.05" not in (await _context(reviewer, [packet])).messages[0].content


@pytest.mark.asyncio
async def test_pinned_material_allocation_and_current_byte_mismatch(tmp_path):
    author = _bound_author(tmp_path)
    state = State.new(
        "_orchestrator",
        author.root.parent,
        project_id=author.project_id,
        project_worktree=author.project_worktree,
    )
    a = materials.place(
        state.project_worktree,
        "intake.csv",
        io.BytesIO(b"slide,sample,arm\na,X-2,control\nb,X-2,exposed\n"),
        uploaded_by="user",
    )[0]
    materials.place(
        state.project_worktree, "excluded.csv", io.BytesIO(b"private"), uploaded_by="user"
    )
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = bind(
        state, {"source_node_type": "_project", "material_paths": [a.path]}
    )
    (packet,) = (await _context(reviewer)).messages
    assert "X-2,control" in packet.content and "X-2,exposed" in packet.content
    assert a.sha256 in packet.content and "private" not in packet.content
    assert not reviewer.hook_state.get("project_material_reads")
    path = state.project_worktree / a.path
    path.unlink()
    path.write_text("changed table")
    (refreshed,) = (await _context(reviewer, [packet])).messages
    assert "version mismatch" in refreshed.content and "changed table" not in refreshed.content


@pytest.mark.asyncio
@pytest.mark.parametrize("counterexample", [False, True])
async def test_budgeted_view_preserves_whole_arms_and_prioritises_contrary_data(
    tmp_path, counterexample
):
    author = _bound_author(tmp_path)
    study = [
        {
            "test_id": f"test-{i}",
            "sources_current": True,
            "conformance": "passed",
            "observations": [
                {
                    "rule": "minimum",
                    "threshold": 0.9,
                    "value": 0.95,
                    "conformance": "passed",
                    "counts": {"arm": {"numerator": 19, "denominator": 20}},
                }
            ],
        }
        for i in range(40)
    ]
    if counterexample:
        last = study[-1]
        last["conformance"] = "failed"
        last["observations"][0].update(
            value=0.3, conformance="failed", counts={"arm": {"numerator": 6, "denominator": 20}}
        )
    record = author.save_artifact(
        "manuscript",
        "study",
        "Data summary",
        metadata={"evidence_manifest": {"study_comparisons": study}},
    )
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {
        "source_node_type": "writing",
        "artifact_id": record["id"],
        "subject_version": record["version"],
    }
    (packet,) = (await _context(reviewer)).messages
    assert '"omitted": 0' not in packet.content
    assert (
        "no bound measurement" not in packet.content
        and "denominators unavailable" not in packet.content
    )
    assert '"numerator":19,"denominator":20' in packet.content
    assert ('"numerator":6,"denominator":20' in packet.content) == counterexample
    assert ('"test_id":"test-39"' in packet.content) == counterexample


@pytest.mark.asyncio
async def test_temporary_gap_is_retried_and_a_failure_in_a_long_series_is_not_hidden(
    tmp_path, monkeypatch
):
    from nodes._reviewer import evidence

    author = _bound_author(tmp_path)
    reviewer = _reviewer(author)
    observations = [{"attempt": i, "conformance": "passed", "value": 0.92} for i in range(60)]
    observations[-1].update(conformance="failed", value=0.09)
    record = author.save_artifact(
        "manuscript",
        "study",
        "results",
        metadata={
            "evidence_manifest": {
                "study_comparisons": [{"test_id": "critical", "observations": observations}]
            }
        },
    )
    reviewer.hook_state["node_inputs"] = {
        "source_node_type": "writing",
        "artifact_id": record["id"],
        "subject_version": record["version"],
    }
    with monkeypatch.context() as m:

        def offline(*args):
            raise OSError("temporarily unavailable")

        m.setattr(evidence, "_record", offline)
        gap = await _context(reviewer)
        assert "could not be verified" in gap.messages[0].content
    ready = await _context(reviewer, gap.messages)
    (packet,) = ready.messages
    assert all(
        value in packet.content
        for value in (
            '"test_id":"critical"',
            '"conformance":"failed"',
            '"value":0.09',
            '"total_observations":60',
        )
    )
    ready.harness.hook_config = {SLOT: {"include_supplement": False}}
    muted = replace(ready, requirements=[])
    assert not await run_on_turn_start(list_hooks([SLOT]), muted)
    assert not muted.messages and not muted.requirements
