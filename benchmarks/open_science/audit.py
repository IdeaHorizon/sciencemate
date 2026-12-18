"""Offline audit of the three-wave study, independent of the scoring calculations.

The original arm did not retain assistant text on calls, their provider IDs,
original workspace paths, SQLite write times, or signed provider responses. Rebuild
all retained action prefixes. Check both exact request
hashes wherever the complete prompt is reconstructible. Never instantiate a client.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from core import inquiry, science_curator
from core.research_learning import digest, encode
from core.science_graph import _item, _text, words

from . import score, trial

# Current protocol after the link clarification. Audit the original study with
# its pinned code at 19a4234d8, including the original reviewer prompt.
_REGISTRATION = "c7d1f4331b31485af28440eecc83da9c4243717bd7e73b3a4a63b05f29a56438"
_GUIDED = "0c06e988dace3a6f27c579e58f9a8c1d367cabd83dfd1b51e898b309efe7c550"
_POST = {"common_finding", "review", "review_usage", "proposals"}
_HASH = re.compile("[0-9a-f]{64}")


class _Mismatch(ValueError):
    pass


def _check(ok, label):
    if not ok:
        raise _Mismatch("open-science audit failed: " + label)


def _same(a, b, label):
    # Distinguish bool/int and float/int. The host hashed JSON representations.
    _check(encode(a) == encode(b), label)


def _loads(raw):
    return json.loads(raw, parse_constant=trial.reject, object_pairs_hook=score._unique)


def _read(path):
    _check(path.is_file() and not path.is_symlink(), "missing/redirected " + path.name)
    return _loads(path.read_bytes())


def _attempts(folder, expected, *, transport=False):
    def lines(name):
        path = folder / name
        if not path.exists():
            return []
        _check(path.is_file() and not path.is_symlink(), "invalid wire log")
        return [_loads(row) for row in path.read_bytes().splitlines()]

    before = lines("attempts.jsonl")
    wire = lines("wire.jsonl")
    _check(expected <= len(before) <= expected + int(transport), "missing or extra attempt")
    _check(len(before) == len(wire), "attempt/wire count")
    for i, (a, b) in enumerate(zip(before, wire, strict=True), 1):
        _same(set(a) == {"sha256", "attempt"} and set(b) == {"sha256"}, True, "wire fields")
        _same(a["attempt"], i, "attempt sequence")
        _check(
            _HASH.fullmatch(a["sha256"])
            and _HASH.fullmatch(b["sha256"])
            and a["sha256"] != b["sha256"],
            "wire hash",
        )
    return before, wire


def _wire(system, user, tools=None, history=()):
    from core.llm import LLMMessage, _msg_to_dict, normalize_request_messages

    messages = [LLMMessage("system", system), LLMMessage("user", user), *history]
    body = dict(
        model="deepseek",
        messages=[_msg_to_dict(m) for m in normalize_request_messages(messages)],
        temperature=0,
        max_tokens=2200,
        thinking={"type": "disabled"},
        stream=False,
    )
    if tools:
        body.update(tools=tools, tool_choice="auto")
    text = json.dumps(body, ensure_ascii=False)
    text = re.sub(r"/(?:Users|private/var|home|tmp)/[^\s\\\"']+", "/synthetic", text)
    final = json.loads(text)
    final.update(chat_template_kwargs=dict(enable_thinking=False, thinking=False), max_tokens=4500)
    return tuple(
        hashlib.sha256(raw.encode()).hexdigest()
        for raw in (text, json.dumps(final, ensure_ascii=False, allow_nan=False))
    )


def _first(logs, expected):
    before, wire = logs
    if before:
        _same([before[0]["sha256"], wire[0]["sha256"]], expected, "first request commitments")


def _usage(row, names):
    _check(set(row) == {"tokens", "seconds", "response_model", "tools", "finish"}, "usage fields")
    _same(row["tools"], names, "receipt tool sequence")
    _check(type(row["seconds"]) in (int, float) and row["seconds"] >= 0, "latency")
    _check(type(row["tokens"]) is int and row["tokens"] > 0, "token count")
    _check(
        re.fullmatch(r"deepseek-v4\.1-flash-1214-rank\d+", row["response_model"]), "response model"
    )
    _check(row["finish"] in ("tool_calls", "stop", "length"), "stop code")
    return row["tokens"]


def _before_finish(row):
    return dict({k: v for k, v in row.items() if k not in _POST}, anchor=None)


def _lock(row, i, j):
    # The current call itself was appended, but its result and its turn's later
    # calls did not exist at the time of locking.
    t = row["turns"][i]
    call = t["calls"][j]
    prefix = row["turns"][:i] + [
        dict(t, calls=t["calls"][:j] + [dict(name=call["name"], args=call["args"])])
    ]
    return dict(
        plan=row["plan"],
        trial=row["registration"]["digest"],
        anchor=row["anchor_registration"]["digest"],
        bridge=row["bridge"],
        turns=trial.d.fingerprint(prefix),
        probes=trial.d.fingerprint(row["probes"]),
    )


def _node(row, origin, doc, *, private=None):
    # IDs include opaque ephemeral workspace identities. Verify the actual body
    # hash under that ID, including private commitment fields, never just the ID.
    ident = row["id"]
    _check(_HASH.fullmatch(ident), "object id")
    body = dict(doc, id=ident, origin=origin)
    checksum = digest([dict(body, _private=private or {}), 1, False])
    expected = dict(body, revision=1, local=True, digest=checksum)
    if origin == "curator":
        expected["status"] = {
            "problem": "open",
            "model": "hypothesis",
            "claim": "hypothesis",
            "concept": "definition",
            "method": "unverified_method",
        }[body["kind"]]
    else:
        expected.update(changed=True, status=inquiry._ORIGINS[origin])
    _same(row, expected, "altered " + origin + " node")
    return expected


def _grantable(case, wave, arm, previous):
    result = []
    for r in previous:
        if not (
            r["arm"] == "full"
            and r["wave"] < wave
            and r["lineage"] != case["lineage"]
            and arm != "cold"
            and (arm != "early" or r["wave"] == 1)
            and (arm != "cross" or r["domain"] != case["domain"])
        ):
            continue
        if r["plan"] is not None:
            result.extend([(r, r["common_finding"], []), (r, r["finding"], r["proposals"])])
    return result


def _card(node, proposals):
    idea = None
    if proposals:
        a = min(proposals, key=lambda x: ({"method": 0, "model": 1}.get(x["kind"], 2), x["id"]))
        idea = {
            k: a[k] for k in ("id", "digest", "title", "statement", "test", "falsifier") if k in a
        }
    p, v = node["forecast"], node["verdict"]
    error = None if v == "unresolved" else (p - float(v == "support")) ** 2
    return dict(
        id=node["id"],
        digest=node["digest"],
        contract=node["contract"],
        local=False,
        verdict=v,
        summary=node["statement"],
        forecast=p,
        error=error,
        limit=node["limitations"],
        proposal=idea,
    )


def _consult(cards, library, query):
    if not isinstance(query, str) or len(query) > 512:
        raise ValueError("invalid discovery query")
    terms = words(query)
    # SELECT sorts by descending creation time. Across waves, and within
    # each project (the anchor always follows the open case), this order is
    # known. Exact inter-project ties within one phase of a wave are opaque.
    order = {c["id"]: -i for i, c in enumerate(cards)}
    picked = {}
    for src, n, ideas in library:
        c = _card(n, ideas)
        relevant = len(terms & words(encode([c["contract"], c["summary"], c["proposal"]])))
        rank = (
            relevant,
            c["error"] is not None and c["error"] >= 0.25,
            c["verdict"] == "refute",
            c["proposal"] is not None,
            src["wave"],
            n["id"] == src["common_finding"]["id"],
            order.get(n["id"], -100),
        )
        key = src["domain"], src["lineage"]
        if key not in picked or rank > picked[key][0]:
            picked[key] = rank, c
    first, second, domains = [], [], set()
    for _, c in sorted(picked.values(), key=lambda item: item[0], reverse=True):
        domain = c["contract"]["domain"]
        (second if domain in domains else first).append(c)
        domains.add(domain)
    expected = (first + second)[:6]
    _same(cards, expected, "unauthorized or misranked cards")
    return dict(
        use="Proposals and mappings are hypotheses. "
        "Verify local fit, mismatches and a new target test. No cross-domain voting.",
        remaining=max(0, len(picked) - 6),
        cases=[
            dict(
                card=i,
                **{k: r[k] for k in ("contract", "summary", "verdict", "forecast", "limit")},
                critique={k: v for k, v in r["proposal"].items() if k not in ("id", "digest")}
                if r["proposal"]
                else None,
            )
            for i, r in enumerate(cards, 1)
        ],
    )


def _verified_case(data, case, spec):
    return trial.adapter(case).confirm(trial.dataset(data, case), case["id"], spec)


def _registered(row, case, plan, bridge, anchor=False):
    spec = case["anchor"] if anchor else plan["spec"]
    c = inquiry._contract(**trial.protocol(case), spec=spec)
    if anchor:
        doc = inquiry._node(
            "model",
            "Common support forecast",
            "The registered anchor will receive support.",
            c,
            rival="The support criterion will not be met.",
            falsifier="Independent check does not support the anchor.",
            probability=plan["anchor_p"],
        )
    else:
        doc = inquiry._node(
            "model",
            _text(plan["question"], 240),
            _text(plan["claim"], 600),
            c,
            rival=_text(plan["rival"], 500),
            falsifier=_text(plan["falsifier"], 500),
            probability=plan["probability"],
        )
        if doc["statement"].casefold() == doc["rival"].casefold():
            raise ValueError("a distinct rival is required")
        if bridge:
            number = bridge["card"]
            if type(number) is not int or not 1 <= number <= len(row["cards"]):
                raise ValueError("cite an available card number")
            card = row["cards"][number - 1]
            doc["bridge"] = {k: _text(bridge[k], 420) for k in ("roles", "mismatch", "target_test")}
            doc["bridge"]["from_domain"] = card["contract"]["domain"]
            _check(row.get("registration", {}).get("links"), "unlogged bridge")
            access = row["registration"]["links"][0]["grant"]
            _check(_HASH.fullmatch(access), "missing grant token")
            doc["links"] = [
                dict(target=card["id"], pinned=card["digest"], grant=access, relation="uses")
            ]
    _check("registration" in row, "unlogged registration")
    return _node(row["anchor_registration" if anchor else "registration"], "inquiry", doc)


def _finding(row, case, reg, actual, field):
    c = reg["contract"]
    obs = inquiry._verdict(
        {k: actual[k] for k in ("verdict", "method", "summary", "witness") if k in actual},
        c["mode"],
    )
    doc = inquiry._node(
        "evidence",
        f"{c['domain']} / {c['mode']}",
        obs["summary"],
        c,
        source=actual["source"],
        lineage=case["lineage"],
        forecast=reg["probability"],
        verdict=obs["verdict"],
        method=obs["method"],
        witness=obs["witness"],
        limitations=inquiry.LIMITS[c["mode"]],
    )
    return _node(
        row[field],
        "finding",
        doc,
        private=dict(
            registration=reg["id"],
            commitment=reg["digest"],
            project=digest(["daily", row["id"] + "-" + row["arm"]]),
        ),
    )


def _assessment(checked):
    # Population is the current case ID. A transferred historical result may
    # inspire an analogy but cannot contribute to this survey.
    c, v = checked["contract"], checked["verdict"]
    code = dict(
        support="bounded_support",
        unresolved="unresolved",
        refute="counterexample" if c["mode"] == "finite" else "counterevidence",
    )[v]
    counts = {k: int(v == k) for k in ("support", "refute", "unresolved")}
    refs = [[checked["id"], checked["digest"], None, v]]
    return dict(
        status=code,
        independent=1,
        **counts,
        disputed=0,
        mixed=0,
        digest=digest([c, refs]),
        examples=[checked["id"]],
        omitted=0,
        limit=inquiry.LIMITS[c["mode"]],
    )


class _Trace:
    """Execute recorded tool calls from an empty history using pure checks."""

    def __init__(self, data, row, case, library):
        self.data, self.row, self.case, self.library = data, row, case, library
        self.probes = []
        self.read = False
        self.plan = self.revision = self.bridge = None
        self.at_probe = None
        self.when = None

    def invoke(self, name, args, pos):
        row, case = self.row, self.case
        if name == "consult" and not self.read and not self.plan:
            if set(args) != {"query"}:
                raise ValueError("query required")
            result = _consult(row["cards"], self.library, args["query"])
            self.read = True
            self.at_probe = len(self.probes)
            return result
        if name == "explore" and not self.plan:
            tests = args.get("tests")
            if not isinstance(tests, list) or not 1 <= len(tests) <= 3 - len(self.probes):
                raise ValueError("up to three tests total")
            output = []
            for spec in tests:
                try:
                    result = trial.adapter(case).probe(
                        trial.dataset(self.data, case), case["id"], spec
                    )
                except (ValueError, KeyError, TypeError):
                    result = None
                output.append(dict(spec=spec, result=result))
            self.probes.extend(output)
            return dict(
                probes=output, remaining=3 - len(self.probes), note="null means invalid test"
            )
        if name == "freeze" and not self.plan:
            plan = dict(args)
            link = plan.pop("bridge", None)
            if set(plan) != set((*trial.FIELDS, "spec", "probability", "anchor_p")):
                raise ValueError(
                    "include the test, question, claim, rival, falsifier and both probabilities"
                )
            if not all(score._probability(plan[k]) for k in ("probability", "anchor_p")):
                raise ValueError("invalid probability")
            if not any(
                p["spec"] == plan["spec"] and p["result"] for p in self.probes
            ) or trial.identity(case, plan["spec"]) == trial.identity(case, case["anchor"]):
                raise ValueError("select an explored test distinct from the common anchor")
            if link and not self.read:
                # Missing card must remain a rejected action.
                link["card"]
                raise ValueError("cite an available card number")
            reg = _registered(row, case, plan, link)
            _registered(row, case, plan, None, anchor=True)
            self.plan = plan
            self.when = pos
            self.bridge = reg.get("bridge")
            _same(row["plan"], plan, "frozen plan")
            _same(row["bridge"], self.bridge, "bridge")
            _same(self.locked, _lock(row, *pos), "freeze prefix")
            result = _verified_case(self.data, case, plan["spec"])
            _same(row["open"], result, "independent open result")
            finding = _finding(row, case, reg, result, "finding")
            _same(row["assessment"], _assessment(finding), "independent assessment")
            return dict(frozen=True, confirmation=result, scope=finding["limitations"])
        if name == "reflect" and self.plan and not self.revision:
            if set(args) != {"stance", "reason", "boundary", "next_test"}:
                raise ValueError("give stance, reason, boundary and next_test")
            if args["stance"] not in ("retain", "narrow", "withdraw", "defer"):
                raise ValueError("invalid stance")
            reg = row["registration"]
            doc = inquiry._node(
                "problem",
                reg["title"],
                _text(args["reason"], 650),
                reg["contract"],
                stance=args["stance"],
                test=_text(args["next_test"], 480),
                limitations=_text(args["boundary"], 480),
                assessment=row["assessment"],
            )
            doc["links"] = [
                dict(relation="requires", target=n["id"], pinned=n["digest"])
                for n in (reg, row["finding"])
            ]
            _check("reflection" in row, "unlogged reflection")
            node = _node(row["reflection"], "reflection", doc)
            self.revision = args
            return dict(stored=True, revision=1, status=node["status"])
        raise ValueError("action not available in this phase")

    def _guided_request(self, logs, i, history):
        from .guided import menu

        log = dict(
            read=self.read,
            probes=self.probes,
            plan=self.plan,
            cards=self.row["cards"] if self.read else [],
            revision=self.revision,
        )
        system, schema = menu(self.case, log, i)
        before, wire = logs
        _same(
            [before[i]["sha256"], wire[i]["sha256"]],
            _wire(system, trial.prompt(self.case), schema, history),
            "guided request prefix",
        )
        return {t["function"]["name"] for t in schema}

    def check(self, path, guided=False):
        row = self.row
        locked = path / "lock.json"
        self.locked = _read(locked) if row["plan"] else None
        if not row["plan"]:
            _check(not locked.exists() and not locked.is_symlink(), "orphan commitment")
        turns = row["turns"]
        _check(isinstance(turns, list) and len(turns) <= 7, "turn budget")
        requests = _attempts(path, len(turns), transport=row["stop"] == "transport")
        history = []
        sidecar = path / "responses.jsonl"
        if guided:
            from core.llm import LLMMessage

            _check(not sidecar.is_symlink() and (not turns or sidecar.is_file()), "response file")
            responses = (
                [_loads(line) for line in sidecar.read_bytes().splitlines()]
                if sidecar.is_file()
                else []
            )
            _check(len(responses) == len(turns), "guided responses")
        else:
            _check(not sidecar.exists(), "use --guided for archived responses")
            _first(requests, _wire(trial.SYSTEM, trial.prompt(self.case), trial.tools(self.case)))
        tokens = 0
        for i, turn in enumerate(turns):
            _check(set(turn) == {"receipt", "calls"}, "turn fields")
            calls = turn["calls"]
            _check(isinstance(calls, list), "tool call list")
            if guided:
                offered = self._guided_request(requests, i, history)
                answer = responses[i]
                _check(
                    set(answer) == {"content", "tool_calls"}
                    and (answer["content"] is None or isinstance(answer["content"], str))
                    and (answer["tool_calls"] is None or isinstance(answer["tool_calls"], list)),
                    "guided response shape",
                )
                events = answer["tool_calls"] or []
                _same(
                    [[c["function"]["name"], c["function"]["arguments"]] for c in events],
                    [[a["name"], a["args"]] for a in calls],
                    "guided response tools",
                )
                _check(
                    all(isinstance(c["id"], str) and c["id"] for c in events)
                    and len({c["id"] for c in events}) == len(events),
                    "tool IDs",
                )
                if events:
                    history.append(LLMMessage("assistant", answer["content"], tool_calls=events))
                else:
                    final = (
                        answer["content"]
                        if answer["content"] and turn["receipt"]["finish"] == "stop"
                        else None
                    )
                    _same(row["final"], final, "guided answer")
                    _same(row["stop"], "answer" if final else "incomplete", "guided stop")
            if not calls:
                _check(
                    i == len(turns) - 1 and row["stop"] in ("answer", "incomplete"),
                    "continued after final",
                )
            tokens += _usage(turn["receipt"], [x["name"] for x in calls])
            for j, action in enumerate(calls):
                _check(
                    set(action) == {"name", "args", "result"}
                    and isinstance(action["name"], str)
                    and isinstance(action["args"], str),
                    "tool call shape",
                )
                try:
                    args = _loads(action["args"])
                    if not isinstance(args, dict):
                        raise ValueError("object required")
                    if guided:
                        eligible, offered = offered, set()
                        if action["name"] not in eligible:
                            raise ValueError("not offered on this turn")
                    expected = self.invoke(action["name"], args, (i, j))
                except _Mismatch:
                    raise
                except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
                    if self.when == (i, j):
                        raise _Mismatch("cannot reproduce locked confirmation") from exc
                    expected = dict(
                        error=str(exc)[:175] if type(exc) is ValueError else "invalid input"
                    )
                _same(action["result"], expected, "tool result")
                if guided:
                    history.append(
                        LLMMessage(
                            "tool",
                            json.dumps(action["result"], ensure_ascii=False),
                            tool_call_id=events[j]["id"],
                            name=action["name"],
                        )
                    )
        if guided and len(requests[0]) > len(turns):
            self._guided_request(requests, len(turns), history)
        _same(row["tokens"], tokens, "total usage")
        if row["stop"] == "transport":
            _check(
                len(turns) < 7 and isinstance(row["failure"], str) and row["failure"],
                "transport failure",
            )
        elif row["stop"] == "budget":
            _check(len(turns) == 7 and turns[-1]["calls"], "unspent budget")
        else:
            _check(
                turns and not turns[-1]["calls"] and row["stop"] in ("answer", "incomplete"),
                "final turn",
            )
        if row["stop"] == "answer":
            _check(turns[-1]["receipt"]["finish"] == "stop" and row["final"], "final answer")
        else:
            _check(row["final"] is None, "answer without stop")
        _same(row["probes"], self.probes, "probes")
        _same(row["read"], self.read, "consultation")
        _same(row.get("at_probe"), self.at_probe, "consultation time")
        _same(row["revision"], self.revision, "reflection")
        _same(row["plan"], self.plan, "missing commitment")
        _same(row["bridge"], self.bridge, "bridge without plan")
        if not self.read:
            _same(row["cards"], [], "cards without consultation")
        return len(requests[0])


def _review_source(finding):
    node = {
        k: finding[k]
        for k in (
            "kind",
            "title",
            "statement",
            "status",
            "conditions",
            "limitations",
            "contract",
            "verdict",
            "method",
        )
        if finding.get(k)
    }
    node["review_focus"] = (
        "Propose a portable research method or failure mechanism and a cheap "
        "discriminating test. State where the analogy can break. No claim of validation."
    )
    return encode([encode(dict(source=node, neighbors=[]))])


def _derive(answer, finding):
    text = (answer or "").strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3]
    content = _loads(text)
    if content == {"action": "none"}:
        return []
    if (
        not isinstance(content, dict)
        or set(content) != {"action", "items"}
        or content["action"] != "derive"
    ):
        raise ValueError("invalid review action")
    items = science_curator._proposals(content["items"], {}, finding["statement"])
    docs = []
    for item in items:
        doc = _item(item)
        doc["conditions"] = finding["conditions"]
        doc["links"] = [dict(relation="requires", target=finding["id"], pinned=finding["digest"])]
        docs.append(doc)
    return docs


def _review(folder, row):
    review = row["review"]
    receipt = folder / "review.json"
    got = receipt.exists()
    attempts = _attempts(folder, int(got), transport=not got)
    source = _review_source(row["finding"])
    _first(attempts, _wire(science_curator.PROMPT, source))
    tokens = None
    proposals = []
    if got:
        saved = _read(receipt)
        _check(set(saved) == {"usage", "answer"}, "review log shape")
        _same(saved["usage"], row["review_usage"], "review usage")
        (usage,) = saved["usage"]
        tokens = _usage(usage, [])
        try:
            proposals = _derive(saved["answer"], row["finding"])
        except json.JSONDecodeError:
            short = usage["finish"] == "length"
            status = "ready" if short else "blocked"
            result = {"reason": "output_truncated" if short else "invalid_json"}
        except (ValueError, KeyError, PermissionError) as exc:
            status, result = "blocked", {"reason": type(exc).__name__}
        else:
            result = {"action": "none"}
            status = "unchanged"
            if proposals:
                nodes = []
                # The graph returns the newest proposal first, opposite the response.
                for obj, doc in zip(reversed(row["proposals"]), proposals, strict=True):
                    node = _node(obj, "curator", doc, private=dict(neighbors={}))
                    nodes.append({k: node[k] for k in ("id", "digest", "kind")})
                result = dict(action="derive", derived=nodes)
                status = "curated"
    else:
        from core.learning_review import _MAX_INPUT

        _same(row["review_usage"], [], "review usage without answer")
        if not attempts[0]:
            _check(len(source.encode()) > _MAX_INPUT, "missing curator request")
            status, result, tokens = "blocked", dict(reason="source_unavailable_or_oversize"), 0
        else:
            _check(
                review["reason"] and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", review["reason"]),
                "invalid curator failure",
            )
            status = (
                "blocked"
                if review["reason"] in ("ValueError", "KeyError", "PermissionError")
                else "ready"
            )
            result = dict(reason=review["reason"])
    _check(len(row["proposals"]) == len(proposals), "unattributed curator output")
    _check(
        _HASH.fullmatch(review["job_id"]) and re.fullmatch(r"\d+-[0-9a-f]{6}", review["run_id"]),
        "curator identity",
    )
    expected = dict(
        node_type="_curator",
        project_id=folder.parent.name,
        mode="science",
        job_id=review["job_id"],
        run_id=review["run_id"],
        tenant_id="daily",
        session_id="main",
        attempt=1,
        status=status,
        tokens=tokens,
        reviewed=int(status in ("curated", "unchanged")),
        derived=len(proposals),
        result_digest=digest(result),
        reason=result.get("reason"),
    )
    _same(review, expected, "curator attestation")
    return len(attempts[0])


def _project(data, path, row, case, wave, arm, previous, guided=False):
    _check(path.is_dir() and not path.is_symlink(), "missing or redirected project")
    _same(_read(path / "project.json"), row, "results/project divergence")
    _same(
        {k: row[k] for k in ("id", "domain", "lineage", "wave", "arm")},
        dict(id=case["id"], domain=case["domain"], lineage=case["lineage"], wave=wave, arm=arm),
        "project scope",
    )
    fields = set(
        "id domain lineage wave arm plan open anchor revision bridge probes read "
        "grants cards turns tokens final stop".split()
    )
    training = arm == "full" and wave < 3 and row["plan"] is not None
    if row["plan"] is not None:
        fields.update(
            ("registration", "anchor_registration", "finding", "assessment", "common_finding")
        )
    if row["revision"] is not None:
        fields.add("reflection")
    if row["read"]:
        fields.add("at_probe")
    if row["stop"] == "transport":
        fields.add("failure")
    if training:
        fields.update(("review_usage", "review", "proposals"))
    _check(set(row) == fields, "missing/extra log fields")
    library = _grantable(case, wave, arm, previous)
    expected = [
        dict(project=src["id"], id=n["id"], digest=n["digest"], reviews=[a["id"] for a in ideas])
        for src, n, ideas in library
    ]
    _same(row["grants"], expected, "grant policy")
    requests = _Trace(data, row, case, library).check(path, guided)
    actual = _verified_case(data, case, case["anchor"])
    _same(row["anchor"], actual, "common confirmation")
    if row["plan"] is not None:
        _finding(row, case, row["anchor_registration"], actual, "common_finding")
    review = path / "review"
    _check(review.is_dir() and not review.is_symlink(), "review path")
    if not training:
        _check(not list(review.iterdir()), "unexpected review in evaluation arm")
    inquiries = _review(review, row) if training else 0
    return Counter(
        projects=1,
        probes=len(row["probes"]),
        locks=int(bool(row["plan"])),
        confirmations=1 + int(bool(row["plan"])),
        reviews=inquiries,
        grants=len(library),
        cards=len(row["cards"]),
        bridges=int(bool(row["bridge"])),
        requests=requests,
        requests_reconstructed=(requests if guided else int(requests > 0)) + inquiries,
    )


def _distinct(rows):
    ids = set()
    for row in rows:
        for field in (
            "registration",
            "anchor_registration",
            "reflection",
            "finding",
            "common_finding",
        ):
            if field in row:
                ident = row[field]["id"]
                _check(ident not in ids, "reused object ID")
                ids.add(ident)
        for node in row.get("proposals", []):
            _check(node["id"] not in ids, "reused proposal ID")
            ids.add(node["id"])
        if row["bridge"] is not None:
            (link,) = row["registration"]["links"]
            _check(link["grant"] not in ids, "reused grant token")
            ids.add(link["grant"])
        if "review" in row:
            for key in ("job_id", "run_id"):
                ident = row["review"][key]
                _check(ident not in ids, "reused review")
                ids.add(ident)


def _audit(data, out, guided):
    if guided:
        from .guided import manifest as interface_manifest

        sidecar = out.parent / "guided.json"
        _same(_read(sidecar), interface_manifest(data), "guided registration")
        _check(hashlib.sha256(sidecar.read_bytes()).hexdigest() == _GUIDED, "guided pin")
    reg = out / "registration.json"
    registered = _read(reg)
    _check(hashlib.sha256(reg.read_bytes()).hexdigest() == _REGISTRATION, "registration pin")
    _same(registered, trial.manifest(data), "registration fingerprints")
    cases = trial.inputs(data)
    rows = _read(out / "results.json")
    score._blocks(rows)
    _distinct(rows)
    _check(
        {p.name for p in out.iterdir() if p.is_dir()} == {r["id"] + "-" + r["arm"] for r in rows},
        "unexpected project folder",
    )
    _check(
        {p.name for p in out.glob("wave*.lock")} == {"wave1.lock", "wave2.lock", "wave3.lock"},
        "wave files",
    )
    prior = []
    total = Counter()
    for wave, arms in trial.ARMS.items():
        batch = [r for r in rows if r["wave"] == wave]
        _same(
            _read(out / f"wave{wave}.lock"),
            [trial.d.fingerprint(_before_finish(r)) for r in batch],
            "pre-finish wave lock",
        )
        for (case, arm), row in zip(
            ((c, a) for c in cases[wave] for a in arms), batch, strict=True
        ):
            label = case["id"] + "-" + arm
            try:
                total.update(_project(data, out / label, row, case, wave, arm, prior, guided))
            except _Mismatch as exc:
                raise _Mismatch(label + " " + str(exc)) from exc
        prior.extend(batch)
    _check(total["requests"] + total["reviews"] <= 348, "total budget")
    # A detached digest can be anchored by the caller. It cannot by itself
    # authenticate an archive supplied by an untrusted party.
    names = {
        "registration.json",
        "results.json",
        "attempts.jsonl",
        "wire.jsonl",
        "project.json",
        "lock.json",
        "review.json",
        "responses.jsonl",
    }
    manifest = {
        str(f.relative_to(out)): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in sorted(out.rglob("*"))
        if f.name in names or f.suffix == ".lock"
    }
    return dict(
        status="consistent",
        registration=_REGISTRATION,
        guided_registration=_GUIDED if guided else None,
        guided=guided,
        files=len(manifest),
        archive_digest=digest(manifest),
        counts=dict(total),
        limitations=[
            "No independent timestamp, provider signature or proof of the original permissions.",
            "The final provider answer has no following request to bind it."
            if guided
            else "Later requests omit provider tool IDs and assistant text from the archive. "
            "Checked attempt pairs and logged tool prefixes, not later raw request bytes.",
            "Recomputed node digests under archived workspace-bound IDs. Grant time nonces "
            "and proposals tied across projects in the same phase cannot be reconstructed.",
        ],
    )


def audit(data: Path, out: Path, guided: bool = False) -> dict:
    """Read only. Reject the entire submission if any retained dependency fails."""
    try:
        return _audit(Path(data), Path(out), guided)
    except _Mismatch:
        raise
    except (TypeError, ValueError, KeyError, IndexError, AttributeError, OSError) as exc:
        raise ValueError("invalid open-science archive: " + str(exc)) from exc


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--guided", action="store_true")
    opts = parser.parse_args()
    print(json.dumps(audit(opts.root / "data", opts.root / "real", opts.guided), indent=2))
