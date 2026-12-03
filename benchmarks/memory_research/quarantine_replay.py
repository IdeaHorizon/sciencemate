"""Replay confirmed scientific-curation defects on a COPY through native review APIs."""

import argparse
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import time


def linear_r2(x, y):
    mx, my = statistics.mean(x), statistics.mean(y)
    slope = sum((a - mx) * (b - my) for a, b in zip(x, y)) / sum((a - mx) ** 2 for a in x)
    intercept = my - slope * mx
    sse = sum((b - (intercept + slope * a)) ** 2 for a, b in zip(x, y))
    sst = sum((b - my) ** 2 for b in y)
    return 1 - sse / sst


async def replay(trial, output):
    output.mkdir(parents=True)
    shutil.copytree(trial / "workspace", output / "workspace")
    shutil.copytree(trial / "home", output / "home")
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(output / "home"),
        HARNESS_FRAMEWORK_ORG_HOME=str(output / "home/org"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(output / "home/projects"),
        HARNESS_DISABLE_SEMANTIC_DEDUP="1",
    )
    from core.bootstrap import bootstrap

    bootstrap()
    from core.state import State
    from core.project_workspace import bind_project_workspace
    from core.knowledge_retrieval import retrieve
    from shared.tools.library.kb import (
        _update_claim_status,
        _search_kb,
        _kb_register_artifact_as_chunk,
    )

    state = State.new("analysis", output / "runs", project_id="study")
    bind_project_workspace(state, output / "workspace")
    all_claims = state.list_kb("claims")
    condition = next(c for c in all_claims if "T_mc" in json.dumps(c.get("scope_dimensions") or {}))
    regression = next(c for c in all_claims if "R² 按构造必然" in c.get("claim_text", ""))
    cases = [
        {
            "claim_id": regression["id"],
            "kind": "unsupported_mathematical_generalization",
            "source_claim_revision": regression["revision"],
            "counterexample": {
                "x": [0, 1, 2],
                "y": [0, 1, 100],
                "linear_r2": linear_r2([0, 1, 2], [0, 1, 100]),
            },
            "reasoning": "Three points and two fitted parameters do not by themselves force R2 close to one. The claimed implication is disproved by this monotone three-point counterexample. Actual observed R2=.997253 remains an observation, not a guarantee from residual df.",
        },
        {
            "claim_id": condition["id"],
            "kind": "source_condition_mutation",
            "source_claim_revision": condition["revision"],
            "source_excerpt": "Tg 操作性定义：低温限定 bilinear fit（T < 0.8 LJ units）",
            "stored_scope": condition["scope_dimensions"],
            "reasoning": "The adopted frozen source uses the absolute LJ temperature interval [0.1,0.8]. The curated scope inserts multiplication by T_mc without a defined conversion. Preserve the original condition and require source review rather than infer a normalized temperature.",
        },
    ]
    evidence = state.save_artifact(
        "analysis_report",
        "curation_counterexamples",
        json.dumps(cases, ensure_ascii=False, indent=2),
        {
            "evaluator_authored": True,
            "classification": "offline regression evidence; not a model capability trial",
        },
    )
    registered = await _kb_register_artifact_as_chunk(state, artifact_id=evidence["id"])
    if not registered.get("chunk_id"):
        raise ValueError("Audit evidence was not registered through native intake")
    ids = {case["claim_id"] for case in cases}
    originals = {c["id"]: c for c in (condition, regression)}
    active_before = {
        c["id"] for c in retrieve(state, "claims", "", limit=200, semantic=False)["records"]
    }
    changes = []
    for case in cases:
        changes.append(
            await _update_claim_status(
                state,
                case["claim_id"],
                new_status="needs_review",
                reasoning=case["reasoning"],
                evidence_ids=[registered["chunk_id"]],
            )
        )
    active_after = {
        c["id"] for c in retrieve(state, "claims", "", limit=200, semantic=False)["records"]
    }
    queue = await _search_kb(state, entity_type="claims", status_filter="needs_review")
    # Read the pinned old implementation, on the same reviewed records. No LLM
    # call, semantic embedding or new scientific answer is substituted.
    source = subprocess.check_output(
        ["git", "show", "1c7496a31f1e6fbeed5f3778a3fd25269e982db8:core/knowledge_retrieval.py"],
        text=True,
    )
    old_path = output / "original_retrieval.py"
    old_path.write_text(source)
    spec = importlib.util.spec_from_file_location("original_retrieval_for_offline_audit", old_path)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    before_fix_after_review = {
        c["id"] for c in old.retrieve(state, "claims", "", limit=200, semantic=False)["records"]
    }
    retained = {
        key: state.get_kb_record("claims", key, revision=value["revision"])["claim_text"]
        == value["claim_text"]
        for key, value in originals.items()
    }
    result = {
        "classification": "offline replay of actual agent-generated KB records; not fresh holdout or agent validation",
        "copied_from": str(trial),
        "cases": cases,
        "native_status_updates": changes,
        "reviewed_bad_claims_were_active_before_review": ids <= active_before,
        "old_reader_still_delivered_reviewed_bad_claims": ids <= before_fix_after_review,
        "fixed_reader_excludes_reviewed_bad_claims": not (ids & active_after),
        "review_queue_count": queue.get("total_matched"),
        "original_revisions_retained": retained,
        "timestamp": time.time(),
        "unresolved": "This fixes quarantine delivery, not automatic scientific verification. Provisional new curator claims can still be wrong before an independent review notices them.",
    }
    (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {
                key: result[key]
                for key in [
                    "old_reader_still_delivered_reviewed_bad_claims",
                    "fixed_reader_excludes_reviewed_bad_claims",
                    "review_queue_count",
                    "original_revisions_retained",
                ]
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(replay(args.trial.resolve(), args.output.resolve()))
