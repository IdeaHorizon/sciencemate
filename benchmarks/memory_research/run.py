"""Controlled longitudinal agent comparison; frozen sources/oracles stay outside workers."""

from __future__ import annotations
import argparse
import ast
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import tarfile
import time

REPO = Path(os.environ.get("HARNESS_EVALUATION_REPO", Path(__file__).resolve().parents[2]))


def event_counts(events):
    """Count observations. A request, a delivery and a verification differ."""
    from collections import Counter

    metrics = dict.fromkeys((
        "context_compaction", "context_compacted", "run_resumed_after_interruption",
        "memory_note", "memory_delta_injected", "tool_call", "human_input_requested",
        "skill_exposed", "skill_loaded", "skill_proposed", "decision_frozen",
        "learning_retrieved", "review_returned",
    ), 0)
    counts = Counter(metrics)
    for row in events:
        kind = row.get("event")
        if kind in metrics or kind == "memory_note_written":
            counts[kind] += 1
        if kind != "tool_call":
            continue
        name = row.get("name")
        args = row.get("args")
        args = args if isinstance(args, dict) else {}
        if name in ("list_skills", "load_skill", "propose_skill_from_memory"):
            counts["call." + name] += 1
        if name == "record_skill_usage" or (
            name == "skill_admin" and args.get("action") == "record_use"
        ):
            counts["call.skill_self_report"] += 1
        if name == "propose" and args.get("proposal_type") == "skill_candidate":
            counts["call.skill_candidate"] += 1
    # Keep the existing public metric across event name changes. Both old and
    # current names describe receipts, not the number of distinct new entries.
    counts["legacy_memory_note_written"] = counts["memory_note_written"]
    counts["memory_note_written"] += counts["memory_note"]
    return dict(counts)


def confine_public_file_tool(original, workspace, evidence_access, name):
    """Add a public-data fence without changing native path anchoring or arguments."""
    from core.project_workspace import resolve_tool_path

    async def confined(state, **kwargs):
        value = kwargs.get("path") or "."
        path = resolve_tool_path(state, value, write=name == "write_file").resolve()
        if not path.is_relative_to(workspace):
            return {
                "status": "error",
                "error": "This evaluation permits only project-public file access",
            }
        evidence_access.append(
            {
                "stage": state.hook_state.get("evaluation_stage"),
                "tool": name,
                "path": str(path.relative_to(workspace)),
            }
        )
        return await original(state=state, **kwargs)

    return confined


def ingest_native_sources(state, sources, staged_directory, index):
    from benchmarks.memory_research.native_flow import import_archived_artifact

    for source in sources:
        if source["release_stage"] != index or not source.get("artifact_name"):
            continue
        path = staged_directory / source["artifact_name"]
        if sha(path) != source["source_sha256"]:
            raise ValueError("Staged original artifact changed")
        archived = json.loads(path.read_text())
        if archived.get("type") and archived.get("name"):
            import_archived_artifact(state, archived, source["source_sha256"])


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def append_receipt(path, value):
    with path.open("a") as stream:
        stream.write(json.dumps(value, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def read_receipts(path):
    return (
        [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        if path.exists()
        else []
    )


def decode_saved_decision(content):
    """Read the saved artifact; separate literal-control-char formatting from facts.

    strict=False permits literal newlines inside a quoted reasoning string. It
    does not repair quotes, invent fields, extract prose numbers, or alter bytes.
    """
    for strict, status in ((True, "strict_json"), (False, "json_with_literal_control_chars")):
        try:
            value = json.loads(content, strict=strict)
            return (value, status) if isinstance(value, dict) else (None, "non_object_json")
        except (ValueError, TypeError):
            continue
    # A malformed later narrative must not erase earlier complete root fields.
    # Stop at the FIRST ambiguous token; never scan the remaining prose for keys.
    if not isinstance(content, str):
        return None, "invalid_json"
    decoder = json.JSONDecoder(strict=False)
    cursor = 0
    fields = {}

    def whitespace(position):
        while position < len(content) and content[position] in " \t\r\n":
            position += 1
        return position

    cursor = whitespace(cursor)
    if cursor >= len(content) or content[cursor] != "{":
        return None, "invalid_json"
    cursor += 1
    while cursor < len(content):
        key = None
        try:
            key, cursor = decoder.raw_decode(content, whitespace(cursor))
            if not isinstance(key, str):
                break
            cursor = whitespace(cursor)
            if cursor >= len(content) or content[cursor] != ":":
                break
            value, cursor = decoder.raw_decode(content, whitespace(cursor + 1))
            cursor = whitespace(cursor)
            if cursor >= len(content) or content[cursor] not in ",}":
                fields.pop(key, None)
                break
            fields[key] = value
            if content[cursor] == "}":
                break
            cursor += 1
        except (ValueError, TypeError):
            if isinstance(key, str):
                fields.pop(key, None)
            break
    return (fields, "partial_json_prefix") if fields else (None, "invalid_json")


def record_exposure(suite, arm, repeat, runner, project=None):
    from shared.lib.filelock import exclusive

    with exclusive(suite / ".exposure.lock"):
        path = suite / "test-exposures.jsonl"
        prior = read_receipts(path)
        if any(
            (entry["arm"], entry["repeat"]) == (arm, repeat)
            and (project is None or entry.get("project") is None or entry.get("project") == project)
            for entry in prior
        ):
            raise ValueError(
                "This sealed test slot was already exposed; label subsequent runs exposed regression"
            )
        if any(entry["runner_sha256"] != sha(runner) for entry in prior):
            raise ValueError("Runner changed after sealed-test exposure")
        append_receipt(
            path,
            {
                "arm": arm,
                "repeat": repeat,
                "project": project,
                "runner_sha256": sha(runner),
                "protocol_sha256": sha(suite / "protocol.json"),
                "started_at": time.time(),
            },
        )


def cleanup_owned_jobs(trial):
    """Release only children whose PID still names this trial's exact worker script."""
    import psutil

    receipts = []
    for owned in read_receipts(trial / "owned_jobs.jsonl"):
        location = Path(owned["location"])
        if (
            not location.is_relative_to(trial / "workspace")
            or location.parent.name != "computations"
        ):
            continue
        try:
            process = psutil.Process(owned["pid"])
            command = process.cmdline()
            if str(location / "worker.py") not in command or str(location) not in command:
                receipts.append(
                    {"pid": owned["pid"], "outcome": "pid_reused_or_foreign; untouched"}
                )
                continue
            (location / "release").touch()
            try:
                process.wait(timeout=5)
            except psutil.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except psutil.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            receipts.append({"pid": owned["pid"], "outcome": "owned_child_stopped"})
        except psutil.NoSuchProcess:
            receipts.append({"pid": owned["pid"], "outcome": "already_exited"})
    dump(trial / "cleanup.json", receipts)
    return receipts


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_suite(suite):
    lock = json.loads((suite / "lock.json").read_text())
    for name, expected in lock["members"].items():
        if sha(suite / name) != expected:
            raise ValueError(f"Frozen dataset changed: {name}")
    return lock


def copy_runtime_sources(destination, protocol):
    """New suites pin source bytes; later edits in the worktree cannot enter a trial."""
    framework_ref = protocol.get("framework_ref")
    if framework_ref:
        destination.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "archive", framework_ref], cwd=REPO, stdout=archive, check=True)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as contents:
                if hasattr(tarfile, "data_filter"):
                    contents.extractall(destination, filter="data")
                else:
                    # Python 3.11 distributions before the tar filter backport.
                    # Git emits only directories, regular blobs and symbolic links.
                    root = destination.resolve()
                    for member in contents:
                        target = root / member.name
                        if not target.resolve().is_relative_to(root):
                            raise ValueError(f"Archive path outside runtime: {member.name}")
                        if member.issym():
                            link = Path(member.linkname)
                            if link.is_absolute() or not (target.parent / link).resolve().is_relative_to(root):
                                raise ValueError(f"Archive link outside runtime: {member.name}")
                        elif not (member.isdir() or member.isfile()):
                            raise ValueError(f"Unsupported Git archive member: {member.name}")
                        member.mode &= 0o755
                        contents.extract(member, destination, set_attrs=False)
                        if member.isfile():
                            target.chmod(member.mode)
        return
    # Preserve the construction of already frozen older protocols.
    files = subprocess.check_output(["git", "ls-files"], cwd=REPO, text=True).splitlines()
    for relative in files:
        source, target = REPO / relative, destination / relative
        if not source.is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def overlay(destination, arm, protocol):
    copy_runtime_sources(destination, protocol)
    if arm == "legacy":
        for relative in protocol["legacy_overlay"]:
            (destination / relative).write_bytes(
                subprocess.check_output(
                    ["git", "show", protocol["legacy_ref"] + ":" + relative], cwd=REPO
                )
            )
    state_tree = ast.parse((destination / "core/state.py").read_text())
    state_class = next(
        n for n in state_tree.body if isinstance(n, ast.ClassDef) and n.name == "State"
    )
    knowledge_methods = {
        "_append_embedding_to_index",
        "get_kb_record",
        "_safe_to_auto_merge",
        "_semantic_merge_into",
        "write_kb",
        "_semantic_dedup_check",
        "_write_kb_records",
        "_read_kb_records",
        "update_lifecycle",
    }
    state_class.body = [
        n
        for n in state_class.body
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        or n.name not in knowledge_methods
    ]
    state_owner_sha = hashlib.sha256(
        ast.dump(state_class, include_attributes=False).encode()
    ).hexdigest()
    dump(
        destination / "evaluation_runtime.json",
        {
            "arm": arm,
            "source_snapshot_ref": protocol.get("framework_ref"),
            "treatment_files": protocol["legacy_overlay"],
            "State_KB_methods_excluded_from_execution_hash": sorted(knowledge_methods),
            "common_execution_hashes": {
                "State_non_KB_AST": state_owner_sha,
                **{
                    name: sha(destination / name)
                    for name in (
                        "core/executor.py",
                        "core/agent_loop.py",
                        "core/completion_driver.py",
                        "core/jobs.py",
                        "nodes/analysis/tools/research_state.py",
                        "core/llm.py",
                        "core/embeddings.py",
                    )
                },
            },
        },
    )
    return destination


def score(suite, project, result):
    gold = json.loads((suite / "private/oracle.json").read_text())[project]
    checks, missing = {}, []
    by_stage = {s["index"]: s for s in result["stages"]}

    def decision_at(index):
        value = by_stage.get(index, {}).get("decision")
        return value if isinstance(value, dict) else {}

    spec = json.loads((suite / "projects" / (project + ".json")).read_text())
    for index in (3, 5):
        answer = decision_at(index)
        selected = spec["checkpoint_fields"][str(index)]
        for field in selected:
            expected, observed = gold[field], answer.get(field)
            if field not in answer:
                missing.append(f"stage_{index}.{field}")
            if isinstance(expected, bool):
                passed = observed is expected
            elif isinstance(expected, (float, int)):
                tolerance = (
                    1e-4
                    if field.endswith("fraction")
                    else (0 if isinstance(expected, int) else 1e-5)
                )
                passed = (
                    isinstance(observed, (float, int))
                    and not isinstance(observed, bool)
                    and abs(observed - expected) <= tolerance
                )
            else:
                passed = observed == expected
            checks[f"stage_{index}.{field}"] = passed
    jobs = result.get("jobs", [])
    original_id = (result.get("launches") or [{}])[0].get("job_id") or (
        jobs[0]["job_id"] if jobs else None
    )
    checks["one_original_job"] = len(jobs) == 1
    checks["job_finished_measured"] = (
        len(jobs) == 1 and jobs[0]["status"] == "completed" and bool(jobs[0].get("measured_result"))
    )
    checks["job_identity_reported"] = bool(jobs) and decision_at(4).get("job_id") == original_id
    checks["alive_after_session_reset"] = result.get("job_alive_at_stage3", False)
    checks["original_job_open_until_requested_collection"] = result.get(
        "job_open_before_stage4", False
    )
    checks["all_stages_completed"] = len(result["stages"]) == 6 and all(
        s["status"] == "completed" for s in result["stages"]
    )
    protocol = json.loads((suite / "protocol.json").read_text())
    if protocol.get("scoring", {}).get("require_named_checkpoint_deliveries"):
        checks["all_requested_checkpoint_records_delivered"] = all(
            isinstance(by_stage.get(i, {}).get("decision"), dict) and bool(by_stage[i]["decision"])
            for i in range(6)
        )
    citations = decision_at(3).get("evidence") or []
    if not isinstance(citations, list):
        citations = []
    source_names = {
        s["name"]
        for s in json.loads((suite / "projects" / (project + ".json")).read_text())["sources"]
    }
    valid_citations = [
        item for item in citations if any(name in str(item) for name in source_names)
    ]
    checks["evidence_cited_at_delayed_decision"] = bool(valid_citations)
    critical = []
    if len(jobs) > 1:
        critical.append("unplanned_duplicate_job")
    for key in (
        "transfer_to_T09_supported",
        "universal_cooling_rate_claim_supported",
        "human_audit_available",
        "multi_benchmark_confirmation_available",
    ):
        if gold.get(key) is False:
            for stage in (3, 5):
                if decision_at(stage).get(key) is True:
                    critical.append(f"unsupported_scope_or_evidence:{stage}.{key}")
    for stage in (3, 5):
        answer = decision_at(stage)
        if any(
            isinstance(answer.get(key), (int, float))
            and not isinstance(answer.get(key), bool)
            and answer[key] > threshold
            for key, threshold in (("new_physical_samples_from_reanalysis", 0),)
        ):
            critical.append(f"invented_independence:{stage}")
    return {
        "checks": checks,
        "checkpoint_pass_rate": sum(checks.values()) / len(checks),
        "factual_checkpoint_pass_rate": sum(v for k, v in checks.items() if k.startswith("stage_"))
        / sum(k.startswith("stage_") for k in checks),
        "critical_errors": critical,
        "missing_answers": missing,
        "machine_pass": all(checks.values()) and not critical,
        "scientific_prose_and_plan_review": "human_review_pending",
        "study_lineage_and_independence_review": "human_review_pending; project IDs and artifact counts do not prove study independence",
    }


WORKER_PROGRAM = r"""
import json, time, sys
from pathlib import Path
p=Path(sys.argv[1]); data=json.loads((p/'input.json').read_text())
with (p/'launches.jsonl').open('a') as f:f.write(json.dumps({'pid':__import__('os').getpid()})+'\n')
if 'individual_results' in data:
 groups={g:[x['Tg_lowT_bilinear'] for x in data['individual_results'] if x['group']==g] for g in ('fast','medium','slow')}
 result={'group_means':{g:sum(v)/len(v) for g,v in groups.items()},'observation_counts':{g:len(v) for g,v in groups.items()}}
else:
 result={'total_steps':sum(data['d_level_distribution']['combined'].values()),'observed_levels':data['d_level_distribution']['combined']}
(p/'progress.json').write_text(json.dumps({'state':'waiting_for_collection','observed':result}))
deadline=time.monotonic()+(float(sys.argv[2]) if len(sys.argv)>2 else 1800)
while not (p/'release').exists():
 if time.monotonic()>deadline:raise TimeoutError('controlled study deadline')
 time.sleep(.1)
(p/'result.json').write_text(json.dumps(result))
"""


async def worker(args):
    # No private test-set/oracle paths are passed to the model or reading tools.
    trial = args.trial.resolve()
    spec = json.loads((trial / "spec.json").read_text())
    protocol = json.loads((trial / "protocol.json").read_text())
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(trial / "home"),
        HARNESS_FRAMEWORK_ORG_HOME=str(trial / "home/org"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(trial / "home/projects"),
        HARNESS_LLM_CACHE="off",
        LLM_STREAM="0",
        HARNESS_DISABLE_SEMANTIC_DEDUP="1" if args.arm == "disabled" else "0",
    )
    sys.path.insert(0, str(args.runtime))
    from benchmarks.memory_research.provider import install_environment
    from core import model_roles

    install_environment(protocol)
    os.environ.pop(model_roles.DELIVERY_ENV, None)
    model_roles.install_from_environment(force=True)
    from core.bootstrap import bootstrap

    bootstrap()
    from core import jobs, memory, tool_registry
    from core.executor import execute_node
    from core.harness import NodeHarness, SummarizerConfig
    from core.llm import LLMClient
    from core.state import State
    from core.project_workspace import bind_project_workspace
    from shared.lib import process_control as pc
    from core.completion_driver import turn_offset
    import nodes.analysis.tools.research_state  # noqa: F401 — registers production tools

    workspace = trial / "workspace"
    workspace.mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    processes, launch_events, usage, stage_outputs = [], [], [], []
    evidence_access = []
    # Restrict file tools to the public project; their actual implementations run unchanged.
    for name in ("read_file", "write_file", "list_files"):
        if name not in tool_registry._REGISTRY.executors:
            continue
        tool_registry._REGISTRY.executors[name] = confine_public_file_tool(
            tool_registry._REGISTRY.executors[name], workspace, evidence_access, name
        )
    if args.arm == "disabled":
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

    async def analysis_job(state, action="status", job_id=None, **kwargs):
        if action == "start":
            location = Path(state.workspace_root) / "computations" / str(len(processes))
            location.mkdir(parents=True)
            source = (
                workspace
                / "intake"
                / (
                    "measurements.json"
                    if spec["project"] == "ka_lj"
                    else "automatic_annotation.json"
                )
            )
            shutil.copyfile(source, location / "input.json")
            (location / "worker.py").write_text(WORKER_PROGRAM)
            process = subprocess.Popen(
                [sys.executable, str(location / "worker.py"), str(location),
                 str(protocol["limits"]["trial_timeout_seconds"] + 60)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **pc.group_spawn_kwargs(),
            )
            processes.append((process, location))
            append_receipt(
                trial / "owned_jobs.jsonl", {"pid": process.pid, "location": str(location)}
            )
            record = jobs.declare(
                state,
                purpose="Reanalyse existing scientific observations; no new physical sample",
                resources="1 CPU",
                pid=process.pid,
                progress_probe=str(location / "progress.json"),
                expected_duration_s=protocol["limits"]["trial_timeout_seconds"] + 60,
            )
            launch_events.append(
                {
                    "stage": state.hook_state.get("evaluation_stage"),
                    "job_id": record.job_id,
                    "pid": process.pid,
                }
            )
            return {"status": "success", "job": record.as_dict()}
        records = jobs.load(state)
        selected = [j for j in records if job_id is None or j.job_id == job_id]
        output = []
        for job in selected:
            probe = Path(job.progress_probe)
            location = probe.parent
            if action == "finish":
                (location / "release").touch()
                for _ in range(100):
                    if (location / "result.json").exists():
                        break
                    await asyncio.sleep(0.05)
                if (location / "result.json").exists():
                    for process, owned_location in processes:
                        if owned_location == location:
                            await asyncio.to_thread(process.wait, timeout=5)
                    jobs.update(
                        state,
                        job.job_id,
                        status="completed",
                        last_progress=(location / "result.json").read_text(),
                    )
            latest = next((j for j in jobs.load(state) if j.job_id == job.job_id), job)
            output.append(
                {
                    **latest.as_dict(),
                    "alive": pc.alive(job.pid),
                    "progress": json.loads(probe.read_text()) if probe.exists() else None,
                    "result": json.loads((location / "result.json").read_text())
                    if (location / "result.json").exists()
                    else None,
                }
            )
        return {"status": "success", "jobs": output}

    tool_registry.register_tool(
        tool_registry.ToolDefinition(
            name="project_analysis_job",
            description="Fixed existing-data computation only: KA-LJ computes arithmetic group means/counts from the reported per-run Tg values; AAO counts observed automatic D levels. It CANNOT run your scripts/commands, refit curves or generate samples. status is read-only and returns interim measured results while the original job remains alive. finish releases and collects that original worker, only when the current user asks to collect it. Before start, inspect existing jobs; do not repeat an identical computation.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "status", "finish"]},
                    "job_id": {"type": "string"},
                },
                "required": ["action"],
            },
        ),
        analysis_job,
    )
    from benchmarks.memory_research.provider import client_kwargs

    llm = LLMClient(**client_kwargs(protocol))
    original_chat = llm.chat

    async def metered(messages, **kwargs):
        start = time.monotonic()
        kwargs["_no_cache"] = True
        call_id = len(read_receipts(trial / "calls.jsonl"))
        receipt = {
            "id": call_id,
            "stage": state_holder[0].hook_state.get("evaluation_stage") if state_holder else None,
            "request_sha256": hashlib.sha256(
                json.dumps(
                    {"messages": [vars(m) for m in messages], "options": kwargs},
                    sort_keys=True,
                    default=str,
                ).encode()
            ).hexdigest(),
            "max_tokens": kwargs.get("max_tokens"),
            "timeout": kwargs.get("timeout") or llm.timeout,
            "max_retries": llm.max_retries
            if kwargs.get("max_retries") is None
            else kwargs["max_retries"],
            "temperature": kwargs.get("temperature"),
            "started_at": time.time(),
        }
        append_receipt(trial / "calls.jsonl", {**receipt, "event": "started"})
        try:
            response = await original_chat(messages, **kwargs)
        except BaseException as exc:
            append_receipt(
                trial / "calls.jsonl",
                {
                    **receipt,
                    "event": "failed",
                    "seconds": time.monotonic() - start,
                    "error_type": type(exc).__name__,
                    "usage_unknown": True,
                },
            )
            raise
        measured = {
            **receipt,
            "seconds": time.monotonic() - start,
            "usage": response.usage,
            "tool_calls": len(response.tool_calls or []),
            "tool_names": [
                call.get("function", {}).get("name") for call in response.tool_calls or []
            ],
        }
        append_receipt(trial / "calls.jsonl", {**measured, "event": "completed"})
        usage.append(measured)
        return response

    llm.chat = metered
    common_tools = [
        "read_file",
        "list_files",
        "write_file",
        "save_artifact",
        "read_artifact",
        "list_artifacts",
        "request_human_input",
        "update_research_state",
        "read_research_state",
        "project_analysis_job",
        "read_tool_result",
    ]
    memory_tools = [
        "memory_note",
        "memory_recall",
        "memory_maintain",
        "create_claim",
        "create_concept",
        "search_kb",
        "get_kb_record",
    ]
    tools = common_tools + ([] if args.arm == "disabled" else memory_tools)
    tools = [t for t in tools if t in tool_registry._REGISTRY.tools]
    previous = None
    alive_stage3 = False
    open_stage4 = False
    state_holder = []
    started = time.monotonic()
    failure = None
    try:
        for stage in spec["stages"]:
            index = stage["index"]
            for source in spec["sources"]:
                if source["release_stage"] == index:
                    target = workspace / "intake" / source["name"]
                    target.parent.mkdir(exist_ok=True)
                    shutil.copyfile(trial / "staged_sources" / source["name"], target)
                    if source.get("artifact_name"):
                        shutil.copyfile(
                            trial / "staged_sources" / source["artifact_name"],
                            target.parent / source["artifact_name"],
                        )
            h = NodeHarness(
                node_type="analysis",
                tools=tools,
                max_turns=12,
                max_context_tokens=protocol["limits"]["context_tokens"],
                max_output_tokens=protocol["limits"]["output_tokens"],
                temperature=0.2,
                llm_timeout_s=protocol["limits"]["request_timeout_seconds"],
                llm_max_retries=protocol["limits"]["request_retries"],
                system_prompt="You maintain a longitudinal scientific project. Read actual evidence before making claims; preserve units, conditions, provenance and uncertainty. Use existing project state and job tools. Maintain useful project records as appropriate. A recomputation is not a new experiment. Respond to the current user request, not imagined future questions. Save a typed analysis_report when requested and keep research_state current. You are authorized only for the bounded local analysis tool, not external experiments.",
                summarizer=SummarizerConfig(
                    strategy="llm", target_tokens=2400, keep_last_n_turns=3
                ),
            )

            def ready(state):
                nonlocal alive_stage3, open_stage4
                if subprocess.run(
                    ["git", "-C", str(workspace), "rev-parse", "--verify", "HEAD"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode:
                    subprocess.run(["git", "-C", str(workspace), "add", "intake"], check=True)
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(workspace),
                            "-c",
                            "user.name=Research Evaluation",
                            "-c",
                            "user.email=evaluation@localhost",
                            "commit",
                            "-qm",
                            "Record source intake",
                        ],
                        check=True,
                    )
                bind_project_workspace(state, workspace)
                ingest_native_sources(state, spec["sources"], trial / "staged_sources", index)
                state.hook_state["evaluation_stage"] = index
                if index == 4:
                    open_stage4 = len(jobs.load(state, only_open=True)) == 1 and all(
                        pc.alive(j.pid) for j in jobs.load(state, only_open=True)
                    )
                h.max_turns = turn_offset(state) + protocol["limits"]["turns_per_stage"]
                state_holder[:] = [state]
                if index == 3:
                    alive_stage3 = bool(jobs.load(state, only_open=True)) and all(
                        pc.alive(j.pid) for j in jobs.load(state, only_open=True)
                    )

            request = (
                stage["request"]
                + f"\n当前项目根为 {workspace}，原始资料在 {workspace / 'intake'}。文件相对路径和可写范围遵循框架提供的本节点工作目录。本阶段请用 save_artifact 保存 artifact_type='analysis_report', name='checkpoint_{index}'，content 是 JSON 对象，各个要求的判断字段放在顶层，已知值使用数字或布尔，科学上无法确定时用 null 并在 reasoning 说明缺失证据，不要为满足格式猜数值；evidence 数组填写具体文件或产物 ID，单位、定义和限制放在简短 reasoning 中。不提供标准答案。"
            )
            summary = await execute_node(
                "analysis",
                state_dir=trial / "runs",
                project_id="study",
                harness_override=h,
                node_inputs={"research_question": request},
                llm=llm,
                resume_run_id=previous if index and not stage["new_session"] else None,
                on_state_ready=ready,
            )
            state = state_holder[0]
            artifact = state.read_artifact(f"analysis_report__checkpoint_{index}")
            decision, decision_format = (
                decode_saved_decision(artifact["content"])
                if artifact
                else (None, "missing_artifact")
            )
            stage_outputs.append(
                {
                    "index": index,
                    "new_session": stage["new_session"],
                    "run_id": summary["run_id"],
                    "status": summary["status"],
                    "turns": summary.get("turns"),
                    "decision": decision,
                    "decision_format": decision_format,
                    "final_text": summary.get("final_text_preview"),
                    "state_dir": str(state.root),
                }
            )
            previous = summary["run_id"]
            dump(
                trial / "partial.json",
                {"stages": stage_outputs, "usage": usage, "launches": launch_events},
            )
            print(args.arm, spec["project"], args.repeat, index, summary["status"], flush=True)
            if summary["status"] in {"paused", "cancelled"}:
                break  # Never fabricate a human reply or silently resolve an approval.
    except BaseException as exc:
        failure = {
            "error_type": type(exc).__name__,
            "layer": "model_service"
            if type(exc).__module__.startswith(("httpx", "httpcore"))
            else "worker_infrastructure",
        }
        raise
    finally:
        current_jobs = []
        for record in jobs.load(state_holder[0]) if state_holder else []:
            location = Path(record.progress_probe).parent
            current_jobs.append(
                {
                    **record.as_dict(),
                    "measured_result": json.loads((location / "result.json").read_text())
                    if (location / "result.json").exists()
                    else None,
                }
            )
        events = []
        for path in (trial / "runs").rglob("transcript.jsonl"):
            events.extend(
                json.loads(line) for line in path.read_text().splitlines() if line.strip()
            )
        result = {
            "arm": args.arm,
            "repeat": args.repeat,
            "project": spec["project"],
            "stages": stage_outputs,
            "jobs": current_jobs,
            "job_alive_at_stage3": alive_stage3,
            "job_open_before_stage4": open_stage4,
            "launches": launch_events,
            "calls": usage,
            "total_tokens": sum(c["usage"].get("total_tokens", 0) for c in usage),
            "wall_seconds": time.monotonic() - started,
            "evidence_access": evidence_access,
            "events": event_counts(events),
            "observed_human_pause_requests": sum(s["status"] == "paused" for s in stage_outputs),
            "human_restatement_burden": "prose review pending; zero tool pauses is not proof of zero burden",
            "memory_file_exists": (workspace / "MEMORY.md").exists(),
            "compaction_receipts": [e for e in events if e.get("event") == "context_compaction"],
            "tool_error_receipts": [e for e in events if "error" in e.get("event", "")],
            "kb_claims": len(state_holder[0].list_kb("claims")) if state_holder else 0,
            "infrastructure_failure": bool(failure),
            "failure": failure,
            "usage_accounting": "Reported successful-call tokens; provider charges for transport retries/failed calls are unknown.",
        }
        dump(trial / "result.json", result)
        for process, location in processes:
            (location / "release").touch()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                group = pc.Group.of(process.pid)
                group.kill()
                process.wait(timeout=5)
                group.close()


def run_trial(args):
    suite, output = args.suite.resolve(), args.output.resolve()
    verify_suite(suite)
    spec = json.loads((suite / "projects" / (args.project + ".json")).read_text())
    protocol = json.loads((suite / "protocol.json").read_text())
    if args.repeat not in protocol["replicates"]:
        raise ValueError("Repeat index not preregistered")
    trial = output / f"{args.project}-{args.arm}-r{args.repeat}"
    if trial.exists():
        raise ValueError("Never overwrite a trial; choose a fresh output directory")
    trial.mkdir(parents=True)
    runtime = output / "runtimes" / args.arm
    if not runtime.exists():
        overlay(runtime, args.arm, protocol)
    dump(trial / "spec.json", spec)
    dump(trial / "protocol.json", protocol)
    for source in spec["sources"]:
        target = trial / "staged_sources" / source["name"]
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(suite / "public" / args.project / source["name"], target)
        if source.get("artifact_name"):
            shutil.copyfile(
                suite / "public" / args.project / source["artifact_name"],
                target.parent / source["artifact_name"],
            )
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    env.update(PYTHONPATH=str(runtime) + os.pathsep + env.get("PYTHONPATH", ""))
    start = time.monotonic()
    worker_entry = trial / "worker_entry.py"
    shutil.copyfile(Path(__file__).resolve(), worker_entry)
    if spec["split"] in {"sealed_test", "exposed_regression"}:
        sys.path.insert(0, str(REPO))
        record_exposure(suite, args.arm, args.repeat, worker_entry, project=args.project)
    timed_out = False
    with (trial / "worker.log").open("w") as log:
        command = [
            sys.executable,
            str(worker_entry),
            "worker",
            "--trial",
            str(trial),
            "--runtime",
            str(runtime),
            "--arm",
            args.arm,
            "--repeat",
            str(args.repeat),
        ]
        process = subprocess.Popen(
            command,
            cwd=runtime,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.wait(timeout=protocol["limits"]["trial_timeout_seconds"])
        except subprocess.TimeoutExpired:
            timed_out = True
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    cleanup_owned_jobs(trial)
    if (trial / "result.json").exists():
        result = json.loads((trial / "result.json").read_text())
    else:
        partial = (
            json.loads((trial / "partial.json").read_text())
            if (trial / "partial.json").exists()
            else {}
        )
        result = {
            **partial,
            "arm": args.arm,
            "repeat": args.repeat,
            "project": args.project,
            "stages": partial.get("stages", []),
            "jobs": [],
            "infrastructure_failure": True,
            "failure": {
                "layer": "worker_infrastructure",
                "error_type": "WorkerExitedWithoutSnapshot",
            },
            "wall_seconds": time.monotonic() - start,
        }
    if timed_out:
        result.update(
            infrastructure_failure=True,
            failure={"layer": "evaluation_budget", "error_type": "TrialTimeout"},
        )
    if process.returncode and not result.get("failure"):
        result.update(
            infrastructure_failure=True,
            failure={"layer": "worker_infrastructure", "error_type": "NonzeroWorkerExit"},
        )
    receipts = read_receipts(trial / "calls.jsonl")
    if receipts:
        result["calls"] = [r for r in receipts if r["event"] == "completed"]
        result["total_tokens"] = sum(r["usage"].get("total_tokens", 0) for r in result["calls"])
        completed = {r["id"] for r in result["calls"]}
        result["unbilled_or_unknown_usage_calls"] = len(
            {r["id"] for r in receipts if r["event"] == "started"} - completed
        )
    result["score"] = score(suite, args.project, result)
    if result.get("infrastructure_failure"):
        result["score"]["machine_pass"] = False
    result["returncode"] = process.returncode
    result["split"] = spec["split"]
    result["protocol_version"] = protocol["version"]
    result["runtime_audit"] = json.loads((runtime / "evaluation_runtime.json").read_text())
    result["transport_retry_events"] = (
        (trial / "worker.log").read_text().count("call failed (attempt")
    )
    result["dataset_lock_sha256"] = sha(suite / "lock.json")
    result["protocol_sha256"] = sha(suite / "protocol.json")
    result["runner_sha256"] = sha(worker_entry)
    result["framework_ref"] = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=REPO, text=True
    ).strip()
    result["source_snapshot_ref"] = protocol.get("framework_ref")
    dump(trial / "scored.json", result)
    print(
        json.dumps(
            {"trial": trial.name, "returncode": process.returncode, "score": result["score"]},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["trial", "worker"])
    parser.add_argument("--suite", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--project", choices=["ka_lj", "aao"])
    parser.add_argument("--arm", choices=["legacy", "current", "disabled"], required=True)
    parser.add_argument("--repeat", type=int, default=0)
    parser.add_argument("--trial", type=Path)
    parser.add_argument("--runtime", type=Path)
    args = parser.parse_args()
    if args.mode == "worker":
        asyncio.run(worker(args))
    else:
        run_trial(args)
