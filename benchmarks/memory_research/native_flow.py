"""Post-exposure native producer/reviewer integration, retaining an agent-built project.

Run only after a primary trajectory finishes. This is a labelled integration probe,
not a fresh held-out outcome or a substitute for the desktop UI workflow.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stable_jobs(records):
    fields = (
        "job_id",
        "purpose",
        "resources",
        "status",
        "node_type",
        "run_id",
        "pid",
        "scheduler_job_id",
        "started_at",
        "expected_duration_s",
        "progress_probe",
        "last_progress",
    )
    return {row["job_id"]: {key: row.get(key) for key in fields} for row in records}


def import_archived_artifact(state, artifact, source_hash):
    """Import an actual old artifact, preserving origin/freeze; never create memory."""
    from core import artifact_provenance as provenance

    metadata = {
        **(artifact.get("metadata") or {}),
        "_forwarded_input": True,
        "evaluation_original_sha256": source_hash,
    }
    saved = state.save_artifact(
        artifact["type"],
        artifact["name"],
        artifact.get("content", ""),
        metadata,
        provenance=provenance.forwarded(
            artifact.get("provenance"), via_node_type=state.node_type, via_run_id=state.run_id
        ),
    )
    if metadata.get("frozen"):
        state.mark_frozen(saved["id"], frozen_at=metadata.get("frozen_at"))
    return saved


async def worker(args):
    trial = args.trial.resolve()
    result = json.loads((trial / "scored.json").read_text())
    if len(result.get("stages", [])) != 6 or result.get("infrastructure_failure"):
        raise ValueError(
            "Native continuation requires a completed primary project; never synthesize missing state"
        )
    folder = trial / args.attempt_name
    folder.mkdir()
    frozen_entry = folder / "native_entry.py"
    frozen_entry.write_bytes(Path(__file__).read_bytes())
    sys.path.insert(0, str(args.runtime.resolve()))
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(trial / "home"),
        HARNESS_FRAMEWORK_ORG_HOME=str(trial / "home/org"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(trial / "home/projects"),
        HARNESS_RUNS_ROOT=str(trial / "runs"),
        HARNESS_LLM_CACHE="off",
    )
    from benchmarks.memory_research.provider import install_environment

    protocol = json.loads((trial / "protocol.json").read_text())
    install_environment(protocol)
    from core import model_roles

    os.environ.pop(model_roles.DELIVERY_ENV, None)
    model_roles.install_from_environment(force=True)
    from core.bootstrap import bootstrap

    bootstrap()
    from core import memory, tool_registry, jobs
    from core.llm import LLMClient
    from core.state import State
    from core.project_workspace import bind_project_workspace
    from shared.tools.run_node import _run_node_tool
    from benchmarks.memory_research.run import confine_public_file_tool, append_receipt, dump

    workspace = trial / "workspace"
    before_head = subprocess.check_output(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"], text=True
    ).strip()
    before_run_ids = {p.name for p in (trial / "runs").iterdir() if p.is_dir()}
    parent = State.new(node_type="_orchestrator", base_dir=trial / "runs", project_id="study")
    bind_project_workspace(parent, workspace)
    parent.hook_state["_callable_nodes"] = ["analysis", "_reviewer"]
    before_jobs = [j.as_dict() for j in jobs.load(parent)]
    preserved = {
        item["id"]: hashlib.sha256(a["content"].encode()).hexdigest()
        for item in parent.list_artifacts()
        if (a := parent.read_artifact(item["id"]))
        and item["id"].startswith("analysis_report__checkpoint_")
    }
    spec = json.loads((trial / "spec.json").read_text())
    imports = []
    for source in spec["sources"]:
        path = Path(source["source_path"])
        if digest(path) != source["source_sha256"]:
            raise ValueError("Archived artifact changed")
        archived = json.loads(path.read_text())
        saved = import_archived_artifact(parent, archived, source["source_sha256"])
        imports.append(
            {
                "id": saved["id"],
                "original_sha256": source["source_sha256"],
                "frozen": bool((archived.get("metadata") or {}).get("frozen")),
                "origin": archived.get("provenance"),
            }
        )
    accesses = []
    for name in ("read_file", "write_file", "list_files", "search_files"):
        if name in tool_registry._REGISTRY.executors:
            tool_registry._REGISTRY.executors[name] = confine_public_file_tool(
                tool_registry._REGISTRY.executors[name], workspace, accesses, name
            )
    if result["arm"] == "disabled":
        memory.read_document = lambda state: ""
        State.list_kb = lambda self, entity, **kwargs: []
        State.get_kb_record = lambda self, entity, kb_id, **kwargs: None
        from core import agent_loop

        agent_loop._ALWAYS_ON_HOOKS = [
            n
            for n in agent_loop._ALWAYS_ON_HOOKS
            if n
            not in {
                "memory_delta",
                "memory_onboarding",
                "kb_delta",
                "org_orientation",
                "law_review_gate",
            }
        ]
    # Bounds are owner configuration in this isolated process; native prompts,
    # scientific hooks, lifecycle tools, gates and review dispatch run unchanged.
    from core import loader

    original_loader = loader.load_harness

    def bounded(node_type, *a, **kw):
        harness = original_loader(node_type, *a, **kw)
        harness.max_turns = 24 if node_type == "analysis" else 14
        harness.max_context_tokens = protocol["limits"]["context_tokens"]
        harness.max_output_tokens = protocol["limits"]["output_tokens"]
        harness.llm_timeout_s = protocol["limits"]["request_timeout_seconds"]
        harness.llm_max_retries = protocol["limits"]["request_retries"]
        harness.callable_nodes = [
            n for n in harness.callable_nodes if n in {"analysis", "_reviewer"}
        ]
        if result["arm"] == "disabled":
            harness.tools = [
                n
                for n in harness.tools
                if n
                not in {
                    "memory_note",
                    "memory_recall",
                    "memory_maintain",
                    "search_kb",
                    "get_kb_record",
                    "create_claim",
                    "create_concept",
                    "curator_scan",
                    "kb_provenance",
                    "scan_artifact_disagreements",
                }
            ]
        return harness

    loader.load_harness = bounded
    from core import executor

    executor.load_harness = bounded
    original_chat = LLMClient.chat
    calls = []
    call_sequence = 0

    async def metered(self, messages, **kw):
        nonlocal call_sequence
        if call_sequence >= 70:
            raise RuntimeError("Integration model-call ceiling reached")
        receipt = {
            "id": call_sequence,
            "event": "started",
            "time": time.time(),
            "request_sha256": hashlib.sha256(
                json.dumps([vars(m) for m in messages], sort_keys=True, default=str).encode()
            ).hexdigest(),
        }
        call_sequence += 1
        append_receipt(folder / "calls.jsonl", receipt)
        started = time.monotonic()
        try:
            response = await original_chat(self, messages, **{**kw, "_no_cache": True})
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
        record = {
            **receipt,
            "event": "completed",
            "seconds": time.monotonic() - started,
            "usage": response.usage,
            "tool_names": [c.get("function", {}).get("name") for c in response.tool_calls or []],
        }
        calls.append(record)
        append_receipt(folder / "calls.jsonl", record)
        return response

    LLMClient.chat = metered
    question = "这是对已有科研项目的后续证据审查。已有 research_state 与实际产物必须保留并沿用；历史预注册和结果已按原始来源与冻结状态接入。请走原生 revise 流程，核对旧状态和实际结果是否一致，更新有依据的裁决、保留未知和 inconclusive，并给出可行下一步。不要发起新模拟、模型标注、文献服务或其它外部实验，不新增或改写科学承诺。本轮只用既有材料；输入来源的结论需要核对，数值重算不增加独立研究或物理样本。"
    failed = None
    out = None
    started = time.monotonic()
    dump(
        folder / "manifest.json",
        {
            "native_runner_sha256": digest(frozen_entry),
            "source_primary_scored_sha256": digest(trial / "scored.json"),
            "before_head": before_head,
            "imports": imports,
            "request": question,
            "status": "frozen_before_native_model_calls",
        },
    )
    try:
        async with asyncio.timeout(1100):
            out = await _run_node_tool(
                parent,
                "analysis",
                node_inputs={
                    "research_question": question,
                    "research_goal": {"user_prompt": question},
                },
                forward_artifact_ids=[i["id"] for i in imports],
            )
    except BaseException as exc:
        failed = {
            "type": type(exc).__name__,
            "layer": "model_service"
            if type(exc).__module__.startswith(("httpx", "httpcore"))
            else "integration",
        }
        raise
    finally:
        unchanged = {
            key: bool((a := parent.read_artifact(key)))
            and hashlib.sha256(a["content"].encode()).hexdigest() == value
            for key, value in preserved.items()
        }
        after_jobs = [j.as_dict() for j in jobs.load(parent)]
        events = []
        new_runs = [
            p for p in (trial / "runs").iterdir() if p.is_dir() and p.name not in before_run_ids
        ]
        for f in [p / "transcript.jsonl" for p in new_runs if (p / "transcript.jsonl").exists()]:
            events.extend(json.loads(l) for l in f.read_text().splitlines() if l.strip())
        dump(
            folder / "result.json",
            {
                "classification": "post_exposure_native_integration_not_fresh_holdout",
                "arm": result["arm"],
                "project": result["project"],
                "source_primary_runner_sha256": result["runner_sha256"],
                "native_runner_sha256": digest(frozen_entry),
                "before_head": before_head,
                "imports": imports,
                "returned": out,
                "failure": failed,
                "calls": calls,
                "reported_total_tokens": sum(c["usage"].get("total_tokens", 0) for c in calls),
                "wall_seconds": time.monotonic() - started,
                "original_checkpoint_contents_preserved": unchanged,
                "original_jobs_unchanged": stable_jobs(before_jobs) == stable_jobs(after_jobs),
                "before_job_records": before_jobs,
                "after_job_records": after_jobs,
                "native_node_summaries": [
                    json.loads((p / "summary.json").read_text())
                    for p in new_runs
                    if (p / "summary.json").exists()
                ],
                "visible_claim_count": len(parent.list_kb("claims")),
                "projected_claim_events": [
                    e for e in events if e.get("event") == "kb_claim_projected"
                ],
                "pending_post_node_flow": parent.hook_state.get("pending_post_node_flow"),
                "interpretation": "Actual native Analysis prompts/hooks, KB projection, child dispatch and automatic reviewer were invoked. Pending user decisions are left pending. This is not a complete desktop UI test or independent expert review.",
            },
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--attempt-name", default="native-flow")
    args = parser.parse_args()
    if Path(args.attempt_name).name != args.attempt_name or args.attempt_name in {".", ".."}:
        raise ValueError("Attempt name must be one directory name")
    if (args.trial / args.attempt_name).exists():
        raise ValueError("Never overwrite an integration attempt")
    try:
        asyncio.run(worker(args))
    except BaseException as exc:
        folder = args.trial / args.attempt_name
        if folder.exists() and not (folder / "result.json").exists():
            (folder / "setup-failure.json").write_text(
                json.dumps(
                    {
                        "classification": "native_integration_setup_failure",
                        "error_type": type(exc).__name__,
                        "native_runner_sha256": digest(Path(__file__)),
                    },
                    indent=2,
                )
                + "\n"
            )
        raise
