"""A progress signal cannot certify an independent scientific result."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from core import continuous_research as cr
from core import research_progress as progress
from core.ledger import write_record
from core.research_observation import content_signal, material_signal, receipt_signals
from nodes.experiment.tools import ledger
from tests import test_continuous_research_decisions as decisions
from tests.test_continuous_research_turn_recovery import advance

project = decisions.project


@pytest.fixture
def owner(project):
    state, _ = project
    state.hook_state.update(
        autonomy_mode=cr.MODE,
        continuous_loop=True,
        continuous_phase="running",
        human_intake_ref={"id": "scope-1"},
    )
    state.unattended_submission_id = "original"
    return state


def digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def child(name, **extra):
    return dict(
        status="success",
        child_node_type="experiment",
        child_run_id=name,
        child_status="completed",
        **extra,
    )


def process(state, out, parallel=False):
    cr.note_child(state, {}, out)
    call = dict(name="run_node", result=out)
    if parallel:
        call = dict(name="run_nodes_parallel", result=dict(status="success", results=[out]))
    progress.note_batch(state, [call])
    advance(state, busy=True, calls=[call])
    return state.hook_state[progress.KEY]["turns"]


@pytest.mark.parametrize("parallel", [True, False])
@pytest.mark.parametrize("channel", ["experiment", "analysis", "workspace"])
def test_deliveries_compare_the_pinned_measurement_and_count_only_repeats(
    owner, monkeypatch, channel, parallel
):
    root = owner.project_worktree
    metadata = {}
    monkeypatch.setattr(
        "shared.lib.scientific_assessments.pinned_assessment", lambda *_: {"metadata": metadata}
    )
    pins = []
    for i in range(progress.RECONSIDER + 2):
        changed = i > progress.RECONSIDER
        raw = f"n,delta,timestamp\n32,{int(changed)},{i}\n# exported {i}\n"
        name = f"measure-{i}"
        note = f"execution.log {i}"
        if channel == "experiment":
            rows = []
            for slug, value in ((name, raw), ("log", note)):
                item = write_record(
                    root,
                    artifact_type="clean_results",
                    name=slug,
                    directory="experiments",
                    content=value,
                    produced_by_node_type="experiment",
                )
                rows.append(
                    dict(
                        artifact_id=item["id"],
                        content_hash=item["content_hash"],
                        version=item["version"],
                    )
                )
            pins.append(rows[0]["content_hash"])
            out = child(name, study_comparison_result=dict(returned_artifacts=rows))
        else:
            path = root / (name + ".csv")
            path.write_text(raw)
            log = root / "execution.log"
            log.write_text(note)
            if channel == "analysis":
                metadata["evidence_observations"] = [
                    dict(path=str(x), status="available", sha256=digest(x.read_text()))
                    for x in (path, log)
                ]
                out = decisions.opinion(name)
            else:
                out = child(name, current_delivery=dict(workspace_paths=[path.name, log.name]))
        assert process(owner, out, parallel) == (0 if changed else i)
        assert cr.needs_action(owner) == (i == progress.RECONSIDER)
    if pins:
        assert len(set(pins)) == len(pins)
    assert "_manuscript_evidence_review" not in owner.hook_state


def test_observe_archive_not_minted_sample_names(owner):
    def make(child_id, labels):
        root = owner.root.parent / child_id
        folder = ledger.ledger_dir(SimpleNamespace(root=root)) / "measurements"
        folder.mkdir(parents=True)
        pred = json.dumps({"arm": {"predictions": labels}})
        truth = json.dumps(labels)
        for text in (pred, truth):
            (folder / digest(text)).write_text(text)
        observation = dict(
            labels_sha256=digest(truth),
            predictions_sha256=digest(pred),
            nonce=child_id,
            counts={"arm": {"numerator": 1, "denominator": 1}},
            conformance="passed",
        )
        return dict(observations=[observation], child_run_id=child_id)

    first = make("a", {"heldout01": "yes"})
    copy = make("b", {"heldout01": "yes"})
    new = make("c", {"heldout02": "yes"})
    first_signals = list(receipt_signals(owner, first))
    assert first_signals and first_signals == list(receipt_signals(owner, copy))
    assert first_signals != list(receipt_signals(owner, new))
    new["observations"][0]["labels_sha256"] = "a" * 64
    assert not list(receipt_signals(owner, new))
    assert not list(receipt_signals(owner, {**first, "child_run_id": "../b"}))


def test_metadata_and_export_aliases_do_not_accumulate(owner):
    for i in range(progress.RECONSIDER + 1):
        path = owner.project_worktree / "scores.json"
        path.write_text(
            json.dumps(
                {
                    "counts": [2, 1],
                    "note": f"trial {i}",
                    "job_id": str(i),
                    "seed": i,
                    "logs": ["started", str(i)],
                    "timestamp": f"time-{i}",
                }
            )
        )
        out = child(
            str(i),
            current_delivery=dict(workspace_paths=[path.name], artifact_ids=[f"made-up-{i}"]),
        )
        assert process(owner, out) == i
    assert cr.needs_action(owner)
    path.write_text(json.dumps({"counts": [2, 2]}))
    assert process(owner, out) == 0


def test_never_project_changed_or_escaped_bytes(owner, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text('{"n": 21}')
    root = owner.project_worktree
    (root / "redirect").symlink_to(outside)
    path = root / "result.json"
    path.write_text('{"n": 22}')
    for name in (str(outside), "../outside", "redirect", "result.json"):
        assert material_signal(owner, dict(path=name, sha256="previous")) == "previous"
    assert not material_signal(owner, {"path": "redirect"})
    assert not content_signal("execution.log 765")
    assert content_signal('{"a":2,"latency":0}') != content_signal('{"a":2,"latency":0.1}')


def test_unrelated_complete_turn_not_excused_by_background_delivery(owner):
    path = owner.project_worktree / "latest.csv"
    path.write_text("hits,n\n4,32")
    cr.note_child(owner, {}, child("bg", current_delivery=dict(workspace_paths=[path.name])))
    for _ in range(progress.RECONSIDER):
        advance(owner, busy=True)
    assert cr.needs_action(owner)


def test_json_lines_and_sample_names_are_not_independent_samples():
    first = '{"sample_id":1,"delta":0}\n{"sample_id":2,"delta":1}'
    renamed = '{"sample_id":3,"delta":0}\n{"log":"ok"}\n{"sample_id":9,"delta":1}'
    assert content_signal(renamed) == content_signal(first)
    assert content_signal(renamed.replace('"delta":1', '"delta":2')) != content_signal(first)
    assert content_signal('{"timestamp":7}\n{"logs":["finished"]}') is None


def test_progress_watch_does_not_materialize_large_or_historical_records(owner, monkeypatch):
    from core import research_observation

    original = write_record(
        owner.project_worktree, artifact_type="clean_results", name="matrix",
        directory="experiments", content="a" * 64, produced_by_node_type="experiment"
    )
    row = dict(artifact_id=original["id"], version=1, content_hash=original["content_hash"])
    monkeypatch.setattr(research_observation, "_LIMIT", 16)

    def no_lookup(*args):
        raise AssertionError("Do not load historical records to count stagnation")

    monkeypatch.setattr("core.review_revision._record", no_lookup)
    assert material_signal(owner, row) == original["content_hash"]
    write_record(owner.project_worktree, artifact_type="clean_results", name="matrix",
                 directory="experiments", content="other", produced_by_node_type="experiment")
    assert material_signal(owner, row) == original["content_hash"]
