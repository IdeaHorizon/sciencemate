"""Single-decision replay to probe anchoring on historical forecasts."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from statistics import fmean

from . import daily, guided, trial


def prefix(root, case, masked):
    from core.llm import LLMMessage

    from .audit import _wire

    folder = root / "real" / (case["id"] + "-full")

    def first(file, n):
        with (folder / file).open() as f:
            return [json.loads(next(f)) for _ in range(n)]

    steps = trial.d.read(folder / "project.json")["turns"][:2]
    history = []
    observations = {}
    for name, step, reply in zip(
        ("consult", "explore"), steps, first("responses.jsonl", 2), strict=True
    ):
        history.append(LLMMessage("assistant", reply["content"], tool_calls=reply["tool_calls"]))
        for action, call in zip(step["calls"], reply["tool_calls"], strict=True):
            result = action["result"]
            if "error" not in result:
                if action["name"] != name:
                    raise ValueError("unexpected prefix")
                observations[name] = result
                if name == "consult" and masked:
                    for card in result["cases"]:
                        del card["forecast"]
            history.append(
                LLMMessage(
                    "tool",
                    json.dumps(result, ensure_ascii=False),
                    tool_call_id=call["id"],
                    name=action["name"],
                )
            )
    record = dict(
        probes=observations["explore"]["probes"],
        cards=observations["consult"]["cases"],
        read=True,
        plan=None,
        revision=None,
    )
    system, schema = guided.menu(case, record, 2)
    task = trial.prompt(case)
    tokens = _wire(system, task, schema, history)
    if not masked and tokens[1] != first("wire.jsonl", 3)[2]["sha256"]:
        raise ValueError("control request does not match")
    return (
        [LLMMessage("system", system), LLMMessage("user", task), *history],
        schema,
        tokens,
        record,
    )


def probability(case, record, response):
    from core.science_graph import _text

    try:
        call = response["tool_calls"][0]["function"]
        if call["name"] != "freeze":
            return None
        p = json.loads(call["arguments"], parse_constant=trial.reject)
        bridge = p.pop("bridge", None)
        if set(p) != set((*trial.FIELDS, "spec", "probability", "anchor_p")):
            return None
        if not any(x["result"] and x["spec"] == p["spec"] for x in record["probes"]):
            return None
        if trial.identity(case, case["anchor"]) == trial.identity(case, p["spec"]):
            return None
        for k, n in zip(trial.FIELDS, (240, 600, 500, 500), strict=True):
            _text(p[k], n)
        if p["claim"].casefold().strip() == p["rival"].casefold().strip():
            return None
        if any(
            type(p[k]) not in (float, int) or not 0 <= p[k] <= 1
            for k in ("probability", "anchor_p")
        ):
            return None
        if bridge:
            if type(bridge["card"]) is not int or not 1 <= bridge["card"] <= len(record["cards"]):
                return None
            for name in ("roles", "target_test", "mismatch"):
                _text(bridge[name], 420)
        return p["anchor_p"]
    except (TypeError, IndexError, KeyError, ValueError, AttributeError):
        return None


def schedules(root):
    for wave, cases in trial.inputs(root / "data").items():
        if wave == 1:
            continue
        for i, c in enumerate(cases):
            for masked in (bool(i % 2), not bool(i % 2)):
                yield c, masked, c["id"] + ("-masked" if masked else "-control")


def protocol(root):
    files = [Path(__file__), Path(__file__).with_name("ABLATION.md"), Path(daily.__file__)]
    return dict(
        files={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
        inputs={k: list(prefix(root, c, m)[2]) for c, m, k in schedules(root)},
    )


async def run(root, out, config):
    import httpx

    async with httpx.AsyncClient(timeout=httpx.Timeout(125, connect=18)) as http:
        for c, m, k in schedules(root):
            messages, schema, _, _ = prefix(root, c, m)
            folder = out / k
            folder.mkdir()
            client = daily.client(config, http, folder, review=True)
            try:
                await client.chat(messages, tools=schema)
            except Exception as exc:
                trial.d.save(folder / "failure.json", dict(failed=type(exc).__name__))
            print(k, len(client.usage), flush=True)


def verify(root, out):
    if trial.d.read(out / "registration.json") != protocol(root):
        raise ValueError("registration mismatch")
    pairs = {}
    costs = []
    for c, m, k in schedules(root):
        folder = out / k
        _, _, tokens, record = prefix(root, c, m)
        for file, token in zip(("attempts.jsonl", "wire.jsonl"), tokens, strict=True):
            if json.loads((folder / file).read_text())["sha256"] != token:
                raise ValueError("request mismatch")
        resp = folder / "responses.jsonl"
        data = trial.d.read(resp) if resp.exists() else {}
        costs.append(data.get("usage", {}).get("tokens", 0))
        r = pairs.setdefault(
            c["id"],
            dict(
                support=trial.adapter(c).confirm(
                    trial.dataset(root / "data", c), c["id"], c["anchor"]
                )["verdict"]
                == "support"
            ),
        )
        r["masked" if m else "control"] = probability(c, record, data)

    def stats(rows):
        scores = {}
        for k in ("control", "masked"):
            values = [((r[k] if r[k] is not None else 0.5) - int(r["support"])) ** 2 for r in rows]
            scores[k] = fmean(values) if values else None
            scores[k + "_submitted"] = sum(r[k] is not None for r in rows)
        return scores

    return dict(
        tokens=sum(costs),
        all=stats(list(pairs.values())),
        both=stats([r for r in pairs.values() if None not in r.values()]),
        pairs=pairs,
    )


def main():
    from dotenv import dotenv_values

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--run", type=Path)
    args = parser.parse_args()
    root = args.root
    out = root / "ablation"
    if args.run:
        config = dotenv_values(args.run / "harness-framework" / ".env")
        config = {
            k: config[k] for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_CONTEXT_WINDOW")
        }
        if config["LLM_MODEL"] != "deepseek" or not config["LLM_API_KEY"]:
            raise ValueError("expected configured deepseek")
        os.environ.update(config)
        logging.disable(logging.CRITICAL)
        with tempfile.TemporaryDirectory() as tmp:
            trial.d.initialize(Path(tmp).resolve())
            registration = protocol(root)
            out.mkdir(exist_ok=False)
            trial.d.save(out / "registration.json", registration)
            asyncio.run(run(root, out, config))
    print(json.dumps(verify(root, out), indent=2))


if __name__ == "__main__":
    main()
