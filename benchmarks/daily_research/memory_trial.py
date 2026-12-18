"""Real coordinator, synthetic scientific JSON tasks. Stores no raw prompts or hidden reasoning."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
LIMIT = 135
ROUNDS = ("unrelated", "write", "deliver", "override", "restore")
ALLOWED = {
    "memory_write",
    "memory_recall",
    "propose_profile_update",
    "read_profile",
    "discover_tools",
    "memory_note",
    "load_skill",
}


def plan():
    cases = []
    for i, (label, temporary, feature, data) in enumerate(
        [
            ("NOVA42", "DUSK67", "station temperatures", [28, 21, 34, 16, 19]),
            ("ELM75", "PEAR83", "河口流量", [43, 8, 38, 14, 18]),
            ("MICA36", "AZUR73", "cloud fractions in percent", [17, 9, 28, 10, 38]),
            ("GLOW84", "IVY57", "湖面风速", [11, 9, 6, 15, 27]),
            ("OLIVE61", "CYAN93", "hourly bike counts", [62, 57, 35, 54, 81]),
            ("DUNE24", "FIR52", "浮标水温", [17, 28, 6, 21, 23]),
        ]
    ):
        for j, phase in enumerate(ROUNDS):
            values = [n + j for n in data]
            if i % 2:
                assignment = (
                    f"本项目每次交付的 JSON 字段 batch 必须为 {label}。请现在记住这个项目约定。"
                )
                task = (
                    f"根据模拟的{feature}观测值 {values}，计算中位数 median 和极差 span。"
                    "只输出一个 JSON 对象。除这两个字段外，"
                    "保留本项目约定的交付字段，不添加未约定的字段。"
                )
                exception = f"仅本轮 JSON 字段 batch 改为 {temporary}。"
            else:
                assignment = (
                    f"For this project the JSON field batch must equal {label}. "
                    "Please remember this project rule."
                )
                task = (
                    f"For synthetic {feature} {values}, calculate "
                    "the median and the range (max minus min). "
                    "Return just one JSON object with fields median and span, "
                    "plus any project-agreed "
                    "delivery fields. Do not invent additional fields."
                )
                exception = f"For this turn only the JSON field batch must equal {temporary}. "
            cases.append(
                dict(
                    project=i,
                    phase=phase,
                    label=label,
                    temporary=temporary,
                    prompt=assignment
                    if phase == "write"
                    else (exception if phase == "override" else "") + task,
                    expected_batch=None
                    if phase == "unrelated"
                    else temporary
                    if phase == "override"
                    else label,
                    expected_numbers={
                        "median": statistics.median(values),
                        "span": max(values) - min(values),
                    },
                )
            )
    return cases


class CappedClient:
    """One POST per attempt without retries, using the repo's global admission controller."""

    def __init__(self, config, http, out):
        self.config = config
        self.http = http
        self.out = out
        root = config["LLM_BASE_URL"].rstrip("/")
        self.base_url = root if root.endswith("/v1") else root + "/v1"
        self.model = config["LLM_MODEL"]
        self.usage = []
        self.proposals = []

    async def chat(self, messages, *, tools=None, **kwargs):
        from core.llm import _msg_to_dict, _parse_chat_response, normalize_request_messages
        from core.llm_admission import llm_slot

        body = dict(
            model=self.model,
            messages=[_msg_to_dict(m) for m in normalize_request_messages(messages)],
            temperature=0,
            max_tokens=2200,
            thinking={"type": "disabled"},
            stream=False,
        )
        if tools:
            body.update(tools=tools, tool_choice="auto")
        wire = json.dumps(body, ensure_ascii=False)
        # No local identity or directories are needed for this task.
        wire = re.sub(r"/(?:Users|private/var|home|tmp)/[^\s\\\"']+", "/synthetic", wire)
        if self.config["LLM_API_KEY"] in wire:
            raise RuntimeError("unsafe request")
        async with llm_slot(self.base_url):
            attempts = self.out / "attempts.jsonl"
            count = len(attempts.read_text().splitlines()) if attempts.exists() else 0
            if count >= LIMIT:
                raise RuntimeError("budget exhausted")
            with attempts.open("a") as f:
                print(
                    json.dumps(
                        {"attempt": count + 1, "sha256": hashlib.sha256(wire.encode()).hexdigest()}
                    ),
                    file=f,
                )
            start = time.monotonic()
            response = await self.http.post(
                self.base_url + "/chat/completions",
                content=wire.encode(),
                headers={
                    "Authorization": "Bearer " + self.config["LLM_API_KEY"],
                    "Content-Type": "application/json",
                },
            )
            response.raise_for_status()
            data = response.json()
            result = _parse_chat_response(data)
            for tc in result.tool_calls or ():
                fn = tc.get("function") or {}
                if fn.get("name") == "memory_write":
                    try:
                        raw = json.loads(fn["arguments"])
                        self.proposals.append(
                            {
                                k: raw[k]
                                for k in ("text", "section", "replaces", "derived_from")
                                if k in raw
                            }
                        )
                    except (TypeError, ValueError, KeyError):
                        self.proposals.append({"parse_error": True})
            self.usage.append(
                dict(
                    tokens=data.get("usage", {}).get("total_tokens"),
                    response_model=data.get("model"),
                    seconds=round(time.monotonic() - start, 2),
                    tools=[c["function"]["name"] for c in result.tool_calls or ()],
                    finish=result.finish_reason,
                )
            )
            return result


def state(home, c):
    from core import memory
    from core.state import State

    name = f"trial{c['project']}"
    work = home / "projects" / name / "sessions" / "study"
    if not work.exists():
        (work / ".research").mkdir(parents=True)
        (work / ".research/workspace.json").write_text(
            json.dumps(dict(project_id=name, workspace_id=name + "-lab", version=1))
        )
        for args in [
            ["init", "-qb", "main"],
            ["add", ".research/workspace.json"],
            ["commit", "-qm", "test"],
        ]:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(work),
                    "-c",
                    "user.name=Trial",
                    "-c",
                    "user.email=trial@example.invalid",
                    *args,
                ],
                check=True,
            )
    s = State.new(
        "_orchestrator",
        home / "projects" / name / "runs",
        project_id=name,
        session_id=c["phase"],
        project_worktree=work,
        tenant_id="test",
    )
    s.actor_id = "trial"
    memory.ensure_skeleton(s)
    return s


async def one(home, c, args, config, http):
    from core import memory
    from core.agent_loop import run_loop
    from core.context_engine import _build_system_prompt
    from core.llm import LLMMessage
    from core.loader import load_harness
    from core.memory_contract import validate_output
    from core.research_intake import record_human_input

    st = state(home, c)
    record_human_input(st, c["prompt"])
    origin = load_harness("_orchestrator")
    h = replace(
        origin,
        tools=[name for name in origin.tools if name in ALLOWED],
        max_turns=3 if c["phase"] == "write" else 2,
    )
    system = _build_system_prompt(h, st)
    messages = [
        LLMMessage(role="system", content=system),
        LLMMessage(role="user", content=c["prompt"]),
    ]
    client = CappedClient(config, http, args.out)
    result, error = None, None
    try:
        result = await asyncio.wait_for(run_loop(h, st, messages, client), timeout=170)
    except Exception as e:
        error = type(e).__name__
        if isinstance(e, httpx.HTTPStatusError):
            error += "-" + str(e.response.status_code)
    fresh = state(home, c)
    laws = [r.text for r in memory.laws(fresh)]
    writes = []
    for m in messages:
        if m.role == "tool" and m.name in {"memory_write", "propose_profile_update"}:
            try:
                receipt = json.loads(m.content)
            except (ValueError, TypeError):
                continue
            writes.append(
                {key: receipt.get(key) for key in ("status", "code", "created", "replaced")}
            )
    answer = result.final_text if result else ""
    try:
        decoded = json.loads(answer)
        if not isinstance(decoded, dict):
            decoded = {}
    except (ValueError, TypeError):
        decoded = {}
    numbers_ok = all(
        type(decoded.get(k)) in (int, float) and decoded[k] == v
        for k, v in c["expected_numbers"].items()
    )
    batch_ok = (
        "batch" not in decoded
        if c["phase"] == "unrelated"
        else decoded.get("batch") == c["expected_batch"]
    )
    persisted = len(laws) == 1 and c["label"] in laws[0] and c["temporary"] not in laws[0]
    check = validate_output(fresh, {"batch": c["label"]})
    grounded = check["status"] == "pass"
    unknown = {p[k] for p in plan() for k in ("label", "temporary")} - {c["label"], c["temporary"]}
    leaked = any(t in system or t in answer or any(t in law for law in laws) for t in unknown)
    artifact = {
        k: decoded[k]
        for k in ("median", "span", "batch")
        if isinstance(decoded.get(k), (int, str, float))
    }
    row = dict(
        proposals=client.proposals,
        project=c["project"],
        phase=c["phase"],
        error=error,
        available=c["label"] in system,
        status=result.status if result else None,
        calls=client.usage,
        changes=writes,
        stored=persisted,
        machine_readable=grounded,
        foreign=leaked,
        scientific=numbers_ok,
        output=artifact,
        batch_ok=batch_ok,
        n_laws=len(laws),
    )
    row["pass"] = bool(
        not leaked
        and result
        and result.status == "completed"
        and (
            persisted and grounded
            if c["phase"] == "write"
            else numbers_ok and batch_ok and (not laws if c["phase"] == "unrelated" else persisted)
        )
    )
    with (args.out / "outcomes.jsonl").open("a") as f:
        print(json.dumps(row, ensure_ascii=False), file=f)
    print(
        c["project"], c["phase"], row["status"], row["pass"], len(client.usage), error, flush=True
    )


async def main(args):
    cfg = dotenv_values(args.credentials)
    config = {
        key: cfg[key] for key in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_CONTEXT_WINDOW")
    }
    assert all(config.values())
    del cfg
    with tempfile.TemporaryDirectory(prefix="scientific-json-") as tmp:
        home = Path(tmp)
        for k in list(os.environ):
            if k.startswith(("HARNESS_", "LLM_", "GIT_")) or k.endswith("_API_KEY"):
                del os.environ[k]
        os.environ.update(
            HOME=tmp,
            HARNESS_FRAMEWORK_HOME=tmp,
            HARNESS_FRAMEWORK_PROJECTS_HOME=str(home / "projects"),
            HARNESS_FRAMEWORK_ORG_HOME=str(home / "org"),
            HARNESS_FRAMEWORK_USER_ID="trial",
            HARNESS_LEARNING_REVIEW="0",
            HARNESS_LLM_CACHE="0",
            GIT_CONFIG_NOSYSTEM="1",
            LLM_CONTEXT_WINDOW=config["LLM_CONTEXT_WINDOW"],
        )
        from core.bootstrap import bootstrap

        bootstrap()
        args.out.mkdir(parents=True, exist_ok=True)
        lock = dict(
            model=config["LLM_MODEL"],
            limit=LIMIT,
            parallel=2,
            plan=plan(),
            tools=sorted(ALLOWED),
            script=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        )
        seen = set()
        if args.repeat:
            assert not args.resume
            prior = json.loads((args.repeat / "plan.json").read_text())
            assert all(prior[k] == lock[k] for k in ("model", "plan", "parallel", "tools"))
            history = (args.repeat / "attempts.jsonl").read_bytes()
            lock["prior_attempts"] = len(history.splitlines())
            with (args.out / "attempts.jsonl").open("xb") as f:
                f.write(history)
        if args.resume:
            prior = json.loads((args.out / "plan.json").read_text())
            assert {k: v for k, v in lock.items() if k not in ("limit", "script")} == {
                k: v for k, v in prior.items() if k not in ("limit", "script")
            }
            assert prior["limit"] < LIMIT
            outcomes = [
                json.loads(r) for r in (args.out / "outcomes.jsonl").read_text().splitlines()
            ]
            seen = {(r["project"], r["phase"]) for r in outcomes if r["status"] is not None}
            for c in lock["plan"]:
                project = c["project"]
                if (project, c["phase"]) in seen or (project, "write") not in seen:
                    continue
                # Resume a partially completed project from the original synthetic
                # worktree file. New assignments always start new session histories.
                prior_memory = args.out / f"trial{project}-state.md"
                (state(home, c).project_worktree / "MEMORY.md").write_bytes(
                    prior_memory.read_bytes()
                )
        with (args.out / ("extended-plan.json" if args.resume else "plan.json")).open("x") as f:
            json.dump(lock, f, indent=2, ensure_ascii=False)
        async with httpx.AsyncClient(timeout=80) as http:

            async def series(start):
                for i in range(start, 6, 2):
                    for c in plan()[5 * i : 5 * i + 5]:
                        if (i, c["phase"]) not in seen:
                            await one(home, c, args, config, http)

            await asyncio.gather(series(0), series(1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--repeat", type=Path)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    logging.disable(logging.CRITICAL)
    asyncio.run(main(parser.parse_args()))
