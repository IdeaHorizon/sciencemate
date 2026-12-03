"""Campaign evidence rollup; no model calls or score replacement."""

from pathlib import Path
from datetime import datetime, timezone
import collections, json, xml.etree.ElementTree as ET, subprocess, psutil
import argparse

parser = argparse.ArgumentParser(
    description="Assemble preserved attempts, scientific failures and explicit coverage gaps"
)
parser.add_argument("directory", type=Path)
parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
args = parser.parse_args()
root = args.directory.resolve()
repo = args.repo.resolve()
load = lambda p: json.loads(p.read_text())
summary = load(root / "holdout-v7/summary.json")
cohorts = collections.defaultdict(
    lambda: {
        "attempts": 0,
        "completed_stages": 0,
        "reported_tokens": 0,
        "complete_six_stage_trajectories": 0,
    }
)
for p in root.rglob("scored.json"):
    row = load(p)
    key = p.relative_to(root).parts[0]
    c = cohorts[key]
    c["attempts"] += 1
    c["completed_stages"] += len(row.get("stages", []))
    c["reported_tokens"] += row.get("total_tokens", 0)
    c["complete_six_stage_trajectories"] += len(row.get("stages", [])) == 6
calibration = load(root / "calibration-ledger.json")
native = []
for p in sorted((root / "development-v5").glob("*/native-flow*/result.json")):
    row = load(p)
    review = (row.get("returned") or {}).get("post_node_review") or {}
    critique = (review.get("critique") or {}).get("content")
    try:
        critique = json.loads(critique) if isinstance(critique, str) else critique
    except ValueError:
        critique = {}
    native.append(
        {
            "path": str(p),
            "arm": row["arm"],
            "nodes": [
                {"type": s.get("node_type"), "status": s.get("status"), "turns": s.get("turns")}
                for s in row.get("native_node_summaries", [])
            ],
            "visible_claim_count": row.get("visible_claim_count"),
            "review_state": review.get("review_state"),
            "review_verdict": (critique or {}).get("verdict"),
            "reported_tokens": row.get("reported_total_tokens", 0),
            "checkpoint_contents_preserved": all(
                row.get("original_checkpoint_contents_preserved", {}).values()
            ),
            "note": "Original jobs raw equality included changing elapsed/eta fields; semantic preservation is separately verified in trajectory-audit.json.",
        }
    )
curator_path = root / "development-v5/ka_lj-current-r0/curator-probe-v2/result.json"
curator = load(curator_path)
main_tokens = sum(
    cohorts[v]["reported_tokens"]
    for v in ["development-v5", "development-v6", "development-v7", "holdout-v7"]
)
known_tokens = (
    calibration["reported_calibration_tokens_lower_bound"]
    + main_tokens
    + sum(n["reported_tokens"] for n in native)
    + curator.get("reported_total_tokens", 0)
)
xml = ET.parse(root / "regression-final.xml").getroot()
suites = [xml] if xml.tag == "testsuite" else list(xml.iter("testsuite"))
regression = {
    k: sum(int(s.get(k, "0")) for s in suites) for k in ["tests", "failures", "errors", "skipped"]
}
regression["passed"] = (
    regression["tests"] - regression["failures"] - regression["errors"] - regression["skipped"]
)
replay = load(root / "offline-quarantine-replay-v2/result.json")
scientific_failures = {
    "classification": "actual curator output, not injected benchmark answers",
    "source": str(curator_path),
    "cases": replay["cases"],
    "quarantine_result": {
        "path": str(root / "offline-quarantine-replay-v2/result.json"),
        "old_reader_still_delivered_reviewed_bad_claims": replay[
            "old_reader_still_delivered_reviewed_bad_claims"
        ],
        "fixed_reader_excludes_reviewed_bad_claims": replay[
            "fixed_reader_excludes_reviewed_bad_claims"
        ],
        "review_queue_count": replay["review_queue_count"],
        "original_revisions_retained": replay["original_revisions_retained"],
    },
    "remaining_architecture_gap": "New provisional curation can still be scientifically wrong before review. Source citations/fingerprints are not entailment proofs. Independent source/condition/quantitative review and candidate-to-adopted admission remain necessary.",
}
(root / "scientific-curation-failures.json").write_text(
    json.dumps(scientific_failures, ensure_ascii=False, indent=2) + "\n"
)
live = []
for p in psutil.process_iter(["pid", "cmdline"]):
    args = p.info["cmdline"] or []
    if any(str(root) in a for a in args) and any(
        a.endswith("worker.py") or a == "worker" for a in args
    ):
        live.append(p.pid)
result = {
    "implementation_git_ref": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip(),
    "updated_at": datetime.now(timezone.utc).isoformat(),
    "status": "blocked_by_model_account_balance; independent comparison incomplete",
    "conclusion_zh": "已落地独立数据封存、三组真实 agent 对照、来源/用量/失败保留与科学审核标准；真实 curation 暴露了科学内容错误，并据此修复待复审知识仍被自动送达的缺陷。封存测试因接口 HTTP 402 未完成，不能认证科研可用，也不能据此宣称新系统优于旧版或关闭 Memory/KB。",
    "scientific_projects": {
        "development": "KA-LJ cooling/Tg archived study",
        "holdout": "AAO automatic/independent annotation archived study",
        "independent_project_count": 2,
        "scope": "Accelerated longitudinal six-stage tasks with production executor/agent loop, native research_state and real bounded local jobs; not multi-day physical experiment reproduction or complete desktop UI orchestration.",
    },
    "completed_work": {
        "complete_development_trajectories": sum(
            cohorts[v]["complete_six_stage_trajectories"]
            for v in ["development-v5", "development-v6", "development-v7"]
        ),
        "native_analysis_kb_reviewer_trajectories": len(native),
        "regression": regression,
        "core_fix": "needs_review / unadopted proposed claims excluded from current knowledge; in-flight withdrawal notices by ID, explicit review queue and history retained",
        "curation": "Native curator actually wrote 5 ordinary provisional claims; later consumer did not run because billing failed. Two real defects independently documented, not treated as successful knowledge accumulation.",
    },
    "heldout": {
        "attempts": summary["trials"],
        "complete_six_stage_trajectories": cohorts["holdout-v7"]["complete_six_stage_trajectories"],
        "completed_stages": cohorts["holdout-v7"]["completed_stages"],
        "billing_blocked_trials": sum(g["billing_blocked_trials"] for g in summary["groups"]),
        "summary": str(root / "holdout-v7/summary.json"),
        "freeze_manifest": str(root / "sealed-test-freeze.json"),
        "interpretation": "Missing outputs retained in denominators, infrastructure cause separated. No complete paired scientific-capability comparison can be inferred from these failures.",
    },
    "cohorts": dict(cohorts),
    "native_integration": native,
    "scientific_curation_failures": str(root / "scientific-curation-failures.json"),
    "usage": {
        "reported_tokens_lower_bound": known_tokens,
        "engineering_calibration_lower_bound": calibration[
            "reported_calibration_tokens_lower_bound"
        ],
        "development_and_holdout_reported_tokens": main_tokens,
        "native_analysis_reviewer_reported_tokens": sum(n["reported_tokens"] for n in native),
        "curator_probe_reported_tokens": curator.get("reported_total_tokens", 0),
        "billing_amount": "not reconciled; cached-token pricing and failed/retried request usage prevent deriving money from this total",
        "resource_guard": "Added official no-project-data balance preflight, explicit reported-token launch budget, and stop of queued slots on HTTP 402. Already in-flight usage can exceed a launch threshold; this is not a hard invoice cap.",
    },
    "model_account": load(root / "billing-preflight.json"),
    "resource_guard_validation": load(root / "resource-gate-validation/batch-stop.json"),
    "preservation": {
        "production_data_touched": False,
        "real_project_state_mutated_by_offline_replay": False,
        "offline_replay_uses_copies": True,
        "owned_live_workers_remaining": live,
        "research_state_jobs_agent_loop_rewritten": False,
    },
    "evidence_files": {
        "development_original_scores": "development-v5/summary.json; development-v6/summary.json; development-v7/summary.json",
        "documented_development_regrades": "development-v6/regrade-v7.json; development-v7/regrade.json",
        "calibration": "calibration-ledger.json",
        "pre_test_failure_registry": "development-failure-registry.json",
        "independent_arithmetic_reference": "scientific-reference.json",
        "review_rubric": str(repo / "benchmarks/memory_research/review_rubric.json"),
        "human_review_package": "holdout-v7/blind-review.json; labels withheld but content can reveal treatment",
        "regression": "regression-final.xml",
    },
    "not_completed": [
        "All nine held-out six-stage trajectories were interrupted/rejected by HTTP 402.",
        "No independent human scientific review. Native LLM reviewers all requested revisions.",
        "No later agent consumption after the new ordinary curator knowledge; billing interrupted it.",
        "No fresh held-out agent validation of the post-exposure quarantine-delivery fix; only regression and actual-record offline replay.",
        "No multi-day soak, large-corpus growth, concurrent users, broad scientific domains or complete desktop user decision/resume chain.",
    ],
    "next_iteration": [
        "Restore model availability before further model calls; account preflight currently says unavailable.",
        "Any continuation of AAO is exposed recovery/regression, with original failures retained; a new independent project is required for a new holdout claim.",
        "Prioritize candidate-to-adopted scientific knowledge admission, exact source condition/unit binding and independently checked quantitative derivations. Provisional is not scientific verification.",
        "Expand real project coverage and blind expert review; never use retrieval hit rate or lifecycle completion as scientific success.",
    ],
}
(root / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
print(
    json.dumps(
        {
            "complete_development_trajectories": result["completed_work"][
                "complete_development_trajectories"
            ],
            "heldout": result["heldout"],
            "usage_tokens_lower_bound": known_tokens,
            "regression": regression,
            "owned_live_workers": live,
        },
        ensure_ascii=False,
    )
)
