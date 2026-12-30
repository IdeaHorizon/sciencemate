"""Per-turn study identities. A mention resolves a name, never a permission."""

import re

from app.services.harness_imports import harness_module
from app.services.research_permissions import ScopeError, _labels

_ORDINAL = re.compile(
    r"第\s*([一二三四五六七八九十两]|\d{1,3})\s*(?:个|项|份)(?=研究|项目|工作区|那项|的|中|里|呢|[，。,\s?？]|$)"
    r"|前者|后者|\b(?:first|second|third|former|latter)\s*(?:study|project|one)\b|\b(?:former|latter)\b",
    re.I,
)
_SINGULAR = re.compile(
    r"(?:刚才|上次|上述|上面|刚查过)(?:看过|查过|提到|查阅)?的?那(?:个|项|份)"
    r"|那项研究|它的|该研究|that study|its protocol",
    re.I,
)
_NUMBERS = dict(zip("一二三四五六七八九十", range(1, 11), strict=True))
_NUMBERS.update(
    {"两": 2, "first": 1, "second": 2, "third": 3, "前者": 1, "former": 1, "后者": 2, "latter": 2}
)


def resolve_mention(text, previous, candidates):
    """Never renumber an earlier comparison when a study is removed."""
    available = {c["id"] for c in candidates}
    group = previous.get("order", [])
    matches = [
        m
        for m in _ORDINAL.finditer(text)
        if not re.search(
            r"新建|另开|创建|start a new|create a", text[max(0, m.start() - 12) : m.start()], re.I
        )
    ]
    if len(matches) == 1 and group:
        match = matches[0]
        value = (match[1] or match[0]).lower().split()[0]
        if value in {"前者", "后者", "former", "latter"} and len(group) != 2:
            return None, True
        n = int(value) if value.isdecimal() else _NUMBERS.get(value, 0)
        key = group[n - 1] if 1 <= n <= len(group) else None
        return key, key not in available
    if not matches and previous and (term := _SINGULAR.search(text)):
        # "Switch to Q38 and write in that study" has a local antecedent.
        # A past lookup must never override an explicit subject in this turn.
        if not re.match(r"刚才|上次|上述|上面|刚查过", term[0]):
            prefix = text[: term.start()]
            if re.search(
                r"当前|本研究|切换|切到|回到|新建|创建|current|switch|create|return to",
                prefix,
                re.I,
            ) or any(
                re.search(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])", prefix, re.I)
                for candidate in candidates
                for code in _labels(candidate)
            ):
                return None, False
        key = previous.get("last")
        return key, key not in available
    return None, False


def direction_update(choice, message):
    """Keep the exact human clause, not a generated restatement."""
    change = choice.direction_change.strip()
    if not change:
        return ""
    if (
        choice.action != "use"
        or change not in message
        or "\n" in change
        or harness_module("core.secrets").contains_secret(change)
    ):
        raise ScopeError("UNVERIFIED_DIRECTION")
    clause = next((s for s in re.split(r"[。；;\n]", message) if change in s), message)
    if re.search(
        r"假如|如果|假设|会怎样|临时|仅本轮|只[做在]这次|不要改|是否|[?？]|"
        r"\b(?:hypothetical|temporarily|what if|suppose|do not change)\b",
        clause,
        re.I,
    ):
        return ""
    return change


def ordered_refs(refs, candidates, question):
    labels = {c["id"]: _labels(c) for c in candidates}

    def position(ref):
        for code in labels[ref.workspace_id]:
            found = re.search(
                r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])", question, re.I
            )
            if found:
                return found.start()
        return len(question)

    return sorted(refs, key=position)


def build(brief, choice, rows, previous):
    """One internal receipt. Project only the allowed parts to each consumer."""
    studies = {row["id"]: row for row in brief["candidates"]}
    target = studies[choice.workspace_id] if choice.action == "use" else {}
    context = {
        "version": 2,
        "action": choice.action,
        "current": brief["current"],
        "destination": target.get("id"),
    }
    if target:
        context["direction_changes"] = target.get("direction_changes", [])
        context["registered_question"] = target.get("question", "")
    if key := brief.get("resolved_mention"):
        context["resolved_study"] = studies[key]["title"]
    if not rows:
        return context
    catalog, receipts = [], []
    for i, row in enumerate(rows, 1):
        item = {"source": f"S{i}", "name": row["name"]}
        if "workspace_id" in row:
            study = studies[row["workspace_id"]]
            item["label_at_selection"] = study["title"]
            if labels := _labels(study):
                item["study_code"] = next(iter(labels))
            if "revision" in study:
                item["registered_revision"] = study["revision"]
        else:
            item["origin"] = "upload"
        catalog.append(item)
        receipts.append({**item, **{k: v for k, v in row.items() if k != "content"}})
    context.update(sources=receipts, source_catalog=catalog, evidence_task=choice.evidence_task)
    if key := brief.get("resolved_mention"):
        matches = [s["source"] for s in receipts if s.get("workspace_id") == key]
        term = _ORDINAL.search(brief["message"]) or _SINGULAR.search(brief["message"])
        if matches and term:
            context["reference_resolution"] = {"phrase": term[0], "sources": matches}
    order = list(dict.fromkeys(s["workspace_id"] for s in rows if "workspace_id" in s))
    # On writes the worker presents the destination, not an ordered source list.
    # Its internal evidence order must never become the user's next referent.
    if order and choice.action == "read":
        last = order[0] if len(order) == 1 else None
        if last and brief.get("resolved_mention") == last:
            order = previous.get("order") or order
        names = {key: [s["name"] for s in rows if s.get("workspace_id") == key] for key in order}
        for key in order:
            if not names[key]:
                names[key] = previous.get("names", {}).get(key, [])
        context["discussion"] = {"order": order, "last": last, "names": names}
    return context


def evidence_request(context, rows, enquiry):
    resolution = context.get("reference_resolution")
    if resolution:
        # The original request stays in the user message. Expand only its bound
        # referent, using a constrained study code, never free-form title text.
        item = next(s for s in context["source_catalog"] if s["source"] in resolution["sources"])
        subject = item.get("study_code") or (
            "指定研究" if re.search(r"[\u4e00-\u9fff]", enquiry) else "the identified study"
        )
        enquiry = enquiry.replace(resolution["phrase"], subject, 1)
    return {
        "context_version": 2,
        "question": enquiry,
        "task": context["evidence_task"],
        **({"reference_resolution": resolution} if resolution else {}),
        "source_catalog": context["source_catalog"],
        "excerpts": [
            {"source": item["source"], "content": row["content"]}
            for item, row in zip(context["source_catalog"], rows, strict=True)
        ],
        "for_worker": context["action"] != "read",
    }


def literal_line(context, enquiry, rows):
    if context["action"] != "read" or context["evidence_task"] != "quote" or len(rows) != 1:
        return None
    if not re.search(
        r"原样摘录唯一一行|逐字(?:抄录|返回)唯一一行|quote the only line verbatim", enquiry, re.I
    ):
        return None
    if re.search(
        r"[?？]|解释|核实|总结|判断|是否|证明|分析|对比|比较|并且|标注|翻译|改写|"
        r"(?:禁止|不要|无需|不必|不能).{0,5}(?:原样|摘录|逐字)|"
        r"explain|verify|compare|translate|don't quote|do not quote",
        enquiry,
        re.I,
    ):
        return None
    lines = rows[0]["content"].splitlines()
    if (
        len(lines) != 1
        or not lines[0].strip()
        or len(lines[0]) > 2000
        or re.search(r"<|!\[|\]\(|https?://", lines[0], re.I)
    ):
        return None
    context["citations"] = [{"source": "S1", "start": 0, "end": len(lines[0]), "lines": "L1"}]
    context["verbatim"] = True
    return lines[0]


def reference_text(answer, citations, rows, for_worker):
    """Workers already have the human task. Supply actual evidence, never proposed actions."""
    if not citations:
        return answer
    bodies = {f"S{i}": row["content"] for i, row in enumerate(rows, 1)}
    excerpts = []
    for citation in citations:
        key = citation.get("source")
        start, end = citation.get("start"), citation.get("end")
        if (
            key not in bodies
            or type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= len(bodies[key])
        ):
            raise ScopeError("EVIDENCE_INCOMPLETE")
        first = 1 + bodies[key].count("\n", 0, start)
        last = first + bodies[key].count("\n", start, end - 1)
        citation["lines"] = f"L{first}" if first == last else f"L{first}–L{last}"
        excerpts.append(f"{key} · {bodies[key][start:end]}")
    if {c["source"] for c in citations} != set(bodies):
        raise ScopeError("EVIDENCE_INCOMPLETE")
    return "\n".join(excerpts) if for_worker else answer


def _display(name):
    return re.sub(r"[\r\n\t]", " ", re.sub(r"([\\\[\]<>*|])", r"\\\1", name))


def clarify(text, candidates):
    def label(match):
        i = int(match[1]) - 1
        if i < 0 or i >= len(candidates):
            return match[0]
        study = candidates[i]
        return _display(next(iter(_labels(study)), study["title"]))

    return re.sub(r"(?<![A-Za-z0-9])w(\d{1,4})(?![A-Za-z0-9])", label, text)


def attribution(context, text, lang, enquiry):
    """Order shown to the human is the order used for subsequent study ordinals."""
    if not context.get("source_catalog") or context.get("verbatim"):
        return text
    if re.search(
        r"(?:仅|只)(?:需)?(?:回复|返回|输出|给出)(?:一个|纯)?(?:数字|数值|种子|原文|一行|JSON)"
        r"|不要(?:附|加|标注)|(?:number|value|json) only",
        enquiry,
        re.I,
    ):
        return text
    groups = {}
    for item, receipt in zip(context["source_catalog"], context["sources"], strict=True):
        title = _display(
            item.get("label_at_selection") or ("本次上传" if lang == "zh" else "Upload")
        )
        code = item.get("study_code")
        if code:
            text = re.sub(
                r"((?:来源代号|来源|source|study code)\s*[:：]\s*|研究\s*|\bstudy\s+)"
                + item["source"]
                + r"(?![A-Za-z0-9])",
                r"\g<1>" + code,
                text,
                flags=re.I,
            )
        positions = dict.fromkeys(
            c["lines"]
            for c in context.get("citations", [])
            if c["source"] == item["source"] and "lines" in c
        )
        location = _display(item["name"])
        if positions:
            location += " " + ", ".join(positions)
        groups.setdefault(receipt.get("workspace_id"), [title]).append(location)
    lines = [f"{i}. " + " · ".join(group) for i, group in enumerate(groups.values(), 1)]
    if len(lines) == 1 and not re.search(
        r"标注|来源|代号|哪项研究|出处|cite|source|study code", enquiry, re.I
    ):
        return text
    return text + ("\n\n来源\n" if lang == "zh" else "\n\nSources\n") + "\n".join(lines)
