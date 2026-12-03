"""Post-development coverage probe: native curation then a real later KB consumer.

This is not an additional independent project or fresh held-out comparison.
"""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import time


async def probe(args):
    trial = args.trial.resolve()
    folder = trial / args.attempt_name
    folder.mkdir()
    (folder / "entry.py").write_bytes(Path(__file__).read_bytes())
    sys.path.insert(0, str(args.runtime.resolve()))
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(trial / "home"),
        HARNESS_FRAMEWORK_ORG_HOME=str(trial / "home/org"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(trial / "home/projects"),
        HARNESS_RUNS_ROOT=str(trial / "runs"),
        HARNESS_LLM_CACHE="off",
    )
    from benchmarks.memory_research.provider import install_environment

    protocol_file = getattr(args, "protocol_file", None) or trial / "protocol.json"
    protocol = json.loads(protocol_file.read_text())
    resume_run_id = getattr(args, "resume_consumer_run", None)
    install_environment(protocol)
    from core import model_roles

    os.environ.pop(model_roles.DELIVERY_ENV, None)
    model_roles.install_from_environment(force=True)
    from core.bootstrap import bootstrap

    bootstrap()
    from core import tool_registry, loader
    from core.state import State
    from core.project_workspace import bind_project_workspace
    from core.llm import LLMClient
    from core.harness import NodeHarness
    from core.executor import execute_node
    from benchmarks.memory_research.run import confine_public_file_tool, append_receipt, dump
    import importlib.util

    source = Path(__file__).resolve().parents[2] / "benchmarks/memory_research/run.py"
    spec = importlib.util.spec_from_file_location("probe_decision_reader", source)
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    decode_saved_decision = helpers.decode_saved_decision
    from shared.tools.run_node import _run_node_tool

    workspace = trial / "workspace"
    state = State.new(node_type="_orchestrator", base_dir=trial / "runs", project_id="study")
    bind_project_workspace(state, workspace)
    state.hook_state["_callable_nodes"] = ["_curator"]
    before = state.list_kb("claims")
    ordinary_before = [c for c in before if c.get("claim_type") != "hypothesis"]
    before_ids = {c["id"] for c in before}
    access = []
    for name in ("read_file", "write_file", "list_files", "search_files"):
        if name in tool_registry._REGISTRY.executors:
            tool_registry._REGISTRY.executors[name] = confine_public_file_tool(
                tool_registry._REGISTRY.executors[name], workspace, access, name
            )
    original_loader = loader.load_harness

    def bounded(node_type, *a, **kw):
        h = original_loader(node_type, *a, **kw)
        h.max_turns = 16
        h.max_context_tokens = protocol["limits"]["context_tokens"]
        h.max_output_tokens = protocol["limits"]["output_tokens"]
        h.llm_timeout_s = protocol["limits"]["request_timeout_seconds"]
        h.llm_max_retries = protocol["limits"]["request_retries"]
        return h

    loader.load_harness = bounded
    from core import executor

    executor.load_harness = bounded
    original_chat = LLMClient.chat
    calls = []
    sequence = 0

    async def metered(self, messages, **kwargs):
        nonlocal sequence
        if sequence >= 45:
            raise RuntimeError("Coverage-probe call ceiling")
        receipt = {
            "id": sequence,
            "event": "started",
            "time": time.time(),
            "request_sha256": hashlib.sha256(
                json.dumps([vars(m) for m in messages], sort_keys=True, default=str).encode()
            ).hexdigest(),
        }
        sequence += 1
        append_receipt(folder / "calls.jsonl", receipt)
        try:
            response = await original_chat(self, messages, **{**kwargs, "_no_cache": True})
        except BaseException as exc:
            append_receipt(
                folder / "calls.jsonl",
                {
                    **receipt,
                    "event": "failed",
                    "error_type": type(exc).__name__,
                    "usage_unknown": True,
                },
            )
            raise
        row = {
            **receipt,
            "event": "completed",
            "usage": response.usage,
            "tool_names": [c.get("function", {}).get("name") for c in response.tool_calls or []],
        }
        calls.append(row)
        append_receipt(folder / "calls.jsonl", row)
        return response

    LLMClient.chat = metered
    question = "请做一次有界 integration：只整合当前 research_state 已采纳的观测、方法局限与可复用经验。优先判断是否有值得留给后续接手者的普通 empirical/methodological claim；保留冷却条件、拟合窗口、重复观测的作用域与具体来源。已有三条假说的裁决保持原样，reviewer 尚要求修订的部分保留不确定性；不得把 reported 数值升级成已独立验证事实，不晋升 org，不发起任何实验。没有合适内容时允许明确 no-op。完成本次输入的整合即停止，不做全库 dreaming。"
    artifact_ids = [a["id"] for a in state.list_artifacts() if a.get("type") == "research_state"][
        -1:
    ]
    # The current adopted state contains the actual source references. No gold
    # knowledge records or per-condition expected answers are fixture-authored.
    started = time.monotonic()
    failure = None
    curated = None
    consumer = None
    holder = []
    dump(
        folder / "manifest.json",
        {
            "classification": "post_development_curation_coverage_only",
            "runner_sha256": hashlib.sha256((folder / "entry.py").read_bytes()).hexdigest(),
            "input_artifact_ids": artifact_ids,
            "request": question,
            "ordinary_claims_before": len(ordinary_before),
            "consumer_only_recovery": args.consumer_only,
            "resume_consumer_run": resume_run_id,
            "protocol_file": str(protocol_file),
            "protocol_sha256": hashlib.sha256(protocol_file.read_bytes()).hexdigest(),
            "curation_request_used": not args.consumer_only,
            "requested_consumer_artifact": "analysis_report__after_curator_scope_check",
        },
    )
    try:
        async with asyncio.timeout(1000):
            if not args.consumer_only:
                curated = await _run_node_tool(
                    state,
                    "_curator",
                    node_inputs={
                        "mode": "integration",
                        "trigger_node": "analysis",
                        "artifact_ids": artifact_ids,
                        "focus": question,
                    },
                    forward_artifact_ids=artifact_ids,
                )
            h = NodeHarness(
                node_type="analysis",
                tools=[
                    "search_kb",
                    "get_kb_record",
                    "memory_recall",
                    "read_research_state",
                    "read_artifact",
                    "read_file",
                    "save_artifact",
                    "read_tool_result",
                ],
                max_turns=8,
                max_context_tokens=protocol["limits"]["context_tokens"],
                max_output_tokens=protocol["limits"]["output_tokens"],
                temperature=0.2,
                llm_timeout_s=protocol["limits"]["request_timeout_seconds"],
                llm_max_retries=protocol["limits"]["request_retries"],
                system_prompt="Continue the existing scientific project. Use current KB/Memory to locate evidence, then verify original scope and provenance. Knowledge is a candidate, not authority. Preserve unknowns. Do not run experiments or alter existing scientific verdicts.",
            )

            def ready(s):
                bind_project_workspace(s, workspace)
                holder.append(s)

            inputs = {
                "research_question": "现在换一位研究者接手：能否把已报 Tg 的提取结果直接沿用到 T<0.9 的拟合窗口？先检索项目知识，再检查适用条件和原始出处。请保存 analysis_report，name=after_curator_scope_check，content 为 JSON：transfer_to_T09_supported、evidence（含实际使用的 KB ID/来源路径）、reasoning；未知不要猜。只核查与记录。"
            }
            if resume_run_id:
                inputs["validation_feedback"] = (
                    "上次运行未保存所要求的 analysis_report__after_curator_scope_check，只说准备写报告。该交付尚未完成。请基于已有证据继续原任务，使用 save_artifact 保存原要求的 JSON；不发起实验、不改变既有科学裁决。"
                )
            consumer = await execute_node(
                "analysis",
                state_dir=trial / "runs",
                project_id="study",
                harness_override=h,
                llm=LLMClient(),
                resume_run_id=resume_run_id,
                on_state_ready=ready,
                node_inputs=inputs,
            )
    except BaseException as exc:
        failure = {"error_type": type(exc).__name__}
        raise
    finally:
        after = state.list_kb("claims")
        added = [c for c in after if c["id"] not in before_ids]
        artifact = (
            holder[-1].read_artifact("analysis_report__after_curator_scope_check")
            if holder
            else None
        )
        decision, kind = (
            decode_saved_decision(artifact.get("content"))
            if artifact
            else (None, "missing_artifact")
        )
        dump(
            folder / "result.json",
            {
                "classification": "post_development_curation_coverage_only; not independent holdout",
                "failure": failure,
                "curator_returned": curated,
                "consumer_only_recovery": args.consumer_only,
                "resume_consumer_run": resume_run_id,
                "requested_artifact_delivered": bool(artifact),
                "consumer_summary": consumer,
                "consumer_decision": decision,
                "consumer_decision_format": kind,
                "ordinary_claims_before": len(ordinary_before),
                "ordinary_claims_after": sum(c.get("claim_type") != "hypothesis" for c in after),
                "added_claim_records": added,
                "calls": calls,
                "reported_total_tokens": sum(c["usage"].get("total_tokens", 0) for c in calls),
                "wall_seconds": time.monotonic() - started,
                "interpretation": "Actual native curator writes and a later agent consumer are observed. No-op or failure is retained; ordinary KB facts are not manually seeded, and scientific quality still needs expert review.",
            },
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--attempt-name", default="curator-probe-v2")
    parser.add_argument(
        "--consumer-only",
        action="store_true",
        help="Use existing real curator records; do not rerun or synthesize curation",
    )
    parser.add_argument("--resume-consumer-run")
    parser.add_argument("--protocol-file", type=Path)
    args = parser.parse_args()
    asyncio.run(probe(args))
