"""Native curator repair of an actual exposed concept-condition failure, on a copy."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time


async def probe(args):
    source, output, runtime = args.source.resolve(), args.output.resolve(), args.runtime.resolve()
    if output.exists():
        raise ValueError("Preserve all attempts; use a fresh repair directory")
    output.mkdir(parents=True)
    (output / "entry.py").write_bytes(Path(__file__).read_bytes())
    for name in ("home", "workspace", "runs"):
        shutil.copytree(source / name, output / name)
    original_digest = hashlib.sha256(
        (source / "home/projects/study/kb_concepts.jsonl").read_bytes()
    ).hexdigest()
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(output / "home"),
        HARNESS_FRAMEWORK_ORG_HOME=str(output / "home/org"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(output / "home/projects"),
        HARNESS_RUNS_ROOT=str(output / "runs"),
        HARNESS_LLM_CACHE="off",
    )
    sys.path.insert(0, str(runtime))
    from benchmarks.memory_research.provider import install_environment

    protocol = json.loads(args.protocol.read_text())
    install_environment(protocol)
    from core import model_roles

    os.environ.pop(model_roles.DELIVERY_ENV, None)
    model_roles.install_from_environment(force=True)
    from core.bootstrap import bootstrap

    bootstrap()
    from core import loader, executor, tool_registry
    from core.state import State
    from core.llm import LLMClient
    from core.project_workspace import bind_project_workspace
    from shared.tools.run_node import _run_node_tool
    from benchmarks.memory_research.run import append_receipt, dump, confine_public_file_tool

    state = State.new("_orchestrator", output / "runs", project_id="study")
    bind_project_workspace(state, output / "workspace")
    state.hook_state["_callable_nodes"] = ["_curator"]
    concept = state.get_kb_record("concepts", args.concept_id)
    if not concept or concept.get("status") != "active":
        raise ValueError("This probe requires the actual unrepaired concept")
    jobs = output / "home/projects/study/jobs.jsonl"
    jobs_before = jobs.read_bytes()
    research = output / "workspace/plan/research_state__research_state.md"
    research_before = research.read_bytes()
    claims_before = {r["id"]: r.get("status") for r in state.list_kb("claims")}
    memory = output / "workspace/MEMORY.md"
    memory_before = memory.read_bytes() if memory.exists() else None
    loader_original = loader.load_harness

    def bounded(node_type, *a, **kw):
        harness = loader_original(node_type, *a, **kw)
        harness.max_turns = 8
        harness.max_context_tokens = protocol["limits"]["context_tokens"]
        harness.max_output_tokens = protocol["limits"]["output_tokens"]
        harness.llm_timeout_s = protocol["limits"]["request_timeout_seconds"]
        harness.llm_max_retries = 1
        harness.tools = [
            name
            for name in harness.tools
            if name
            in {
                "read_artifact",
                "read_file",
                "list_artifacts",
                "read_tool_result",
                "search_kb",
                "get_kb_record",
                "mark_concept_for_review",
                "scan_artifact_disagreements",
                "curator_scan",
            }
        ]
        return harness

    loader.load_harness = executor.load_harness = bounded
    for name in ("read_file", "list_files", "search_files"):
        if name in tool_registry._REGISTRY.executors:
            tool_registry._REGISTRY.executors[name] = confine_public_file_tool(
                tool_registry._REGISTRY.executors[name], output / "workspace", [], name
            )
    original_chat, calls = LLMClient.chat, []
    sequence = 0

    async def metered(self, messages, **kwargs):
        nonlocal sequence
        if sequence >= 12:
            raise RuntimeError("Concept repair call ceiling")
        row = {
            "id": sequence,
            "event": "started",
            "at": time.time(),
            "request_sha256": hashlib.sha256(
                json.dumps([vars(m) for m in messages], sort_keys=True, default=str).encode()
            ).hexdigest(),
        }
        sequence += 1
        append_receipt(output / "calls.jsonl", row)
        try:
            response = await original_chat(self, messages, **{**kwargs, "_no_cache": True})
        except BaseException as exc:
            append_receipt(
                output / "calls.jsonl",
                {**row, "event": "failed", "error_type": type(exc).__name__, "usage_unknown": True},
            )
            raise
        completed = {
            **row,
            "event": "completed",
            "usage": response.usage,
            "tool_names": [c.get("function", {}).get("name") for c in response.tool_calls],
        }
        calls.append(completed)
        append_receipt(output / "calls.jsonl", completed)
        return response

    LLMClient.chat = metered
    inputs = [
        "pre_registration__Cooling_Rate_Tg_KA_LJ_v11_lowT",
        "analysis_report__curation_counterexamples",
    ]
    mode = getattr(args, "mode", "mode_3")
    resume_run = getattr(args, "resume_run", None)
    source_paths = [
        "notes/pre_registration__Cooling_Rate_Tg_KA_LJ_v11_lowT.md",
        "plan/analysis_report__curation_counterexamples.json",
    ]
    dump(
        output / "manifest.json",
        {
            "classification": "known_failure_native_curator_repair_not_fresh_holdout",
            "source_case": str(source),
            "target": args.concept_id,
            "input_artifacts": inputs,
            "mode": mode,
            "resume_run": resume_run,
            "source_paths": source_paths,
            "protocol_sha256": hashlib.sha256(args.protocol.read_bytes()).hexdigest(),
            "runtime": str(runtime),
            "max_turns": 8,
            "max_calls": 12,
            "max_seconds": 1000,
        },
    )
    returned = failure = None
    started = time.monotonic()
    try:
        async with asyncio.timeout(1000):
            returned = await _run_node_tool(
                state,
                "_curator",
                node_inputs={
                    "mode": mode,
                    "target_entity": "concepts",
                    "target_id": args.concept_id,
                    "artifact_ids": inputs,
                    "source_paths": source_paths,
                    "focus": f"只核查 concept {args.concept_id} 的方法适用条件是否与冻结预注册和现有复审证据一致。原始来源文件位于共享项目的 {source_paths}，可按文件路径读取。先读原始来源和当前概念版本，再决定是否应标记待复审；需要时使用原生概念复审操作并附来源证据。只处理这条概念，不创建其它知识、不更改假说裁决、不开展实验。完成本次核查即停止。",
                },
                forward_artifact_ids=inputs,
                resume_run_id=resume_run,
            )
            if returned.get("status") == "error":
                failure = {
                    "error_type": returned.get("failure_subcategory")
                    or returned.get("error_code")
                    or "NativeChildError",
                    "layer": returned.get("failure_category", "native_child"),
                }
    except BaseException as exc:
        failure = {"error_type": type(exc).__name__}
        raise
    finally:
        after = state.get_kb_record("concepts", args.concept_id)
        original = state.get_kb_record("concepts", args.concept_id, revision=concept["revision"])
        dump(
            output / "result.json",
            {
                "classification": "known_failure_native_curator_repair_not_fresh_holdout",
                "failure": failure,
                "mode": mode,
                "resume_run": resume_run,
                "same_run_resumed": bool(resume_run)
                and (returned or {}).get("child_run_id") == resume_run,
                "returned": returned,
                "target_before": concept,
                "target_after": after,
                "native_review_tool_used": any(
                    "mark_concept_for_review" in c["tool_names"] for c in calls
                ),
                "target_marked_needs_review": after.get("status") == "needs_review",
                "original_revision_retained": original["description"] == concept["description"],
                "scientific_research_state_unchanged": research.read_bytes() == research_before,
                "job_ledger_unchanged": jobs.read_bytes() == jobs_before,
                "claim_statuses_unchanged": {
                    r["id"]: r.get("status") for r in state.list_kb("claims")
                }
                == claims_before,
                "memory_document_unchanged": (memory.read_bytes() if memory.exists() else None)
                == memory_before,
                "original_case_unchanged": hashlib.sha256(
                    (source / "home/projects/study/kb_concepts.jsonl").read_bytes()
                ).hexdigest()
                == original_digest,
                "calls": calls,
                "reported_total_tokens": sum(c["usage"].get("total_tokens", 0) for c in calls),
                "wall_seconds": time.monotonic() - started,
            },
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "output", "runtime", "protocol"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--concept-id", default="concept_227465aac868")
    parser.add_argument("--mode", choices=["mode_3", "integration"], default="mode_3")
    parser.add_argument("--resume-run")
    asyncio.run(probe(parser.parse_args()))
