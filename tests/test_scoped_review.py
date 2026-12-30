"""7B regression at the shared child return, checkpoint and model turn boundaries."""
import asyncio
import hashlib
import json

import pytest

from core import review_reader, scoped_review as review
from core.comparison_probe import late_factors
from core.conversation_store import restore_snapshot, state_snapshot
from core.llm import LLMResponse
from core.loader import load_harness
from core.research_intake import record_human_input
from shared.tools.run_node import _finish_child
from tests.test_planned_task_proposals import project  # noqa: F401
from tests.test_study_feedback import _run


# Reduced from the 7B incident. Same training assignment, name swap at evaluation.
BAD = '''
def fit(base, mode, name):
    physical = train(base, mode)
    log(name, physical)
    return physical

def main():
    cases = [('a', 'fixed', False), ('b', 'span', False), ('c', 'fixed', True)]
    for name, mode, flip in cases:
        if exhausted():
            log('stopped at', name)
            break
        weights = fit(base, mode, name)
        labels = (1, 0) if flip else (0, 1)
        score(weights, labels)
'''
GOOD = BAD.replace('mode, name)', 'mode, name, flip)').replace('train(base, mode)', 'train(base, mode, flip)')
QUOTE = 'weights = fit(base, mode, name)'
SCRIPT = "experiments/run.py"


def _project(project):
    parent, _ = project
    parent.session_id = "study"
    record_human_input(parent, "Does exchanging the training assignments reverse function?")
    parent.hook_state["autonomy_mode"] = "continuous_research"
    return parent


def _experiment(parent, src=BAD, name="a", status="incomplete"):
    child = _run(parent, "experiment")
    path = parent.project_worktree / SCRIPT
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(src.encode())
    identity = {"kind": "file", "sha256": hashlib.sha256(src.encode()).hexdigest()}
    checks = [{"assessment_kind": "delivery_object", "passed": True, "declaration_indices": [0],
               "evidence": {"identity_now": identity}}]
    child.save_artifact("raw_results", name, json.dumps({"declared_deliverables": [{"path": SCRIPT}]}))
    child.save_artifact("clean_results", name, json.dumps({"evaluation": {"checks": checks}}))
    child.save_artifact("experiment_log", name, "Fixed groups: 0/8, 4/8 in both arms. Identical predictions.")
    s = dict(status=status, run_id=child.run_id, artifacts=child.list_artifacts(own_only=True))
    return _finish_child(parent, "experiment", {"task": "Exchange training assignments"},
                         s, load_harness("experiment"), None, dispatch_id="dispatch-" + name)


def _reply(status="downstream_only", quote=QUOTE):
    finding = dict(status=status, ref=SCRIPT, quote=quote, claim="training role swapped",
                   basis="Only labels exchanged after fit.", next="Check physical groups during fit.")
    return LLMResponse(content=json.dumps(finding), tool_calls=[], finish_reason="stop",
                       usage={"total_tokens": 321})


class Reader:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.seen = []

    def spawn_silent(self):
        return self

    async def chat(self, messages, **options):
        assert options["tools"] is None and options["max_retries"] == 0
        self.seen.append(json.loads(messages[-1].content))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return await result()
        return result


async def finish(state, llm):
    messages = []
    review.advance(state, llm, messages)
    await asyncio.wait_for(state._scoped_reader, 3)
    review.advance(state, llm, messages)
    return messages


@pytest.mark.asyncio
async def test_real_partial_return_unregistered_7b_finds_the_late_factor(project):
    parent = _project(project)
    result = _experiment(parent)
    assert result["child_status"] == "incomplete"
    assert result["study_comparison_result"]["comparison"]["inferred_after_return"]
    lead, = result["evidence_review"]["leads"]
    assert lead["call"] == "fit" and lead["rows"] == [1, 3]
    assert lead["first_used_later"] == ["flip"]
    reader = Reader(_reply())
    messages = await finish(parent, reader)
    job, = parent.hook_state[review.KEY].values()
    assert job["status"] == "downstream_only", job
    assert QUOTE in reader.seen[0]["sources"][0]["excerpt"]
    assert len(messages) == 1 and "physical groups" in messages[0].content
    assert not parent.hook_state.get("pending_post_node_flow")
    assert parent.tokens_used == 321


@pytest.mark.asyncio
async def test_equal_outputs_do_not_establish_an_invalid_intervention(project):
    parent = _project(project)
    result = _experiment(parent, GOOD)
    assert result["evidence_review"]["leads"] == []
    reader = Reader(_reply("no_objection", "train(base, mode, flip)"))
    await finish(parent, reader)
    job, = parent.hook_state[review.KEY].values()
    assert job["status"] == "no_objection" and "approved" not in job


@pytest.mark.asyncio
async def test_timeout_and_truncation_recover_only_reader(project):
    parent = _project(project)
    first = _experiment(parent)
    first_run = first["child_run_id"]
    reader = Reader(TimeoutError(), LLMResponse(content="", tool_calls=[], finish_reason="length", usage={}))
    messages = await finish(parent, reader)
    job, = parent.hook_state[review.KEY].values()
    assert job["attempts"] == 2 and job["status"] == "unverified"
    assert "unverified" in messages[0].content and len(reader.seen) == 2
    review.observe(parent, {"task": "Exchange training assignments"}, first)
    review.advance(parent, reader, [])
    assert len(parent.hook_state[review.KEY]) == 1
    assert first["child_run_id"] == first_run and first["status"] == "incomplete"
    assert _experiment(parent, GOOD, "other", "completed")["status"] == "success"


@pytest.mark.asyncio
async def test_ongoing_review_does_not_hold_an_independent_dispatch_or_rewrite_evidence(project):
    parent = _project(project)
    started = asyncio.Event()
    resume = asyncio.Event()

    async def wait():
        started.set()
        await resume.wait()
        return _reply()

    first = _experiment(parent)
    reader = Reader(wait, _reply("no_objection", "train(base, mode, flip)"))
    review.advance(parent, reader, [])
    await asyncio.wait_for(started.wait(), 2)
    # The original reader holds a detached snapshot, never the shared worktree.
    second = _experiment(parent, GOOD, "other", "completed")
    assert second["status"] == "success" and not parent._scoped_reader.done()
    assert first["evidence_review"]["status"] == "queued"
    resume.set()
    await finish(parent, reader)
    one, two = parent.hook_state[review.KEY].values()
    assert one["status"] == "downstream_only" and two["status"] == "no_objection"
    assert QUOTE in reader.seen[0]["sources"][0]["excerpt"]
    assert len(reader.seen) == 2


@pytest.mark.asyncio
async def test_recovery_rechecks_versions_and_ignores_late_findings(project):
    parent = _project(project)
    _experiment(parent)
    started = asyncio.Event()
    resume = asyncio.Event()

    async def wait():
        started.set()
        await resume.wait()
        return _reply()

    reader = Reader(wait)
    review.advance(parent, reader, [])
    await asyncio.wait_for(started.wait(), 2)
    saved = json.loads(json.dumps(state_snapshot(parent)))
    _run(parent, "experiment").save_artifact("experiment_log", "a", "New evaluation.")
    resume.set()
    assert not await finish(parent, reader)
    job, = parent.hook_state[review.KEY].values()
    assert job["status"] == "superseded" and "finding" not in job
    restore_snapshot(parent, saved)
    assert not await finish(parent, reader)
    assert len(reader.seen) == 1


@pytest.mark.asyncio
async def test_one_spent_attempt_survives_restart_without_duplicate_training(project):
    parent = _project(project)
    _experiment(parent)
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Event().wait()

    reader = Reader(hang, _reply())
    review.advance(parent, reader, [])
    await asyncio.wait_for(started.wait(), 2)
    saved = json.loads(json.dumps(state_snapshot(parent)))
    review.release(parent)
    with pytest.raises(asyncio.CancelledError):
        await parent._scoped_reader
    restore_snapshot(parent, saved)
    await finish(parent, reader)
    job, = parent.hook_state[review.KEY].values()
    assert job["status"] == "downstream_only" and job["attempts"] == 2
    assert len(reader.seen) == 2


@pytest.mark.asyncio
async def test_changed_source_cannot_replace_an_old_revision(project):
    parent = _project(project)
    _experiment(parent)
    (parent.project_worktree / SCRIPT).write_text(GOOD)
    reader = Reader()
    await finish(parent, reader)
    job, = parent.hook_state[review.KEY].values()
    assert job["status"] == "unverified" and job["reason"] == "snapshot_changed"
    assert not reader.seen


@pytest.mark.asyncio
async def test_duplicate_unbound_quote_and_noncritical_work_never_create_a_loop(project):
    parent = _project(project)
    out = _experiment(parent)
    review.observe(parent, {"task": "Exchange training assignments"}, out)
    reader = Reader(_reply(quote="not in evidence"), _reply(quote="also invented"))
    await finish(parent, reader)
    job, = parent.hook_state[review.KEY].values()
    assert job["status"] == "unverified" and "finding" not in job
    for node in ("_reviewer", "_curator", "literature"):
        result = {"child_node_type": node}
        review.observe(parent, {}, result)
        assert "evidence_review" not in result
    assert len(reader.seen) == 2


@pytest.mark.asyncio
async def test_stop_repair_cycle_on_renamed_runs(project):
    parent = _project(project)
    reader = Reader(_reply(), _reply(), _reply())
    for name in ("try1", "try2", "renamed"):
        _experiment(parent, BAD + "\n# change " + name, name=name)
        await finish(parent, reader)
    assert [j.get("repair_limit", False) for j in parent.hook_state[review.KEY].values()] == [False, False, True]


def test_probe_only_marks_syntactic_leads_and_does_not_execute_source(tmp_path):
    outside = tmp_path / "should-never-exist"
    assert not late_factors(f"open({str(outside)!r},'w')")
    assert not outside.exists()
    assert not late_factors("invalid syntax!")
    assert not late_factors(BAD.replace("mode, name)", "mode, name)").replace("train(base, mode)", "train(base, name)"))
    assert not late_factors(BAD.replace("base, mode, name)", "base, mode, name, flip)"))
    assert late_factors(BAD.replace("flip", "factor").replace("fit", "simulate"))[0]["call"] == "simulate"


def _case(parent, name, dependency=None):
    child = _run(parent, "analysis")
    observations = []
    if dependency:
        observations.append(dict(status="available", artifact_id=dependency["id"],
                                 version=dependency["version"], content_hash=dependency["content_hash"]))
    saved = child.save_artifact("analysis_report", name, "Narrow claim from primary evidence",
                                metadata={"evidence_observations": observations})
    record = child.read_artifact(saved["id"])
    pin = dict(artifact_id=saved["id"], version=record["version"], content_hash=record["content_hash"])
    parent.hook_state["_manuscript_evidence_review"] = {"report": pin}
    out = dict(child_run_id=child.run_id, child_node_type="analysis", child_status="completed",
               returned_assessment=pin, all_child_artifacts=child.list_artifacts(own_only=True))
    review.observe(parent, {"task": "Assess the paper's main claim"}, out)
    assert out["evidence_review"].get("use") == "manuscript", out
    return pin


def _article_reply(pin, status):
    response = _reply(status, "Narrow claim")
    response.content = json.dumps({**json.loads(response.content), "ref": pin["artifact_id"]})
    return response


@pytest.mark.asyncio
async def test_article_reads_linked_findings_no_project_wide_veto(project, monkeypatch):
    from core import manuscript_evidence as article

    state = _project(project)
    out = _experiment(state)
    dep = next(r for r in out["all_child_artifacts"] if r["type"] == "experiment_log")
    specific = _case(state, "specific", dep)
    independent = _case(state, "independent")
    reader = Reader(_reply(), _article_reply(specific, "defect"), _article_reply(independent, "no_objection"))
    await finish(state, reader)
    assert reader.seen[1]["upstream"][0]["status"] == "downstream_only"
    assert not reader.seen[2]["upstream"]
    assert "downstream_only" in review.analysis_context(state)
    monkeypatch.setattr(article, "_current_review", lambda *_: specific)
    hold = article.before_manuscript(state, {"complete_manuscript": True})
    assert hold["error_code"] == "challenged_manuscript_case" and not hold["child_started"]
    assert not article.before_manuscript(state, {"writing_work": {"scope": "focused_edit"}})
    assert not review.for_use(state, {**specific, "version": 99})
    monkeypatch.setattr(article, "_current_review", lambda *_: independent)
    target = {"complete_manuscript": True, "task": "Prepare the article."}
    assert not article.before_manuscript(state, target)
    assert "downstream_only" not in target["task"]
    assert "no_objection" in target["task"]


@pytest.mark.asyncio
async def test_incomplete_reader_has_bounded_exit_no_user_pause(project, monkeypatch):
    state = _project(project)
    pin = _case(state, "timeout")
    monkeypatch.setattr(review_reader, "TIMEOUT", 0.02)
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Event().wait()

    reader = Reader(hang, hang)
    review.advance(state, reader, [])
    await asyncio.wait_for(started.wait(), 1)
    assert review.apply_to_article(state, pin, {})["error_code"] == "reviewing_manuscript_case"
    await asyncio.wait_for(state._scoped_reader, 1)
    inputs = {"task": "Prepare a paper"}
    assert review.apply_to_article(state, pin, inputs) is None
    assert "unverified" in inputs["task"] and "TimeoutError" in inputs["task"]
    assert not state.hook_state.get("pending_post_node_flow")


@pytest.mark.asyncio
async def test_normal_agent_loop_delivers_one_notice_without_requesting_permission(project):
    from core.agent_loop import run_loop
    from core.llm import LLMMessage

    parent = _project(project)
    _experiment(parent)
    reader = Reader(_reply())

    class Coordinator:
        calls = 0

        def spawn_silent(self):
            return reader

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                await asyncio.wait_for(parent._scoped_reader, 2)
                return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
                    "id": "next", "type": "function",
                    "function": {"name": "query_budget", "arguments": "{}"}}])
            assert self.calls == 2
            assert len([m for m in messages if "downstream_only" in (m.content or "")]) == 1
            return LLMResponse(content="Evaluation only. No training claim.", tool_calls=[],
                               finish_reason="stop", usage={})

    coordinator = Coordinator()
    result = await run_loop(load_harness("_orchestrator"), parent,
                            [LLMMessage(role="user", content="Inspect the comparison.")], coordinator)
    assert result.status == "completed", result
    assert len(reader.seen) == 1


@pytest.mark.asyncio
async def test_same_implementation_reuses_only_source_observation(project):
    state = _project(project)
    _experiment(state, BAD, "first")
    _experiment(state, BAD, "rerun")
    reader = Reader(_reply())
    await finish(state, reader)
    first, second = state.hook_state[review.KEY].values()
    assert len(reader.seen) == 1
    assert second["reused_from"] == first["run"]
    assert second["status"] == "downstream_only" and second["attempts"] == 0
    assert not second.get("approved")


@pytest.mark.asyncio
async def test_cancelled_owner_releases_same_tick_without_silent_approval(project):
    state = _project(project)
    pin = _case(state, "released")
    reader = Reader()
    review.advance(state, reader, [])
    review.release(state)
    target = {}
    assert review.apply_to_article(state, pin, target) is None
    assert "no_objection" not in target["task"]
    assert not reader.seen
    with pytest.raises(asyncio.CancelledError):
        await state._scoped_reader


def test_plain_work_and_service_nodes_do_not_trigger_a_reader(project):
    parent, _ = project
    out = _experiment(parent, status="completed")
    assert out["status"] == "success"
    assert review.KEY not in parent.hook_state and "evidence_review" not in out


def test_original_7b_condition_table_and_counterfactual():
    # Reduced from the actual call site. No imports or execution of producer code.
    src = """
def train_subspace(model, layer, rank, u_mode, labels, prompts, gold, epochs, batch_size, tag, B_r):
    log(tag, 'training')
    return update(model, labels, u_mode, B_r)

def main():
    conds = [('assigned_fixedU', 'svd', 'fixed', 'assigned'),
             ('assigned_spanU', 'svd', 'span', 'assigned'),
             ('swapped_fixedU', 'svd', 'fixed', 'swapped'),
             ('random_ch_fixedU', 'rand', 'fixed', 'random_ch')]
    for cond_name, basis_kind, u_mode, patch_mode in conds:
        B_r = svd_basis[R] if basis_kind == 'svd' else rand_basis[R]
        tr, U, V = train_subspace(model, LAYER, R, u_mode, train_labels, prompts_s0,
                                  gold_ids, L.EPOCHS, L.BS_LABELS, cond_name, B_r)
        if patch_mode == 'assigned':
            gmap = {'G1': B_svd1, 'G2': B_svd2}
        elif patch_mode == 'swapped':
            gmap = {'G1': B_svd2, 'G2': B_svd1}
        eval_condition(model, U, V, gmap)
"""
    lead, = late_factors(src)
    assert lead["rows"] == [1, 3] and lead["first_used_later"] == ["patch_mode"]
    changed = src.replace("cond_name, B_r)", "cond_name, B_r, patch_mode)").replace(
        "tag, B_r):", "tag, B_r, assignment):").replace("labels, u_mode, B_r)", "labels, u_mode, B_r, assignment)")
    assert not late_factors(changed)
