"""Run a fresh, separately registered interface experiment with the frozen trial host."""

import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from . import score, trial


def menu(case, log, turn):
    from core import inquiry_flow

    remaining = 3 - len(log["probes"])
    eligible = [
        p["spec"]
        for p in log["probes"]
        if p["result"] and trial.identity(case, p["spec"]) != trial.identity(case, case["anchor"])
    ]
    eligible = list({json.dumps(s, sort_keys=True): s for s in eligible}.values())
    names = inquiry_flow.actions(
        remaining=remaining,
        ready=bool(eligible),
        checked=bool(log["plan"]),
        reviewed=bool(log["revision"]),
        consulted=bool(log["read"]),
    )
    available = []
    for tool in deepcopy(trial.tools(case)):
        fn = tool["function"]
        name = fn["name"]
        if name not in names:
            continue
        fields = fn["parameters"]["properties"]
        if name == "explore":
            fields["tests"]["maxItems"] = remaining
        if name == "freeze":
            fields["spec"] = dict(type="object", enum=eligible)
            if not log["cards"]:
                del fields["bridge"]
            else:
                fields["bridge"]["properties"]["card"]["maximum"] = len(log["cards"])
        available.append(tool)
    status = f"\nRequest {turn + 1} of 7. Use at most one tool per response. "
    if not names:
        status += "Finish with a report of your actual findings and limitations."
    elif log["plan"]:
        status += "Confirmation returned. Optional reflection or finish with your report."
    else:
        status += f"{remaining} discovery tests left. Only listed actions are available. "
        if eligible:
            status += "For freeze copy one exact spec from " + json.dumps(eligible, sort_keys=True)
    return trial.SYSTEM + status, available


class Guided(trial.Project):
    """Only change what actions the model sees and when they can be taken."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.available = set()

    def invoke(self, name, args):
        offered, self.available = self.available, set()
        if name not in offered:
            raise ValueError("not offered on this turn")
        return super().invoke(name, args)

    async def investigate(self, client):
        from core.llm import LLMMessage

        project = self

        class Interface:
            usage = client.usage

            async def chat(self, messages, **kw):
                system, schema = menu(project.case, project.log, len(self.usage))
                project.available = {t["function"]["name"] for t in schema}
                result = await client.chat(
                    [LLMMessage("system", system), *messages[1:]], tools=schema or None
                )
                public = dict(content=result.content, tool_calls=result.tool_calls)
                with (project.path / "responses.jsonl").open("a") as out:
                    print(json.dumps(public, ensure_ascii=False, allow_nan=False), file=out)
                return result

        return await super().investigate(Interface())


def manifest(data):
    base = Path(__file__).parent
    files = [
        Path(__file__),
        base.parents[1] / "core/inquiry_flow.py",
        Path(score.__file__),
        base / "GUIDED.md",
    ]
    return dict(
        base=trial.manifest(data),
        extra={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
    )


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    lock = args.report / "guided.json"
    if args.verify:
        current = manifest(args.report / "data")
        if json.loads(lock.read_text()) != current:
            raise ValueError("interface experiment fingerprint mismatch")
        print("interface protocol, implementation, scoring and inputs match")
        return
    if lock.exists() or (args.report / "real").exists():
        raise ValueError("fresh study folder required")
    if not (args.report / "data").is_dir():
        raise ValueError("missing frozen inputs")
    # Registration and host are the exact unmodified versions of the first study.
    # Install the alternative Project for this process only.
    initialize = trial.d.initialize

    def setup(home):
        initialize(home)
        trial.d.save(lock, manifest(args.report / "data"))
        os.environ.update(HARNESS_LLM_MAX_CONCURRENT="2")

    with patch.object(trial, "Project", Guided), patch.object(trial.d, "initialize", setup):
        trial.main()
    if json.loads(lock.read_text()) != manifest(args.report / "data"):
        raise ValueError("experiment changed while running")


if __name__ == "__main__":
    main()
