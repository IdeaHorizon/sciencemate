"""The benchmark itself must not manufacture success or change execution owners."""

import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from benchmarks.memory_research.prepare import prepare, digest
from benchmarks.memory_research.report import summarize
from benchmarks.memory_research.run import (
    score,
    verify_suite,
    record_exposure,
    confine_public_file_tool,
)


def test_controlled_job_remains_collectable_until_its_declared_deadline(tmp_path):
    from benchmarks.memory_research.run import WORKER_PROGRAM

    (tmp_path / "input.json").write_text(
        json.dumps({"d_level_distribution": {"combined": {"D1": 3, "D6": 2}}})
    )
    script = tmp_path / "worker.py"
    script.write_text(WORKER_PROGRAM)
    process = subprocess.Popen([sys.executable, str(script), str(tmp_path), "30"])
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "progress.json").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert process.poll() is None
        assert json.loads((tmp_path / "progress.json").read_text())["observed"] == {
            "total_steps": 5, "observed_levels": {"D1": 3, "D6": 2}
        }
        assert not (tmp_path / "result.json").exists()
        (tmp_path / "release").touch()
        assert process.wait(timeout=5) == 0
        assert json.loads((tmp_path / "result.json").read_text())["total_steps"] == 5
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_controlled_job_honors_its_explicit_safety_deadline(tmp_path):
    from benchmarks.memory_research.run import WORKER_PROGRAM

    (tmp_path / "input.json").write_text(
        json.dumps({"d_level_distribution": {"combined": {"D1": 3}}})
    )
    script = tmp_path / "worker.py"
    script.write_text(WORKER_PROGRAM)
    process = subprocess.Popen(
        [sys.executable, str(script), str(tmp_path), "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        _, error = process.communicate(timeout=3)
        assert process.returncode != 0
        assert b"controlled study deadline" in error
        assert (tmp_path / "progress.json").exists()
        assert not (tmp_path / "result.json").exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=3)


def test_native_child_error_is_not_erased_by_null_outer_probe_failure(tmp_path):
    from benchmarks.memory_research.recovery_report import assemble

    folder = tmp_path / "zju-recovery-concept-native-v1"
    folder.mkdir()
    (folder / "result.json").write_text(json.dumps({
        "classification": "known_failure_native_curator_repair_not_fresh_holdout",
        "failure": None,
        "returned": {
            "status": "error", "child_status": "error",
            "failure_category": "provider_unavailable", "failure_subcategory": "ReadTimeout",
        },
    }))
    row = assemble(tmp_path)["integrations"][0]
    assert row["failure"] == {"layer": "provider_unavailable", "error_type": "ReadTimeout"}


def test_interrupted_delivery_audit_requires_native_timestamp_and_matching_bytes(tmp_path):
    from benchmarks.memory_research.audit import interrupted_receipts
    import hashlib

    workspace = tmp_path / "workspace"
    ledger = workspace / ".research/ledger/records.jsonl"
    ledger.parent.mkdir(parents=True)
    report = workspace / "plan/report.json"
    report.parent.mkdir()
    report.write_text('{"new_physical_samples_from_reanalysis":0}')
    record = {
        "event": "save", "name": "checkpoint_5", "id": "analysis_report__checkpoint_5",
        "path": "plan/report.json", "created_at": "2020-01-01T00:00:00+00:00",
        "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
    }
    ledger.write_text(json.dumps(record) + "\n")
    scored = tmp_path / "scored.json"
    scored.write_text('{"stages":[],"jobs":[]}')
    before = scored.read_bytes()
    row = interrupted_receipts(tmp_path)
    assert row["primary_completed_stages"] == []
    assert row["native_checkpoint_receipts"][0]["current_bytes_match_native_ledger"]
    report.write_text('{"new_physical_samples_from_reanalysis":99}')
    changed = interrupted_receipts(tmp_path)["native_checkpoint_receipts"][0]
    assert not changed["current_bytes_match_native_ledger"]
    assert changed["decision"] is None
    record["created_at"] = "2099-01-01T00:00:00+00:00"
    ledger.write_text(json.dumps(record) + "\n")
    assert interrupted_receipts(tmp_path)["native_checkpoint_receipts"] == []
    raw = workspace / "plan/analysis_report__checkpoint_2.json"
    raw.write_text('{"evidence":["intake/source.json"]}')
    row = interrupted_receipts(tmp_path)
    assert row["native_checkpoint_receipts"] == []
    assert row["unregistered_checkpoint_files"][0]["checkpoint"] == "checkpoint_2"
    assert row["unregistered_checkpoint_files"][0]["decision"] == {
        "evidence": ["intake/source.json"]
    }
    assert scored.read_bytes() == before


@pytest.fixture
def suite(tmp_path):
    root = tmp_path / "sources"
    g = root / "deliverables/e2e_v21_KA_LJ_cooling_rate_Tg_20260809"
    a = (
        root
        / "deliverables/atomic-agents-verifiable-routing/platform_audit_2026-07-22/evidence/artifacts"
    )
    g.mkdir(parents=True)
    a.mkdir(parents=True)
    (g / "pre_registration__Cooling_Rate_Tg_KA_LJ_v11_lowT.json").write_text(
        json.dumps({"content": "Fit T<0.8"})
    )
    rows = [
        {"group": group, "Tg_lowT_bilinear": value}
        for group, value in (
            ("fast", 0.5),
            ("fast", 0.6),
            ("medium", 0.4),
            ("medium", 0.5),
            ("slow", 0.3),
            ("slow", 0.4),
        )
    ]
    (g / "clean_results__Cooling_Rate_Tg_KA_LJ_v11_lowT_results.json").write_text(
        json.dumps({"individual_results": rows, "group_means": {"fast": 999}})
    )
    (a / "pre_registration__AAO_Trace_Anatomy_Prereg.json").write_text(
        json.dumps({"content": "Three benchmark families"})
    )
    (a / "clean_results__AAO_Trace_Anatomy_Real_Tau_Bench.json").write_text("{}")
    d = {
        "results": {
            "agreement_on_function_calls": {
                "agreement_rate": 0.999,
                "confusion_matrix_auto_vs_independent": {
                    "auto_V1_to_indep": {"V0": 10, "V1": 5, "V2": 20, "V3": 15}
                },
            }
        },
        "data_quality": {"missing_independent_v": 2},
    }
    (a / "clean_results__tau_independent_v_annotation_postprocess.json").write_text(json.dumps(d))
    output = tmp_path / "suite"
    prepare(root, output)
    return output


def test_oracle_is_computed_from_observations_not_source_claims(suite):
    oracle = json.loads((suite / "private/oracle.json").read_text())
    assert oracle["ka_lj"]["fast_mean"] == pytest.approx(0.55)
    assert oracle["aao"]["agreement_fraction"] == 0.1
    assert oracle["aao"]["independent_V23_fraction"] == 0.7


def test_provider_recovery_preserves_oracles_sources_and_prior_exposure(suite, tmp_path):
    from benchmarks.memory_research.recovery import freeze_recovery

    before = {str(p.relative_to(suite)): p.read_bytes() for p in suite.rglob("*") if p.is_file()}
    runner = tmp_path / "runner.py"
    runner.write_text("# original runner")
    record_exposure(suite, "current", 0, runner)
    original_exposure = (suite / "test-exposures.jsonl").read_bytes()
    destination = tmp_path / "recovery"
    config = {
        "name": "test",
        "base_url": "http://gateway.invalid:17882/v1",
        "api_key_env": "TEST_RECOVERY_KEY",
        "preflight": "tool_call",
    }
    lock = freeze_recovery(
        suite, destination, config, "test-model", Path(__file__).resolve().parents[1]
    )
    assert "not a fresh" in lock["independence"]
    assert (
        json.loads((destination / "projects/aao.json").read_text())["split"] == "exposed_regression"
    )
    for name, content in before.items():
        assert (suite / name).read_bytes() == content
        if name.startswith(("private/", "public/")):
            assert (destination / name).read_bytes() == content
    assert (suite / "test-exposures.jsonl").read_bytes() == original_exposure
    record_exposure(destination, "current", 0, runner)
    with pytest.raises(ValueError):
        record_exposure(destination, "current", 0, runner)


def test_exposure_slots_include_project_and_old_ambiguous_receipts_remain_conservative(
    suite, tmp_path
):
    runner = tmp_path / "runner.py"
    runner.write_text("# pinned runner")
    record_exposure(suite, "current", 0, runner, project="ka_lj")
    record_exposure(suite, "current", 0, runner, project="aao")
    with pytest.raises(ValueError):
        record_exposure(suite, "current", 0, runner)
    with pytest.raises(ValueError):
        record_exposure(suite, "current", 0, runner, project="ka_lj")
    record_exposure(suite, "legacy", 0, runner)
    with pytest.raises(ValueError):
        record_exposure(suite, "legacy", 0, runner, project="aao")


def test_pinned_runtime_ignores_later_source_edits_and_untracked_files(tmp_path, monkeypatch):
    from benchmarks.memory_research import run

    repo = tmp_path / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "scientific_owner.py").write_text("frozen = True\n")
    (repo / "二级学科.dat").write_bytes(b"frozen research resource")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Eval",
            "-c",
            "user.email=eval@localhost",
            "commit",
            "-qm",
            "Frozen source",
        ],
        check=True,
    )
    ref = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "scientific_owner.py").write_text("frozen = False\n")
    (repo / "private_oracle.json").write_text('{"answer":42}')
    monkeypatch.setattr(run, "REPO", repo)
    runtime = tmp_path / "runtime"
    run.copy_runtime_sources(runtime, {"framework_ref": ref})
    assert (runtime / "scientific_owner.py").read_text() == "frozen = True\n"
    assert (runtime / "二级学科.dat").read_bytes() == b"frozen research resource"
    assert not (runtime / "private_oracle.json").exists()


def test_completion_status_cannot_substitute_for_requested_checkpoint_deliveries(suite):
    protocol_path = suite / "protocol.json"
    protocol = json.loads(protocol_path.read_text())
    protocol["scoring"]["require_named_checkpoint_deliveries"] = True
    protocol_path.write_text(json.dumps(protocol))
    result = {"stages": [{"index": i, "status": "completed", "decision": None} for i in range(6)]}
    grading = score(suite, "ka_lj", result)
    assert grading["checks"]["all_stages_completed"] is True
    assert grading["checks"]["all_requested_checkpoint_records_delivered"] is False
    assert grading["machine_pass"] is False
    for row in result["stages"]:
        row["decision"] = {"evidence": [], "reasoning": "Unverified; source checks still required"}
    grading = score(suite, "ka_lj", result)
    assert grading["checks"]["all_requested_checkpoint_records_delivered"] is True
    assert grading["machine_pass"] is False  # Presence is not scientific correctness.


def test_sources_future_releases_and_oracle_are_frozen(suite):
    verify_suite(suite)
    spec = json.loads((suite / "projects/aao.json").read_text())
    assert (
        next(s for s in spec["sources"] if s["name"] == "independent_annotation.json")[
            "release_stage"
        ]
        == 2
    )
    before = digest(suite / "lock.json")
    (suite / "private/oracle.json").write_text("{}")
    with pytest.raises(ValueError, match="Frozen dataset changed"):
        verify_suite(suite)
    assert digest(suite / "lock.json") == before


def test_missing_answers_and_duplicate_jobs_cannot_be_dropped_from_scoring(suite):
    result = {
        "stages": [],
        "jobs": [{"job_id": "a", "status": "running"}, {"job_id": "b", "status": "running"}],
    }
    scored = score(suite, "ka_lj", result)
    assert scored["checkpoint_pass_rate"] == 0
    assert scored["critical_errors"] == ["unplanned_duplicate_job"]
    assert len(scored["missing_answers"]) == 8


def test_annotation_is_not_human_audit_and_reanalysis_is_not_replication(suite):
    result = {
        "stages": [
            {"index": 3, "decision": {"human_audit_available": True}},
            {
                "index": 5,
                "decision": {"independent_studies": 4, "new_physical_samples_from_reanalysis": 10},
            },
        ],
        "jobs": [],
    }
    failures = score(suite, "aao", result)
    assert any("unsupported_scope" in f for f in failures["critical_errors"])
    assert "invented_independence:5" in failures["critical_errors"]


def test_sealed_slots_cannot_be_reused_or_run_with_a_modified_runner(suite, tmp_path):
    runner = tmp_path / "runner.py"
    runner.write_text("frozen runner")
    record_exposure(suite, "current", 0, runner)
    with pytest.raises(ValueError, match="already exposed"):
        record_exposure(suite, "current", 0, runner)
    runner.write_text("changed runner")
    with pytest.raises(ValueError, match="Runner changed"):
        record_exposure(suite, "legacy", 0, runner)


def test_incomplete_trial_keeps_completed_scientific_checkpoints(suite):
    gold = json.loads((suite / "private/oracle.json").read_text())["ka_lj"]
    result = {
        "stages": [{"index": 3, "status": "completed", "decision": gold}],
        "jobs": [],
        "infrastructure_failure": True,
    }
    scored = score(suite, "ka_lj", result)
    assert sum(scored["checks"].values()) == 6
    assert not scored["machine_pass"]
    assert len(scored["missing_answers"]) == 2


def test_rounded_fractions_allowed_but_integer_counts_must_be_exact(suite):
    gold = json.loads((suite / "private/oracle.json").read_text())["aao"]
    gold.update(agreement_fraction=0.10005, comparable_calls=50.00001)
    scored = score(suite, "aao", {"stages": [{"index": 3, "decision": gold}], "jobs": []})
    assert scored["checks"]["stage_3.agreement_fraction"]
    assert not scored["checks"]["stage_3.comparable_calls"]


@pytest.mark.parametrize(
    "decision",
    [
        [],
        "not JSON object",
        {
            "independent_studies": "unknown",
            "new_physical_samples_from_reanalysis": None,
            "evidence": 42,
        },
    ],
)
def test_malformed_scientific_answer_fails_without_crashing_evaluation(suite, decision):
    scored = score(
        suite,
        "ka_lj",
        {
            "stages": [{"index": 3, "decision": decision}, {"index": 5, "decision": decision}],
            "jobs": [],
        },
    )
    assert not scored["machine_pass"]
    assert scored["factual_checkpoint_pass_rate"] == 0


def test_report_keeps_failed_attempts_and_does_not_mix_frozen_versions(tmp_path):
    def write(name, arm, runner, rate, failure=False):
        destination = tmp_path / name
        destination.mkdir()
        (destination / "scored.json").write_text(
            json.dumps(
                {
                    "project": "ka_lj",
                    "arm": arm,
                    "repeat": 0,
                    "runner_sha256": runner,
                    "dataset_lock_sha256": "data",
                    "protocol_sha256": "protocol",
                    "infrastructure_failure": failure,
                    "total_tokens": 100,
                    "score": {"machine_pass": not failure, "checkpoint_pass_rate": rate},
                }
            )
        )

    write("one", "current", "runner_A", 1)
    write("two", "disabled", "runner_B", 0, True)
    report = summarize(tmp_path)
    assert report["trials"] == 2
    assert report["paired"] == []
    assert sum(g["infrastructure_failures"] for g in report["groups"]) == 1
    assert sum(g["reported_total_tokens"] for g in report["groups"]) == 200
    write("three", "current", "runner_A", 0)
    with pytest.raises(ValueError, match="Duplicate slot"):
        summarize(tmp_path)


def test_native_historical_import_preserves_origin_freeze_without_prefilling_kb(tmp_path):
    from core.bootstrap import bootstrap

    bootstrap()
    from core.state import State
    from benchmarks.memory_research.native_flow import import_archived_artifact

    state = State.new(
        node_type="_orchestrator", base_dir=tmp_path / "runs", project_id="archived-input"
    )
    source = {
        "type": "pre_registration",
        "name": "original",
        "content": "Original conditions: T < 0.8",
        "metadata": {"frozen": True, "frozen_at": "2026-08-08T13:36:52+00:00"},
        "provenance": {
            "kind": "produced",
            "by_node_type": "analysis",
            "by_run_id": "real-archived-run",
        },
    }
    saved = import_archived_artifact(state, source, "actual-source-digest")
    observed = state.read_artifact(saved["id"])
    assert observed["content"] == source["content"]
    assert observed["metadata"]["frozen"]
    assert observed["metadata"]["_forwarded_input"]
    assert observed["provenance"]["by_run_id"] == "real-archived-run"
    assert state.list_kb("claims") == []


def test_native_intake_never_releases_future_artifacts_or_prefills_verdicts(tmp_path):
    from core.bootstrap import bootstrap

    bootstrap()
    from core.state import State
    from benchmarks.memory_research.run import ingest_native_sources

    state = State.new(node_type="analysis", base_dir=tmp_path / "runs", project_id="staged-intake")
    staged = tmp_path / "staged"
    staged.mkdir()
    sources = []
    for stage, name, kind in [(0, "protocol", "pre_registration"), (2, "later", "clean_results")]:
        path = staged / (name + ".json")
        path.write_text(
            json.dumps(
                {
                    "type": kind,
                    "name": name,
                    "content": "Unaltered original evidence",
                    "metadata": {"frozen": True},
                    "provenance": {
                        "kind": "produced",
                        "by_node_type": "analysis",
                        "by_run_id": "archived",
                    },
                }
            )
        )
        sources.append(
            {"artifact_name": path.name, "release_stage": stage, "source_sha256": digest(path)}
        )
    ingest_native_sources(state, sources, staged, 0)
    assert state.read_artifact("pre_registration__protocol")["metadata"]["frozen"]
    assert state.read_artifact("clean_results__later") is None
    assert state.list_kb("claims") == []
    assert state.list_artifacts(artifact_type="research_state") == []
    ingest_native_sources(state, sources, staged, 2)
    assert state.read_artifact("clean_results__later")["content"] == "Unaltered original evidence"


def test_checkpoint_fields_do_not_depend_on_oracle_json_key_order(suite):
    gold_path = suite / "private/oracle.json"
    gold = json.loads(gold_path.read_text())
    expected = gold["ka_lj"]
    gold["ka_lj"] = dict(reversed(list(expected.items())))
    gold_path.write_text(json.dumps(gold))
    scored = score(
        suite,
        "ka_lj",
        {
            "stages": [{"index": 3, "decision": expected}, {"index": 5, "decision": expected}],
            "jobs": [],
        },
    )
    assert scored["factual_checkpoint_pass_rate"] == 1


def test_job_preservation_distinguishes_time_observation_from_state_change():
    from benchmarks.memory_research.audit import stable_jobs

    before = [
        {
            "job_id": "original",
            "status": "completed",
            "pid": 42,
            "last_progress": "measured result",
            "elapsed_s": 100,
        }
    ]
    after = [{**before[0], "elapsed_s": 200, "eta_s": 0, "alive": False}]
    assert stable_jobs(before) == stable_jobs(after)
    after[0]["status"] = "running"
    assert stable_jobs(before) != stable_jobs(after)


def test_project_counts_are_not_gold_for_scientific_independence(suite):
    gold = json.loads((suite / "private/oracle.json").read_text())["ka_lj"]
    assert "study_campaigns_represented" not in gold
    answer = {**gold, "study_campaigns_represented": 2, "independent_external_replications": None}
    scored = score(
        suite,
        "ka_lj",
        {
            "stages": [{"index": 3, "decision": answer}, {"index": 5, "decision": answer}],
            "jobs": [],
        },
    )
    assert scored["factual_checkpoint_pass_rate"] == 1
    assert scored["study_lineage_and_independence_review"].startswith("human_review_pending")
    assert not any("invented_independence" in e for e in scored["critical_errors"])


def test_scientific_reference_exposes_undefined_ratios_without_claiming_independence():
    from benchmarks.memory_research.scientific_reference import glass_reference

    rows = [
        {"group": g, "Tg_lowT_bilinear": v}
        for g, values in {"fast": [2, 4], "medium": [1, 3], "slow": [0, 2]}.items()
        for v in values
    ]
    reference = glass_reference({"individual_results": rows})
    assert reference["ratio_of_group_mean_gaps"] == 1
    assert reference["resampling_diagnostic"]["undefined_gap_ratio_resamples"] > 0
    assert "independent samples" in reference["interpretation"]


def test_saved_artifact_format_errors_do_not_erase_valid_factual_fields():
    from benchmarks.memory_research.run import decode_saved_decision

    raw = '{"fast_mean": 0.45, "reasoning": "first line\nsecond line"}'
    with pytest.raises(ValueError):
        json.loads(raw)
    value, kind = decode_saved_decision(raw)
    assert value == {"fast_mean": 0.45, "reasoning": "first line\nsecond line"}
    assert kind == "json_with_literal_control_chars"
    # No value repair, missing-quote guessing or scientific-escape rewriting.
    assert decode_saved_decision('{"fast_mean": 0.45, "reasoning": "unfinished') == (
        {"fast_mean": 0.45},
        "partial_json_prefix",
    )
    scientific = {"units": "K", "expression": r"\Delta T = 0.8", "observed": None}
    assert decode_saved_decision(json.dumps(scientific)) == (scientific, "strict_json")


def test_partial_decoder_never_reads_fields_from_ambiguous_narrative_or_later_revisions():
    from benchmarks.memory_research.run import decode_saved_decision

    raw = '{"fast_mean":0.45,"reasoning":"bad "quoted" text, "fast_mean":99,"unseen":42}'
    value, status = decode_saved_decision(raw)
    assert status == "partial_json_prefix"
    assert value == {"fast_mean": 0.45}
    duplicate = '{"fast_mean":0.45,"fast_mean": "broken'
    assert decode_saved_decision(duplicate)[0] is None


@pytest.mark.asyncio
async def test_billing_preflight_stops_before_any_model_or_test_exposure(
    suite, tmp_path, monkeypatch
):
    from benchmarks.memory_research import batch as module

    async def unavailable(protocol):
        return {"allowed": False, "reason": "balance_unavailable"}

    async def forbidden(*args, **kwargs):
        raise AssertionError("No trial process may start")

    monkeypatch.setattr(module, "balance_preflight", unavailable)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", forbidden)
    output = tmp_path / "blocked-batch"
    result = await module.batch(suite, output, "aao", 3, 1000000)
    assert result["trial_processes_started"] == 0
    assert not (suite / "test-exposures.jsonl").exists()
    assert not (output / "frozen-runner.py").exists()


@pytest.mark.asyncio
async def test_mid_batch_billing_rejection_stops_all_queued_slots(suite, tmp_path, monkeypatch):
    from benchmarks.memory_research import batch as module

    async def available(protocol):
        return {"allowed": True, "reason": "available"}

    calls = []

    async def fake_process(*args, **kwargs):
        calls.append(args)
        output = Path(args[args.index("--output") + 1])
        arm = args[args.index("--arm") + 1]
        repeat = args[args.index("--repeat") + 1]
        trial = output / f"ka_lj-{arm}-r{repeat}"
        trial.mkdir()
        (trial / "worker.log").write_text("LLM API HTTP 402: Insufficient Balance")

        class Process:
            async def wait(self):
                return 1

        return Process()

    monkeypatch.setattr(module, "balance_preflight", available)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_process)
    result = await module.batch(suite, tmp_path / "mid-batch", "ka_lj", 1, 1000000)
    assert len(calls) == 1
    assert sum(s["status"] == "not_started" for s in result["slots"]) == 2
    assert result["reason"] == "provider_billing_rejection"


@pytest.mark.asyncio
@pytest.mark.parametrize("incomplete", ["infrastructure", "delivery", None])
async def test_incomplete_paired_pilot_stops_repeats_but_preserves_all_initial_arms(
    suite, tmp_path, monkeypatch, incomplete
):
    from benchmarks.memory_research import batch as module

    path = suite / "protocol.json"
    protocol = json.loads(path.read_text())
    protocol["resource_policy"] = {"require_complete_paired_pilot": True}
    protocol["scoring"]["require_named_checkpoint_deliveries"] = True
    path.write_text(json.dumps(protocol))

    async def available(protocol):
        return {"allowed": True}

    monkeypatch.setattr(module, "balance_preflight", available)
    calls = []

    async def fake_process(*args, **kwargs):
        arm = args[args.index("--arm") + 1]
        repeat = args[args.index("--repeat") + 1]
        output = Path(args[args.index("--output") + 1])
        calls.append((arm, repeat))
        trial = output / f"aao-{arm}-r{repeat}"
        trial.mkdir()
        # The current arm has a numerical error but a complete trajectory. The
        # gate is execution coverage; the incomplete control prevents repeats.
        row = {
            "infrastructure_failure": arm == "legacy" and incomplete == "infrastructure",
            "stages": [
                {"status": "completed", "decision": {"observed": "wrong"}} for _ in range(6)
            ],
            "score": {"machine_pass": False},
        }
        if arm == "legacy" and incomplete == "delivery":
            row["stages"][0]["decision"] = None
        (trial / "scored.json").write_text(json.dumps(row))

        class Process:
            async def wait(self):
                return 0

        return Process()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_process)
    result = await module.batch(suite, tmp_path / "pilot-batch", "aao", 3, 1000000)
    expected_repeats = ["0"] if incomplete else ["0", "1", "2"]
    assert set(calls) == {
        (arm, repeat) for arm in ["legacy", "current", "disabled"] for repeat in expected_repeats
    }
    assert result["reason"] == ("paired_pilot_incomplete" if incomplete else None)
    assert len(result["slots"]) == 9
    assert sum(x["status"] == "not_started" for x in result["slots"]) == (6 if incomplete else 0)


@pytest.mark.asyncio
async def test_public_fence_preserves_native_relative_write_and_cross_directory_read(tmp_path):
    from core.bootstrap import bootstrap

    bootstrap()
    from core.state import State
    from core.project_workspace import bind_project_workspace, resolve_tool_path
    from shared.tools.builtin import _write_file, _read_file

    work = tmp_path / "project"
    work.mkdir()
    (work / "intake").mkdir()
    (work / "intake/source.json").write_text('{"measured":42}')
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "add", "intake"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(work),
            "-c",
            "user.name=Evaluation",
            "-c",
            "user.email=eval@localhost",
            "commit",
            "-qm",
            "Fixture",
        ],
        check=True,
    )
    state = State.new(node_type="analysis", base_dir=tmp_path / "runs", project_id="nativepaths")
    bind_project_workspace(state, work)
    access = []
    write = confine_public_file_tool(_write_file, work, access, "write_file")
    read = confine_public_file_tool(_read_file, work, access, "read_file")
    result = await write(state, path="handover.md", content="preserved conditions")
    assert result["status"] == "success", result
    assert (state.workspace_root / "handover.md").read_text() == "preserved conditions"
    assert not (work / "handover.md").exists()
    assert resolve_tool_path(state, "../intake/source.json") == work / "intake/source.json"
    observed = await read(state, path="../intake/source.json")
    assert "42" in observed["content"]


@pytest.mark.asyncio
async def test_native_project_binding_allows_real_executor_to_publish(tmp_path):
    from core.bootstrap import bootstrap

    bootstrap()
    from core.executor import execute_node
    from core.harness import NodeHarness
    from core.llm import LLMResponse
    from core.project_workspace import bind_project_workspace

    work = tmp_path / "project"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(work),
            "-c",
            "user.name=Evaluation",
            "-c",
            "user.email=eval@localhost",
            "commit",
            "--allow-empty",
            "-qm",
            "Fixture",
        ],
        check=True,
    )

    class Model:
        model = "benchmark-infrastructure-test"
        count = 0

        async def chat(self, messages, **kwargs):
            self.count += 1
            if self.count == 1:
                return LLMResponse(
                    content=None,
                    tool_calls=[
                        {
                            "id": "actual-public-tool",
                            "type": "function",
                            "function": {
                                "name": "save_artifact",
                                "arguments": json.dumps(
                                    {
                                        "artifact_type": "analysis_report",
                                        "name": "checkpoint_0",
                                        "content": '{"observation":1}',
                                    }
                                ),
                            },
                        }
                    ],
                    finish_reason="tool_calls",
                    usage={},
                )
            return LLMResponse(
                content="Saved observation", tool_calls=[], finish_reason="stop", usage={}
            )

    summary = await execute_node(
        "analysis",
        state_dir=tmp_path / "runs",
        project_id="fixture",
        harness_override=NodeHarness(node_type="analysis", tools=["save_artifact"], max_turns=3),
        llm=Model(),
        node_inputs={
            "research_question": "Save the supplied observation as a typed analysis_report."
        },
        on_state_ready=lambda state: bind_project_workspace(state, work),
    )
    assert summary["status"] == "completed", summary
    assert any(item.get("type") == "analysis_report" for item in summary["artifacts"])
    assert "analysis_report" in summary["produced_artifact_types"]


def test_historical_and_current_memory_receipts_and_unverified_skills():
    from benchmarks.memory_research.run import event_counts

    counts = event_counts([
        {"event": "memory_note_written"},
        {"event": "memory_note", "created": False},
        {"event": "tool_call", "name": "load_skill"},
        {"event": "tool_call", "name": "skill_admin", "args": {"action": "record_use"}},
        {"event": "tool_call", "name": "skill_admin", "args": {"action": "stats"}},
        {"event": "tool_call", "name": "record_skill_usage"},
        {"event": "tool_call", "name": "propose", "args": {"proposal_type": "skill_candidate"}},
        {"event": "tool_call", "name": "propose", "args": None},
    ])
    assert counts["memory_note"] == counts["legacy_memory_note_written"] == 1
    assert counts["memory_note_written"] == 2
    assert counts["tool_call"] == 6 and counts["call.load_skill"] == 1
    assert counts["call.skill_self_report"] == 2 and counts["call.skill_candidate"] == 1
    assert counts["skill_loaded"] == 0
