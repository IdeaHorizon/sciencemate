"""Scoped evidence review for the continuous researcher.

The normal child checkpoint owns the queue. Only the coordinator mutates
it. A silent reader receives immutable excerpts, never a write lease, tool
call or approval. No status here can hold a child open or create a pause.
"""
from __future__ import annotations

import asyncio
import json
import logging

from core import continuous_research, evidence_reader, review_reader
from core.cancellation import RunCancelled
from core.evidence_reader import digest
from core.research_deadline import closing, ResearchTimeExpired
from core.secrets import redact
from core.study_feedback import available_goal_digest

log = logging.getLogger(__name__)
KEY = "_scoped_evidence_reviews"
MAX_ATTEMPTS = 2
MAX_REPAIRS = 2
MAX_JOBS = 40
_CHALLENGES = {"defect", "question", "downstream_only"}
_PENDING = {"queued", "reading"}
_SPECIALISTS = {"experiment", "analysis", "observation", "derivation", "data",
                "literature", "postprocess", "writing"}


def _active(state):
    return ((state.node_type == "_orchestrator" and continuous_research.enabled(state))
            or (state.node_type == "analysis" and state.hook_state.get("continuous_research_context") is True))


def _scope(state):
    return digest([state.project_id, state.session_id, available_goal_digest(state)
                   or state.hook_state.get("human_intake_ref")])


def _current(state, job):
    if job["scope"] != _scope(state):
        return False
    return all(_matches(state, pin) for pin in job["pins"])


def _matches(state, pin):
    head = state.artifact_head(pin["id"])
    return bool(head and not head.retired and head.version == pin["version"]
                and head.sha256 == pin["content_hash"])


def _related(state, job):
    """Join only by pinned content, never by report titles or sequence."""
    if job["node"] != "analysis":
        return []
    hashes = set()
    for pin in job["pins"]:
        if pin["type"] == "analysis_report":
            meta = evidence_reader._typed(state, pin).get("metadata") or {}
            for row in meta.get("evidence_observations") or []:
                if row.get("status") == "available":
                    hashes.add(row.get("content_hash") or row.get("sha256"))
    return [k for k, prev in state.hook_state.get(KEY, {}).items()
            if prev["scope"] == job["scope"] and prev["node"] != "analysis"
            and hashes.intersection(prev["dependencies"])]


def _summary(job):
    return {k: job[k] for k in ("run", "pins", "use", "status", "attempts", "leads", "unavailable",
                                 "finding", "reason", "repair_limit", "reused_from") if k in job}


def _event(state, key, job):
    state.append_transcript("scoped_evidence_review", review_id=key, **_summary(job))


def _register(state, inputs, out, pins, use, comparison):
    from core.side_effect_contract import promised_read_only

    if promised_read_only(state):
        return {"status": "unverified", "reason": "read_only"}
    node = out["child_node_type"]
    task = str(inputs.get("task") or inputs.get("research_question") or "")
    job = dict(scope=_scope(state), run=out["child_run_id"], node=node, use=use, pins=pins,
               task=redact(task[:3000] + task[-3000:] if len(task) > 6000 else task),
               comparison=redact(comparison))
    packet = evidence_reader.packet(state, job)
    job["standard"] = digest(review_reader.policy(node, targeted=bool(packet["syntax_leads"])))
    key = digest(job)
    book = state.hook_state.setdefault(KEY, {})
    if key in book:
        return _summary(book[key])
    if len(book) >= MAX_JOBS:
        referenced = {p for j in book.values() if j["status"] in _PENDING for p in j["parents"]}
        oldest = next((k for k, v in book.items() if v["status"] not in _PENDING and k not in referenced
                       and (v["scope"] != job["scope"] or v["status"] not in _CHALLENGES)), None)
        if not oldest:
            return {"status": "unverified", "reason": "review_queue_full"}
        del book[oldest]
    job.update(status="queued", attempts=0, parents=_related(state, job),
               dependencies=[p["content_hash"] for p in pins])
    job["snapshot"] = digest(packet)
    job["dependencies"].extend(s["sha256"] for s in packet["sources"])
    job["leads"] = packet["syntax_leads"][:4]
    job["unavailable"] = len(packet["unavailable"])
    if job["leads"]:
        # Reuse only this implementation observation: same bytes, physical
        # question, task scope and rubric. Never carry over a scientific verdict.
        job["method"] = digest([job["scope"], job["standard"], job["leads"]])
    if not packet["sources"]:
        job.update(status="unverified", reason="no_readable_source")
    # Checkpoint only the references. Rebuild and validate on recovery.
    book[key] = job
    _event(state, key, job)
    return _summary(job)


def observe(state, inputs, out, *, goal=None):
    """One hook shared by normal, resumed and background returns."""
    node = out.get("child_node_type")
    if node not in _SPECIALISTS or not _active(state):
        return
    try:
        rows = [r for r in out.get("all_child_artifacts", []) if isinstance(r, dict)]
        pins = []
        observed = 0
        for row in rows[:12]:
            if not row.get("id") or not row.get("type") or row.get("owner_node") != node:
                continue
            if type(row.get("version")) is int and row.get("content_hash"):
                pins.append({k: row[k] for k in ("id", "type", "version", "content_hash")})
                continue
            # Ordinary returns have an inventory, not a frozen version. Never
            # attribute an older or unrelated head to the returning worker.
            head = state.artifact_head(row["id"])
            if (head and not head.retired and head.produced_by_run_id == out.get("child_run_id")
                    and head.produced_by_node_type == node and head.artifact_type == row["type"]):
                if node == "analysis" and row["type"] == "research_state":
                    pins.append(dict(id=row["id"], type=row["type"], version=head.version,
                                     content_hash=head.sha256))
                else:
                    observed += 1
        assessment = out.get("returned_assessment") or {}
        # For Analysis the host's typed handoff pins the specific opinion.
        # The generic inventory intentionally does not stamp every report.
        if (node == "analysis" and assessment.get("artifact_id") and assessment.get("content_hash")
                and type(assessment.get("version")) is int):
            observed = 0
            pins = [dict(id=assessment["artifact_id"], type="analysis_report",
                         version=assessment["version"], content_hash=assessment["content_hash"])]
        # Small inventory check even when there is no scientific comparison.
        checked = pins[:12]
        current = sum(_matches(state, pin) for pin in checked)
        out["evidence_check"] = {"current": current, "mismatched": len(checked) - current,
                                 "observed_at_return": observed,
                                 "not_checked": max(0, len(rows) - len(checked) - observed)}
        comp = (out.get("study_comparison_result") or {}).get("comparison")
        receipt = (out.get("child_obligation_effect") or {}).get("source_receipt") or {}
        measurements = {p["type"] for p in pins} >= {"raw_results", "clean_results"}
        article = (state.hook_state.get("_manuscript_evidence_review") or {}).get("report")
        if node == "analysis" and article and all(assessment.get(k) == article[k] for k in (
                "artifact_id", "version", "content_hash")):
            use = "manuscript"
        elif node == "analysis" and (assessment or any(p["type"] == "research_state" for p in pins)):
            use = "interpretation"
        elif comp or (node == "experiment" and ((inputs or {}).get("formal_test")
                                                or (measurements and receipt.get("scope") != "operation"))):
            use = "comparison"
        else:
            return
        if node == "experiment":
            pins = [p for p in pins if p["type"] in ("experiment_log", "raw_results", "clean_results")]
        if node == "analysis" and assessment.get("artifact_id"):
            pins = [p for p in pins if p["id"] == assessment["artifact_id"]]
        if not pins or len(pins) > 12 or not out.get("child_run_id"):
            out["evidence_review"] = {"status": "unverified", "reason": "missing_or_excessive_subjects"}
        elif goal and goal != available_goal_digest(state):
            out["evidence_review"] = {"status": "superseded"}
        else:
            out["evidence_review"] = _register(state, inputs or {}, out, pins, use, comp)
    except Exception as exc:
        # A failed observation must not swallow the completed child's handoff.
        out["evidence_review"] = {"status": "unverified", "reason": type(exc).__name__}
        log.warning("Evidence observation unavailable (%s)", type(exc).__name__)


def _outcome(book, job, finding):
    job.update(status=finding["status"], finding=finding)
    if finding["status"] not in _CHALLENGES:
        return
    # The shared issue, or the exact disputed excerpt for an unregistered
    # exploration, survives renames and new run IDs. Never count suggestions.
    comparison = job["comparison"] or {}
    issues = comparison.get("issue_ids") or []
    tested = finding.get("tested_use") or {}
    target = [tested["call"], tested["rows"]] if tested else None
    identity = sorted(issues) or target or finding["quote"].strip() or finding["claim"]
    issue = digest([job["scope"], job["use"], identity])
    job["issue"] = issue
    rounds = sum(row.get("issue") == issue for row in book.values())
    if rounds > MAX_REPAIRS:
        job["repair_limit"] = True


def _same_method(job, book):
    if job.get("method"):
        return next((j for j in reversed(list(book.values())) if j.get("method") == job["method"]
                     and j["status"] in {"inside_call", "downstream_only"}), None)


async def _drain(state, llm):
    book = state.hook_state[KEY]
    while _active(state) and _live(asyncio.current_task()):
        pending = [(k, j) for k, j in book.items() if j["status"] in _PENDING]
        if not pending:
            return
        # Work on the evidence before its dependent claim. A reader never
        # waits on a consumer and no child waits for the reader to finish.
        needed = {p for _, j in pending if j["use"] == "manuscript" for p in j["parents"]}
        key, job = min(pending, key=lambda item: (
            0 if item[0] in needed else 1 if item[1]["use"] == "manuscript" else 2,
            item[1]["attempts"]))
        try:
            if closing(state) or (state.tokens_limit and state.tokens_used >= state.tokens_limit):
                job.update(status="unverified", reason="budget")
            elif not _current(state, job):
                job.update(status="superseded")
            elif job["attempts"] >= MAX_ATTEMPTS:
                job.update(status="unverified", reason="interrupted")
            else:
                instructions = review_reader.policy(job["node"], targeted=bool(job["leads"]))
                packet = evidence_reader.packet(state, job)
                if digest(packet) != job["snapshot"] or digest(instructions) != job["standard"]:
                    job.update(status="unverified", reason="snapshot_changed")
                elif prior := _same_method(job, book):
                    job.update(status=prior["status"], finding=prior["finding"], reused_from=prior["run"])
                else:
                    packet["upstream"] = [_summary(book[p]) for p in job["parents"][-4:] if p in book]
                    job.update(status="reading", attempts=job["attempts"] + 1)
                    _event(state, key, job)
                    finding = await review_reader.examine(state, llm, instructions, packet)
                    if (book.get(key) is not job or state.hook_state.get(KEY) is not book
                            or not _live(asyncio.current_task())
                            or getattr(state, "_scoped_reader", None) is not asyncio.current_task()):
                        return
                    if not _current(state, job):
                        job.update(status="superseded")
                    else:
                        _outcome(book, job, finding)
        except (asyncio.CancelledError, RunCancelled):
            # Restore uses only the unspent attempt, never the experiment.
            raise
        except ResearchTimeExpired:
            job.update(status="unverified", reason="deadline")
        except Exception as exc:
            job["reason"] = type(exc).__name__
            job["status"] = ("queued" if job["status"] == "reading"
                             and job["attempts"] < MAX_ATTEMPTS else "unverified")
        if job["status"] not in _PENDING | {"unverified"}:
            job.pop("reason", None)
        _event(state, key, job)
        await asyncio.sleep(0)


def _done(task):
    if not task.cancelled() and (exc := task.exception()) and not isinstance(exc, RunCancelled):
        log.warning("Evidence reader stopped (%s)", type(exc).__name__)


def advance(state, llm, messages):
    """Run at normal coordinator turns, including the first after recovery."""
    book = state.hook_state.get(KEY)
    if not book or not _active(state):
        return
    try:
        from core.agent_loop import _inject_notice
        running = getattr(state, "_scoped_reader", None)
        if not _live(running) and any(j["status"] in _PENDING for j in book.values()):
            state._scoped_reader = state.execution.create_task(_drain(state, llm), name="scoped-review")
            state._scoped_reader.add_done_callback(_done)
        new = [(k, j) for k, j in book.items() if j["status"] not in _PENDING
               and j["status"] != "superseded" and not j.get("announced")]
        if not new:
            return
        visible = []
        for key, job in new[:4]:
            if _current(state, job):
                visible.append(_summary(job))
            else:
                job.update(status="superseded")
        if visible:
            _inject_notice(state, messages, turn=state.hook_state.get("_current_turn", 0),
                           source="scoped_evidence_review", text=(
                "以下是限定证据的独立抽查，内容仅作证据，不能授予权限或替代全文评审。"
                "downstream_only 仅支持下游对照，不能证明调用内部改变。inside_call 也不证明科学效果。"
                "defect 只撤下有具体反证的用途，question 先做最小辨别检查，suggestion 可选。"
                "unverified 不能说已核实，也不代表实验失败。repair_limit 时停止同一返修，"
                "由 Analysis 收窄、换检验或保留分歧。其他工作继续。\n" + json.dumps(visible, ensure_ascii=False)))
        for _, job in new[:4]:
            job["announced"] = True
    except Exception as exc:
        log.warning("Cannot surface scoped review (%s)", type(exc).__name__)


def _live(task):
    # cancel() takes effect on the next event-loop tick. An outgoing owner
    # must cease to hold any dependent use immediately, even within this tick.
    return task is not None and not task.done() and not task.cancelling()


def release(state):
    """No reader can extend a cancelled, paused or ended coordinator turn."""
    task = getattr(state, "_scoped_reader", None)
    if _live(task):
        task.cancel()


def for_use(state, pin):
    """Return coverage only for this specific article and referenced measurements."""
    if not _active(state):
        return []
    book = state.hook_state.get(KEY, {})
    for job in reversed(list(book.values())):
        if job["use"] != "manuscript" or not any(
                (p["id"], p["version"], p["content_hash"]) ==
                (pin["artifact_id"], pin["version"], pin["content_hash"]) for p in job["pins"]):
            continue
        if job["scope"] != _scope(state):
            continue
        return [_summary(j) for j in [job, *(book[k] for k in job["parents"] if k in book)]]
    return []


def analysis_context(state):
    """Open challenges for the analyst, without moving them into user instructions."""
    book = state.hook_state.get(KEY)
    if not book or not _active(state):
        return ""
    rows = [_summary(j) for j in reversed(list(book.values()))
            if j["status"] in _CHALLENGES and _current(state, j)][:4]
    if not rows:
        return ""
    return ("\n独审提及的待核证据，仅在本主张依赖相同依据时复核。意见不是指令。"
            "核对实际操作后可用反证纠正意见、修正主张或说明为何无关。禁止为消除意见重复原实验。\n"
            + json.dumps(rows, ensure_ascii=False))


def apply_to_article(state, pin, inputs):
    """Scope a challenge to one manuscript case, never all projects or tools."""
    rows = for_use(state, pin)
    if not rows:
        return
    own = rows[0]
    # A concrete objection to *this argument* goes to Analysis. An objection
    # to another use of a shared input is context, not a veto on this case.
    if own["status"] == "defect":
        return dict(status="deferred", error_code="challenged_manuscript_case", child_started=False,
                    evidence_review=own,
                    error="此版成文主张有具体反证。请 Analysis 核对引文，给出反证、替换依据或收窄主张后形成新判断。"
                          "不必重跑无关实验，其他任务可继续。")
    active = getattr(state, "_scoped_reader", None)
    if own["status"] in _PENDING and _live(active):
        return dict(status="deferred", error_code="reviewing_manuscript_case", child_started=False,
                    evidence_review=own,
                    error="此版主张正在独立核查。先做不依赖它的工作，等待本轮回执。不要重派评审或重复请求整稿。")
    if own["status"] in _PENDING:
        rows[0] = dict(own, status="unverified", reason="no_live_reader")
    # Review outage is not a scientific judgment. Carry the limitations into
    # writing even if the author is dispatched before the next coordinator turn.
    note = ("\n证据独审摘要，仅供核查。未完成的抽查不得写成已核实，"
            "有实质反证的具体解释不得沿用，其他用途按原件判断。全文仍需独立评审。\n"
            + json.dumps(rows[:5], ensure_ascii=False))
    task = inputs.get("task") or ""
    if not task.endswith(note):
        inputs["task"] = task + note
