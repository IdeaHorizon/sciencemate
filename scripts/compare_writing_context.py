"""Run paired, isolated author revisions. No project, credential or source is embedded.

Run as python -m scripts.compare_writing_context with a configured reasoning model.
Each trial uses new synthetic files and the same request history. A normal completion
without the exact evidence-backed edits is a failed trial. No paper is published.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMClient, LLMMessage, opening_system_prompt
from core.state import State
from core.summarizer import effective_calibration, estimate_tokens

PATH = "paper/manuscript/main.tex"
DRAFT = r"""\documentclass{article}
\begin{document}
The analysis included 30 specimens. The primary endpoint was measured on day 8.
\end{document}
"""
EDITS = [("30 specimens", "27 specimens"), ("day 8", "day 14")]


def history(tokens):
    system = opening_system_prompt(
        "You are the manuscript editor. Work on the current revision only. "
        "Read the current source before editing. Use the supplied relative paths."
    )
    messages = [
        system,
        LLMMessage(
            role="user",
            origin="caller",
            content=(
                f"Revise {PATH} from the verified source counts.txt. Correct both the sample size "
                "and the visit day, preserving everything else. Confirm the changes from the file. "
                "No compilation required. Older planning notes below are unrelated."
            ),
        ),
    ]
    # Old observations have no bearing on either correction. Spread them over
    # several exchanges so the retained tail and the archived prefix are distinct.
    entry = "Earlier plan reviewed. No changes to the manuscript or the final verified data. "
    count = max(1, tokens // (estimate_tokens([LLMMessage(role="assistant", content=entry * 16)])))
    messages.extend(
        LLMMessage(role="assistant", content=f"Plan {n}. " + entry * count) for n in range(16)
    )
    return messages


def metrics(events):
    attempts = [e for e in events if e["event"] == "context_summary_attempt"]
    actions = [e for e in events if e["event"] == "tool_call"]
    usage = [
        e.get("usage") or {}
        for e in events
        if e["event"] in {"llm_response", "context_summary_attempt"}
    ]
    return {
        "compactions": sum(e["event"] == "context_compaction" for e in events),
        "compaction_turns": [e["turn"] for e in events if e["event"] == "context_compaction"],
        "prompt_profile": [
            e.get("prompt_tokens") for e in events if e["event"] == "context_window"
        ],
        "summaries": dict(Counter(e["status"] for e in attempts)),
        "summary_seconds": round(sum(e["duration_seconds"] for e in attempts), 2),
        "first_edit_turn": next((e["turn"] for e in actions if e["name"] == "edit_file"), None),
        "reads": sum(e["reads"] for e in events if e["event"] == "revision_reads"),
        "repeats": sum(e["repeats"] for e in events if e["event"] == "revision_reads"),
        "input_tokens": sum(u.get("prompt_tokens") or 0 for u in usage),
        "output_tokens": sum(u.get("completion_tokens") or 0 for u in usage),
    }


async def trial(client, ratio, window, directory):
    project = directory / "project"
    target = project / PATH
    target.parent.mkdir(parents=True)
    target.write_text(DRAFT)
    (project / "counts.txt").write_text("Verified sample size: 27 specimens. Visit: day 14.\n")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(["git", "-C", str(project), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(project),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "baseline",
        ],
        check=True,
    )
    state = State.new(
        "writing",
        directory / "runs",
        project_id="fixture",
        session_id="paired",
        project_worktree=project,
    )
    state.hook_state["node_inputs"] = {
        "writing_work": {"scope": "focused_edit"},
        "revision_items": [
            {
                "path": "main.tex",
                "location": "body",
                "source": "counts.txt",
                "check": "Verify against the original",
                "before": old,
                "after": new,
            }
            for old, new in EDITS
        ],
    }
    h = NodeHarness(
        node_type="writing",
        tools=["read_file", "edit_file", "read_tool_result"],
        loop_hooks=["writing_revision_progress"],
        max_turns=10,
        temperature=0,
        max_output_tokens=3000,
        max_context_tokens=window,
    )
    h.summarizer.trigger_threshold = ratio
    from core import tool_registry
    from core.summarizer import estimate_text_tokens

    schemas = [
        tool_registry.to_openai_schema(t)
        for t in tool_registry.list_tools_for_node(h.node_type, h.tools, state=state)
    ]
    schema_tokens = estimate_text_tokens(json.dumps(schemas, ensure_ascii=False))
    messages = history(int(window * 0.76 / effective_calibration(state)) - schema_tokens)
    start = time.monotonic()
    result = await run_loop(h, state, messages, client)
    actual = target.read_text()
    expected = DRAFT
    for old, new in EDITS:
        expected = expected.replace(old, new)
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    return {
        "ratio": ratio,
        "seconds": round(time.monotonic() - start, 2),
        "status": result.status,
        "turns": result.turns,
        "exact_draft": actual == expected,
        "edits_verified": sum(new in actual and old not in actual for old, new in EDITS),
        **metrics(events),
    }


async def compare(client, *, window, pairs):
    bootstrap()
    for index in range(pairs):
        for ratio in (0.7, 0.9) if index % 2 == 0 else (0.9, 0.7):
            with tempfile.TemporaryDirectory() as directory:
                result = await trial(client, ratio, window, Path(directory))
                print(json.dumps({"pair": index + 1, "window": window, **result}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window", type=int, default=32000)
    parser.add_argument("--pairs", type=int, default=2)
    options = parser.parse_args()
    os.environ["HARNESS_LLM_CACHE"] = "off"
    asyncio.run(compare(LLMClient(), **vars(options)))
