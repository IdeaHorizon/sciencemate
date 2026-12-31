"""A replaceable, scoped project view. Scanning, offering and delivery are distinct.

The only durable cursor for a presentation is the digest accepted by the model
request. No cached content or index may authorize evidence on a later read.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from core.knowledge_retrieval import is_current, judgment_label, read_scope, retrieve, tokens
from core.llm import framework_notice, is_framework_notice
from shared.lib.external_content import WITNESS_FIELD, record_view, render_frame

SLOT = "project_knowledge"
SCAN = "_kb_scan"
OFFER = "_kb_offer"
DELIVERED = "_kb_delivered"
KINDS = ("claims", "concepts", "chunks", "experiments")
_ID = re.compile(
    r"(?<![a-zA-Z0-9_])(?:claim|concept|chunk|experiment)_[0-9a-f]{8,12}(?![a-zA-Z0-9_])"
)


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _inputs(state):
    data = state.hook_state.get("node_inputs")
    return data if isinstance(data, dict) else {}


def applicable(harness, inputs):
    from core.context_engine import has_assigned_document_materials

    if harness.kb_query == "_disable" or harness.node_type in ("editor", "_reviewer", "reviewer"):
        return False
    return not (harness.node_type == "writing" and has_assigned_document_materials(inputs))


def _query(harness, inputs):
    from core.context_engine import _derive_kb_query

    for key in ("research_question", "task", "query"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:300]
    return (harness.kb_query or "").strip() or _derive_kb_query(harness, inputs)


def _anchors(state, query, inputs):
    """A bare H1 cannot identify a project decision. Use the active binding and scope."""
    from core import research_target
    from core.study_history import working_study_scope

    ids = set(_ID.findall(query))
    for key in ("task", "research_question", "query"):
        if isinstance(inputs.get(key), str):
            ids.update(_ID.findall(inputs[key]))
    for key in ("artifact_ids", "scientific_assessment_refs"):
        values = inputs.get(key)
        if isinstance(values, list):
            ids.update(v for v in values if isinstance(v, str) and v)
    if not getattr(state, "hook_state", None):
        return ids
    target = research_target.current(state)
    if target:
        scope = working_study_scope(state)
        if target.get("required_issues"):
            from core import research_issues

            for issue in research_issues.current(state)["issues"]:
                if target["issue_pins"].get(issue["id"]) == research_issues.fingerprint(issue):
                    ids.update(_ID.findall(issue["claim"]))
        for row in state.views("claims"):
            j = row.get("research_judgment") or {}
            if not row.get("_judgment_current") or row.get("scope") != "project":
                continue
            if not row.get("prereg_artifact_id") and row.get("working_study_scope") != scope:
                continue
            if target["subjects"].get(j.get("question")) == research_target._subject(j):
                ids.add(row["id"])
    return ids


def _material(row):
    """Navigation only. Never scan or place a possibly megabyte-sized body in context."""
    return {
        k: row[k]
        for k in (
            "id",
            "revision",
            "scope",
            "origin_artifact_id",
            "origin_artifact_version",
            "origin_content_hash",
            "origin_file_pin",
            "source",
            "restriction",
            "status",
            WITNESS_FIELD,
        )
        if k in row
    }


def _materials(state, query, anchors, *, changed_since):
    wanted = set(tokens(query))
    ranked = []
    for row in state.views("chunks"):
        if not is_current(row) or row.get("scope") != "project":
            continue
        aid = row.get("origin_artifact_id")
        path = (row.get("origin_file_pin") or {}).get("project_path")
        leads = {
            i.get("claim_id") for i in row.get("disagreement_leads") or [] if isinstance(i, dict)
        }
        leads = {v for v in leads if isinstance(v, str) and _ID.fullmatch(v)}
        changed = (
            changed_since and (row.get("updated_at") or row.get("created_at") or "") > changed_since
        )
        relevant = sorted(anchors & leads)
        direct = row["id"] in anchors or aid in anchors
        if not relevant and leads and changed and not _inputs(state):
            relevant = sorted(leads)
        if not (aid or path or direct or relevant):
            continue
        # Artifact identifiers use underscores as separators, unlike free text.
        words = set(tokens(str(aid or path or "").replace("_", " ")))
        matches = len(wanted & words)
        if direct or relevant or matches:
            pointer = _material(row)
            pointer["disagreements"] = (relevant or sorted(leads))[:3]
            ranked.append(((not relevant, not direct, -matches, row["id"]), pointer))
    ranked.sort(key=lambda pair: pair[0])
    return [r for _, r in ranked[:2]]


def _unique(rows):
    seen = set()
    for item in rows:
        if item["id"] not in seen:
            seen.add(item["id"])
            yield item


def resolve_knowledge(
    state, query, *, inputs=None, changed_since=None, previous=None, pending=(), byte_budget=4000
):
    """Return only complete, independently usable rows and a separate correction stream."""
    from core.context_engine import _format_kb_entry_rich

    state = read_scope(state)
    anchors = _anchors(state, query, inputs or {})
    linked = anchors.union(pending)
    corrections, active, blocked = [], {}, {}
    protected = False
    for entity, cap in (("claims", 8), ("concepts", 5)):
        pinned, recent = [], []
        for row in state.views(entity):
            key = row["id"]
            updated = row.get("updated_at") or row.get("created_at") or ""
            changed = changed_since and updated > changed_since
            if not is_current(row):
                version = (row.get("research_judgment") or {}).get("version")
                blocked[key] = [row.get("restriction"), row.get("status"), version]
                if key in anchors:
                    corrections.append(row)
                    protected = True
                elif (
                    key in pending
                    or changed
                    or (previous is not None and previous.get(key) != blocked[key])
                ):
                    corrections.append(row)
                continue
            if key in anchors:
                pinned.append(row)
            elif key in pending or (changed and not inputs):
                recent.append(row)

        result = retrieve(state, entity, query, limit=cap, rebuild=False)
        corrections.extend(result["corrections"])
        selected = []
        for row in _unique(pinned + recent + result["records"]):
            cost = len(_format_kb_entry_rich(entity, row).encode())
            if cost > byte_budget:
                continue
            byte_budget -= cost
            selected.append(row)
            linked.add(row["id"])
            if entity == "claims":
                linked.update(item for item in row.get("sources", []) if isinstance(item, str))
                linked.update(
                    p.get("artifact_id")
                    for p in (row.get("research_judgment") or {}).get("artifact_pins", [])
                    if isinstance(p, dict) and p.get("artifact_id")
                )
            if len(selected) >= cap:
                break
        active[entity] = selected
    active["chunks"] = _materials(state, query, linked, changed_since=changed_since)
    for row in state.views("chunks"):
        if row.get("id") in anchors and not is_current(row):
            corrections.insert(0, _material(row))
            protected = True
    corrections.sort(key=lambda r: r["id"] not in anchors)
    return active, list(_unique(corrections)), blocked, protected


def _entry(kind, row, tools):
    from core.context_engine import _format_kb_entry_rich

    if kind != "chunks":
        return _format_kb_entry_rich(kind, row, show_reader="get_kb_record" in tools)
    source = row.get("origin_artifact_id")
    label = f"- {row['id']}（仅材料定位，须核查原件）"
    if source:
        label += f" {str(source)[:175]} v{row.get('origin_artifact_version', '?')}"
    pin = row.get("origin_file_pin") or {}
    if pin.get("project_path"):
        label += f" {pin['project_path'][:175]} sha256={pin['sha256']}"
    if row["disagreements"]:
        label += " 有待核实的分歧线索 " + ", ".join(row["disagreements"])
    if source and "read_artifact" in tools:
        label += "，用 read_artifact 读取同版"
    elif pin and "read_file" in tools:
        label += "，用 read_file 核对原件"
    elif "get_kb_record" in tools:
        label += "，用 get_kb_record 读取"
    else:
        label += "，需由有权读取该原件的节点核查"
    return label


def _frame(lines, rows):
    return render_frame(
        "\n".join(lines), via="kb", witnesses=[(r.get("id"), record_view(r)) for r in rows]
    )


def _render(harness, state, active, corrections):
    from core.context_engine import _kb_totals

    totals = _kb_totals(state)
    if not any(totals.values()) and not corrections:
        return ""
    tools = {str(getattr(t, "name", t)) for t in harness.tools}
    lines = [
        "## 项目 KB 状态（历史记录参考，不能替代本轮证据）",
        "当前有效条目 " + " / ".join(f"{totals[k]} {k}" for k in KINDS),
    ]
    if any(
        h.get("semantic") in {"partial", "unavailable"}
        for h in state.hook_state.get("_knowledge_retrieval", {}).values()
    ):
        lines.append("语义检索覆盖有限。零命中不能证明没有相关知识。")
    if corrections:
        lines.append("以下条目失效、待复审或已反驳，不作为当前知识。使用前重查原件。")
        lines.append(
            _frame(
                [
                    f"- {r['id']} {r.get('status') or ''} {judgment_label(r)}"
                    for r in corrections[:8]
                ],
                corrections[:8],
            )
        )
        if len(corrections) > 8:
            lines.append(f"另有 {len(corrections) - 8} 项更正未列出，旧判断须重新核对。")
    if any(active.values()):
        lines.append("### 跟你任务相关的 KB 条目")
        rows = [r for group in active.values() for r in group]
        lines.append(
            _frame([_entry(kind, r, tools) for kind, group in active.items() for r in group], rows)
        )
    elif not corrections:
        lines.append("本轮未命中。可换用其他术语核对。")
    return "\n\n".join(lines)


def _watched(state):
    """Observe relevant ledger files as well as KB projections and external source pins."""
    root = getattr(state, "project_worktree", None)
    if not root:
        return []
    from core.ledger import workspace_store

    heads = workspace_store(root).heads()
    files = set()
    for row in state.views("claims"):
        judgment = row.get("research_judgment") or {}
        for pin in judgment.get("file_pins") or []:
            if isinstance(pin, dict) and isinstance(pin.get("project_path"), str):
                files.add(pin["project_path"])
        for pin in judgment.get("artifact_pins") or []:
            if head := heads.get(pin.get("artifact_id")):
                files.add(head.path)
    for row in state.views("chunks"):
        pin = row.get("origin_file_pin") or {}
        if isinstance(pin.get("project_path"), str):
            files.add(pin["project_path"])
        if aid := row.get("origin_artifact_id"):
            if head := heads.get(aid):
                files.add(head.path)
    return sorted(files)


def _fingerprint(state, watched):
    paths = set()
    for kind in KINDS:
        for scope in ("org", "project"):
            p = state._kb_path(kind, scope)
            paths.add(p)
            if scope == "project":
                paths.add(p.parent / "kb_edges.jsonl")
    if root := getattr(state, "project_worktree", None):
        from core.ledger import workspace_store

        paths.add(workspace_store(root).ledger_path)
        paths.add(Path(root) / ".research/workspace.json")
        for rel in watched:
            if isinstance(rel, str) and not Path(rel).is_absolute() and ".." not in Path(rel).parts:
                paths.add(Path(root) / rel)
    if getattr(state, "root", None):
        paths.add(Path(state.root) / "records.jsonl")
    stamps = []
    for path in sorted(paths):
        try:
            stat = path.stat()
            stamps.append(
                [str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino]
            )
        except OSError:
            stamps.append([str(path), None])
    return _sha(json.dumps([stamps, _decision(state, _inputs(state))], default=str))


def _decision(state, inputs):
    hs = state.hook_state
    identity = (
        state.tenant_id,
        state.project_id,
        state.session_id,
        hs.get("human_intake_ref"),
        [
            inputs.get(k)
            for k in (
                "task",
                "query",
                "research_question",
                "artifact_ids",
                "scientific_assessment_refs",
            )
        ],
        (hs.get("_research_target") or {}).get("binding"),
    )
    return _sha(json.dumps(identity, default=str))


def _message(text):
    return replace(framework_notice(text), context_slot=SLOT)


def preview(harness, state, inputs):
    read = read_scope(state)
    active, corrections, _, _ = resolve_knowledge(read, _query(harness, inputs), inputs=inputs)
    return _render(harness, read, active, corrections)


def prepare(harness, state, inputs, *, scan=None, baseline=False):
    """Render a bounded snapshot and remember only the identifiers of the offer."""
    since = (scan or {}).get("time")
    now = datetime.now(UTC).isoformat()
    read = read_scope(state)
    watch = (scan or {}).get("watched", [])
    before = _fingerprint(state, watch)
    decision = _decision(state, inputs)
    offered = state.hook_state.get(OFFER) or {}
    pending = set()
    if offered.get("decision") == decision and offered != state.hook_state.get(DELIVERED):
        pending = {r[0] for r in offered["records"]}
    active, corrections, blocked, required = resolve_knowledge(
        read,
        _query(harness, inputs),
        inputs=inputs,
        changed_since=since,
        previous=(scan or {}).get("blocked"),
        pending=pending,
    )
    watched = _watched(read)
    after = _fingerprint(state, watched)
    # Never advance past a concurrent publish.
    stable = after if before == _fingerprint(state, watch) else None
    state.hook_state[SCAN] = {
        "time": now,
        "fingerprint": stable,
        "watched": watched,
        "blocked": blocked,
    }
    text = "" if baseline else _render(harness, read, active, corrections)
    if not text:
        state.hook_state.pop(OFFER, None)
        return None
    msg = _message(text)
    rows = corrections[:8] + [r for group in active.values() for r in group]
    state.hook_state[OFFER] = {
        "digest": _sha(msg.content),
        "decision": decision,
        "required": required,
        "records": [
            [
                r["id"],
                r.get("revision"),
                (r.get("research_judgment") or {}).get("version"),
                r.get("origin_content_hash") or (r.get("origin_file_pin") or {}).get("sha256"),
            ]
            for r in rows
        ],
    }
    return msg


def _owned(messages):
    return [m for m in messages if m.context_slot == SLOT and is_framework_notice(m)]


def refresh(ctx):
    """Expire a stale view on errors. Never continue past a mandatory correction."""
    from core.conversation_store import render_context_change
    from core.decision_context import MissingContext

    try:
        return _refresh(ctx)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError) as exc:
        state = ctx.state
        state.hook_state.pop(SCAN, None)
        previous = state.hook_state.pop(OFFER, {})
        expired = _owned(ctx.messages)
        if expired:
            render_context_change(
                state,
                ctx.messages,
                [m for m in ctx.messages if m not in expired],
                turn=ctx.turn,
                source=SLOT,
            )
        state.append_transcript("kb_context_unavailable", turn=ctx.turn, cause=type(exc).__name__)
        if previous.get("required"):
            raise MissingContext("kb_dependency_unavailable") from exc
        return None


def _refresh(ctx):
    from core.conversation_store import render_context_change

    state = ctx.state
    hs = state.hook_state
    inputs = _inputs(state)
    old = _owned(ctx.messages)
    scan = hs.get(SCAN)
    offer = hs.get(OFFER)
    message = None
    if applicable(ctx.harness, inputs):
        unchanged = scan and scan.get("fingerprint") == _fingerprint(state, scan["watched"])
        visible = offer and len(old) == 1 and _sha(old[0].content) == offer["digest"]
        already_sent = offer and offer == hs.get(DELIVERED) and not offer["required"]
        if unchanged and (visible or (not old and (already_sent or not offer)) or not ctx.messages):
            if visible and offer["required"]:
                ctx.require_slot(SLOT, evidence=old[0].content)
            return None
        # A detached hook without an opening message starts at the current
        # watermark. A restored conversation rechecks the active sources.
        message = prepare(
            ctx.harness, state, inputs, scan=scan, baseline=not scan and not ctx.messages
        )
        if message and hs[OFFER]["required"]:
            ctx.require_slot(SLOT, evidence=message.content)
    else:
        hs.pop(OFFER, None)
        hs.pop(SCAN, None)
    if old:
        if len(old) == 1 and message == old[0]:
            return None
        render_context_change(
            state,
            ctx.messages,
            [m for m in ctx.messages if m not in old],
            turn=ctx.turn,
            source=SLOT,
        )
    return [message] if message else None


def acknowledge(state, messages, *, turn, request_digest):
    """An accepted response confirms visibility only, never adoption or scientific merit."""
    if state.hook_state.get("_science_offers"):
        from .research_decisions import acknowledge_reads

        acknowledge_reads(state, messages, turn, request_digest)
    offer = state.hook_state.get(OFFER)
    if not offer or offer == state.hook_state.get(DELIVERED):
        return
    visible = _owned(messages)
    if len(visible) != 1 or _sha(visible[0].content) != offer["digest"]:
        return
    state.append_transcript(
        "kb_context_delivered",
        turn=turn,
        request_digest=request_digest,
        view_digest=offer["digest"],
        decision_digest=offer["decision"],
        receiver=state.node_type,
        records=offer["records"],
    )
    state.hook_state[DELIVERED] = offer
