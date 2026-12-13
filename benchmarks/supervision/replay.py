"""Replay observations through the real decision path, without re-executing a tool.

Usage: python -m benchmarks.supervision.replay prefixes.json
An optional injected client may answer the parent's guide_delegation call.
The CLI is offline and records requests for judgement, never a made-up decision.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from core import job_wait, supervision, work_progress
from core.llm import LLMMessage, LLMResponse
from core.state import State


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class _Observer:
    def __init__(self, client):
        self.client = client
        self.requests = []

    async def chat(self, messages, tools, **kwargs):
        if [t["function"]["name"] for t in tools] != ["guide_delegation"]:
            raise ValueError("Replay cannot use operational tools")
        packet = json.loads(messages[-1].content)
        self.requests.append({"source": packet["source"], "input_digest": digest(packet)})
        if self.client is None:
            return LLMResponse(content="", tool_calls=[], finish_reason="stop", usage={})
        return await self.client.chat(messages, tools=tools, **kwargs)


async def replay(case, *, through, client=None):
    """Use no future rows, even if a longer history is supplied for a paired run.

    'delivered' is an observed request body, not a copy of a successful result.
    'lines' are literal lines from a bound work stream. No free-text classifier.
    """
    history = case["history"]
    turns = [row["turn"] for row in history]
    if turns != sorted(turns):
        raise ValueError("History must be in observation order")
    rows = [row for row in history if row["turn"] <= through]
    if not rows:
        raise ValueError("No observations in the selected prefix")
    observer = _Observer(client)
    effects = []
    deferred = None
    with TemporaryDirectory() as tmp:
        parent = State.new("_orchestrator", Path(tmp), project_id="replay", session_id="trial")
        child = State.new(case["node"], Path(tmp), project_id="replay", session_id="trial",
                          parent_dispatch_id="delegation")
        child.parent_run_id = parent.run_id
        child.hook_state["node_inputs"] = case["assignment"]
        messages = [LLMMessage(role="user", origin="caller", content=case["goal"])]
        evidence = []
        with supervision.scope(parent, messages, observer), supervision.scope(child, evidence, None):
            for row in rows:
                args = row.get("arguments", {})
                name = row["tool"]
                deferred = await supervision.before_action(child, name, args)
                if deferred is not None or supervision.pending(child, blocking_only=True):
                    break
                if "result" not in row:  # A proposed operation has not happened.
                    if row is not rows[-1]:
                        raise ValueError("Only the last row may be a proposal")
                    break
                result = job_wait.explain_interruption(row["result"])
                effects.append({key: result[key] for key in (
                    "status", "state", "exit_code", "safe_to_retry", "execution_outcome"
                ) if key in result})
                if "delivered" in row:
                    evidence.append(LLMMessage(role="tool", name=name, tool_call_id=str(len(evidence)),
                                               content=json.dumps(row["delivered"], ensure_ascii=False)))
                supervision.remember_failure(child, name, args, result)
                if "lines" in row:
                    progress = work_progress.ingest(child, row["source"], row["lines"])
                    await supervision.observe_issue(child, work_progress.report(progress))
                if supervision.pending(child, blocking_only=True):
                    break  # A different direction invalidates the rest of the historical route.
        decisions = []
        if parent.transcript_path.exists():
            with parent.transcript_path.open() as stream:
                decisions = [r["answer"] for r in map(json.loads, stream)
                             if r["event"] == "delegation_decision"]
        inputs = {k: case[k] for k in ("goal", "assignment", "node")}
        return {"case": case["case"], "through": through, "observations": effects,
                "prefix_digest": digest([inputs, rows]), "requests": observer.requests,
                "decisions": decisions, "deferred": deferred is not None,
                "progress": work_progress.latest(child).get("latest")}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prefixes", type=Path)
    parser.add_argument("--through", type=int)
    args = parser.parse_args()
    for case in json.loads(args.prefixes.read_text(encoding="utf-8")):
        through = case["history"][-1]["turn"] if args.through is None else args.through
        print(json.dumps(await replay(case, through=through), ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
