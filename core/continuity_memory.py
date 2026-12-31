"""Scoped continuity. Only the host can attribute a measurement or finish a run.

Personal instructions and working memory retain their existing single sources.
A project handoff is an untrusted plan, never a user instruction or scientific
claim. Machine experience and calibration are projections of live receipts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import Counter
from statistics import fmean

from . import autonomous_learning as learn
from . import memory, whiteboard
from .directives_loader import load_directives_for_node
from .research_learning import Notebook, digest, encode
from .review_receipts import scope_key
from .side_effect_contract import promised_read_only

log = logging.getLogger(__name__)
SECTIONS = ("user", "project", "episodes", "self", "working")
EPISODE_CAP = 64
MODEL = "_continuity_model"
_BOARD = "_continuity_board"
_STATUS = {"completed", "failed", "incomplete", "cancelled", "aborted", "void", "error"}
_SECRET = re.compile(
    r"(?i)(?:\b(?:api[_-]?key|password|secret|token)\s*[:=]|-----BEGIN .*PRIVATE KEY"
    r"|\b(?:sk-[\w-]{12,}|Bearer\s+[\w.-]{8,})|(?:密码|密钥)\s*[:：=])"
)


def _run_key(state):
    return (
        state.run_id,
        scope_key(state),
        state.node_type,
        getattr(state, "actor_id", None),
        os.getenv("HARNESS_FRAMEWORK_USER_ID", ""),
        getattr(state, "session_id", None),
    )


def observe_model(state, response):
    """Attribute only the current response. Never infer the model from chat or a previous turn."""
    try:
        setattr(state, MODEL, None)
        model = getattr(response, "response_model", None)
        if isinstance(model, str) and model.strip():
            stamp = digest(["response-v1", model, getattr(response, "model_binding", None)])
            setattr(state, MODEL, (_run_key(state), stamp))
    except Exception as exc:
        log.debug("Memory attribution unavailable (%s)", type(exc).__name__)


def measurement_origin(state):
    try:
        current = getattr(state, MODEL, None)
        if current and current[0] == _run_key(state):
            return {"memory_model": current[1]}
    except Exception as exc:
        log.debug("Memory origin unavailable (%s)", type(exc).__name__)
    return {}


def _private_book(state, write=False):
    if not (getattr(state, "project_worktree", None) or getattr(state, "project_root", None)):
        raise ValueError("workspace_required")
    if write and promised_read_only(state) is not None:
        raise PermissionError("read_only")
    if getattr(state, "tenant_id", None) and not getattr(state, "actor_id", None):
        raise PermissionError("actor_required")
    book = Notebook(state, read_only=not write)
    return book, learn._principal(book)


def _init(db):
    # No executescript here: it would commit the version check's transaction.
    db.execute("""CREATE TABLE IF NOT EXISTS memory_handoff (
        scope TEXT, principal TEXT, revision INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(scope,principal))""")
    db.execute("""CREATE TABLE IF NOT EXISTS memory_episode (
        seq INTEGER PRIMARY KEY, scope TEXT, principal TEXT, id TEXT, body TEXT, stamp REAL,
        UNIQUE(scope,principal,id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS memory_latest
        ON memory_episode(scope,principal,seq)""")


def _exists(db):
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_handoff'"
        ).fetchone()
    )


def _episode(db, book, principal, key, **data):
    # A run can finish only once, including after a retry of the executor finalizer.
    eid = digest(["episode-v1", book.scope, principal, key])
    db.execute(
        """INSERT OR IGNORE INTO memory_episode(scope,principal,id,body,stamp)
           VALUES (?,?,?,?,?)""",
        (book.scope, principal, eid, encode(data), time.time()),
    )
    db.execute(
        """DELETE FROM memory_episode WHERE scope=? AND principal=? AND seq IN (
        SELECT seq FROM memory_episode WHERE scope=? AND principal=?
        ORDER BY seq DESC LIMIT -1 OFFSET ?)""",
        (book.scope, principal, book.scope, principal, EPISODE_CAP),
    )
    return eid


def _active_directives(state):
    from .directives_loader import _profile_path, _research_settings_path

    for path in (_profile_path(), _research_settings_path()):
        if path.is_symlink() or path.parent.is_symlink():
            raise PermissionError("redirected_profile")
    return load_directives_for_node(state, "_orchestrator")


def _policy(state):
    # Re-read all authorities. Never retain their texts in the side store.
    return digest(
        [
            memory.read_section(state, memory.SECTION_GOAL),
            memory.law_digest(memory.laws(state)),
            _active_directives(state)["digests"],
        ]
    )


def _science_context(state, science_id):
    """Expose one live numerical comparison, preferring contradictions. Never persist a copy."""
    if not science_id:
        return None, {}
    from .science_graph import Graph

    seen = set()
    selected = None
    priority = {
        "counterexample": 4,
        "disputed": 4,
        "conflict": 3,
        "counterevidence": 2,
        "unclear": 1,
    }

    def observe(result):
        nonlocal selected
        seen.add(result["digest"])
        if selected is None or priority.get(result["status"], 0) > priority.get(
            selected["status"], 0
        ):
            selected = result

    version = Graph(state, read_only=True).decision_version(science_id, observe=observe)
    if not version or selected is None:
        return version, {}
    if "contract" in selected:
        review = dict(case_check=dict(selected, additional_comparisons=len(seen) - 1))
        if selected["status"] in ("disputed", "counterexample", "conflict", "counterevidence"):
            review["text_withheld"] = selected["status"]
        return version, review
    view = {
        k: selected[k]
        for k in (
            "predicate",
            "conditions",
            "status",
            "independent",
            "supports",
            "refutes",
            "mixed",
            "unclear",
            "more_evidence",
        )
    }
    view["readings"] = [
        {k: row[k] for k in ("id", "local", "n", "estimate", "direction", "uncertainty")}
        for row in selected["evidence"]
    ]
    view["additional_comparisons"] = len(seen) - 1
    view["interpretation"] = (
        "仅核验所示数值命题。逐条核对 n 和方向。不同来源结果相反会限制推广，"
        "不能单凭此否定某个来源的局部结果。交接文字未经核验。"
    )
    review = dict(evidence_check=view)
    if selected["status"] in ("disputed", "conflict", "counterevidence"):
        # An explicit read is also model input. Adding a caveat while returning
        # the original rationale let incorrect claims propagate across sessions.
        review["text_withheld"] = selected["status"]
        view["interpretation"] += " 已隔离交接原文。请依据实测重新判断。"
    return version, review


def _head(db, book, principal):
    current = db.execute(
        "SELECT revision,body FROM memory_handoff WHERE scope=? AND principal=?",
        (book.scope, principal),
    ).fetchone()
    return (current[0], json.loads(current[1])) if current else (0, {})


def _memory_id(book, principal):
    return digest(["project-v1", book.scope, principal])


def write_project(state, *, text, reason, next_step, expected_revision, science_id=None, decision_id=None):
    """Replace one bounded plan by compare-and-swap. No archived copies of free text."""
    from .memory_intent import check_proposal

    if state.node_type != "_orchestrator":
        raise PermissionError("not_the_owner")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("project_revision_required")
    if science_id is not None and not (
        isinstance(science_id, str) and re.fullmatch(r"[0-9a-f]{64}", science_id)
    ):
        raise ValueError("invalid_science_id")
    for value in (text, reason, next_step):
        if not isinstance(value, str) or not value.strip() or len(value.encode()) > 512:
            raise ValueError("short_decision_reason_and_next_step_required")
        if _SECRET.search(value) or check_proposal(value, "project") == "personal_review_required":
            raise ValueError("private_content")
    book, principal = _private_book(state, write=True)
    version, review = _science_context(state, science_id)
    if science_id and not version:
        raise ValueError("science_reference_unavailable")
    if science_id:
        review["delivery"] = (
            "仅限本人在当前工作区重读。其他项目须另获宿主授权的科学证据。"
            "有 text_withheld 时仅可恢复依据，交接原文已隔离。"
        )
    note = dict(
        decision=text.strip(),
        reason=reason.strip(),
        next_step=next_step.strip(),
        science_id=science_id,
        authority=_policy(state),
        science_version=version,
    )
    if decision_id is not None:
        from .research_decisions import dependency

        current_decision = dependency(state, decision_id)
        if not current_decision:
            raise ValueError("direction_reference_unavailable")
        note.update(decision_id=decision_id, decision_version=current_decision)
    mid = _memory_id(book, principal)
    with book.transaction(write=True) as db:
        _init(db)
        current, previous = _head(db, book, principal)
        if current != expected_revision:
            raise ValueError("stale_project_revision")
        if previous == note:
            return dict(memory_id=mid, revision=current, changed=False, **review)
        revision = current + 1
        db.execute(
            "INSERT OR REPLACE INTO memory_handoff VALUES (?,?,?,?)",
            (book.scope, principal, revision, encode(note)),
        )
        eid = _episode(
            db,
            book,
            principal,
            ["project", revision],
            kind="project",
            memory_id=mid,
            revision=revision,
        )
    return dict(memory_id=mid, revision=revision, episode_id=eid, changed=True, **review)


def forget_project(state, *, expected_revision):
    """Authenticated host action. Clear the handoff and episode index; keep a CAS tombstone."""
    book, principal = _private_book(state, write=True)
    with book.transaction(write=True) as db:
        _init(db)
        current, _ = _head(db, book, principal)
        if type(expected_revision) is not int or current != expected_revision:
            raise ValueError("stale_project_revision")
        db.execute(
            "INSERT OR REPLACE INTO memory_handoff VALUES (?,?,?,?)",
            (book.scope, principal, current + 1, "{}"),
        )
        db.execute(
            "DELETE FROM memory_episode WHERE scope=? AND principal=?", (book.scope, principal)
        )
    return current + 1


def _plan(state, book, principal, revision, body):
    view = dict(
        memory_id=_memory_id(book, principal),
        revision=revision,
        source="agent_handoff",
        effective=False,
    )
    if not body:
        return view
    if body.get("authority") != _policy(state):
        return dict(view, stale="instructions_changed")
    if "decision_id" in body:
        from .research_decisions import dependency

        current = dependency(state, body["decision_id"])
        if not current or current != body.get("decision_version"):
            return dict(view, stale="direction_review_required")
        view["decision_id"] = body["decision_id"]
    version, review = _science_context(state, body["science_id"])
    if body["science_id"] and (not version or version != body["science_version"]):
        # The old decision is no longer usable. New counterevidence can still
        # matter immediately if this principal can read the current source.
        stale = dict(view, stale="science_reference_unavailable")
        if version and review.get("text_withheld"):
            stale.update(science_id=body["science_id"], **review)
        return stale
    return dict(
        view,
        effective=True,
        **review,
        science_id=body["science_id"],
        **{
            k: None if "text_withheld" in review else body[k]
            for k in ("decision", "reason", "next_step")
        },
    )


def finish_run(state, status):
    """Best-effort executor hook. A completed run is never counted as a scientific pass."""
    try:
        if status not in _STATUS:
            return
        if getattr(state, _BOARD, None):
            state.scratchpad = ""
            state.scratchpad_revision += 1
            setattr(state, _BOARD, None)
        if (
            state.node_type == "_curator"
            or not (
                getattr(state, "project_worktree", None) or getattr(state, "_checked_run", None)
            )
            or promised_read_only(state) is not None
        ):
            return
        book, principal = _private_book(state, write=True)
        if not re.fullmatch(r"[\w-]{1,64}", state.node_type):
            return
        with book.transaction(write=True) as db:
            _init(db)
            run = digest(book.run)
            _episode(
                db,
                book,
                principal,
                ["run", run],
                kind="run",
                run=run,
                node=state.node_type,
                status=status,
                tokens_used=max(0, int(getattr(state, "tokens_used", 0))),
                tool_calls=max(0, int(getattr(state, "tool_calls_made", 0))),
            )
    except Exception as exc:
        log.debug("Episode not recorded (%s)", type(exc).__name__)


def write_working(state, text):
    if not isinstance(text, str) or len(text.encode()) > 8192:
        raise ValueError("working_note_too_long")
    identity = _run_key(state)
    result = whiteboard.write(state, text)
    setattr(state, _BOARD, identity)
    return dict(revision=result["revision"], tokens=result["tokens_used"])


def _working(state):
    if getattr(state, _BOARD, None) not in (None, _run_key(state)):
        return ""
    return getattr(state, "scratchpad", "")


def _measurements(book, db, *, model, project_only=False):
    """Stream model-attributed study decisions; do not count advisory text or self-reports."""
    from . import method_comparisons as pairs

    binding, _ = learn._bound(book, db)
    run = getattr(book.state, "_checked_run", None)
    judgment = getattr(run, "judgment", None)
    query = """
        SELECT b.*,g.body AS grant_body,a.body AS attempt,a.id AS decision_id,
            d.body AS decision,h.id AS hard,h.verdict,proof.body AS proof,
            p.body AS plan,j.body AS result
        FROM method_bindings b
        JOIN events g ON g.scope=b.scope AND g.kind='method_binding' AND g.id=b.actor
        JOIN events a ON a.scope=b.scope AND a.kind='study_attempt'
        JOIN events d ON d.scope=b.scope AND d.kind='decision' AND d.id=a.id
        LEFT JOIN method_checks h ON h.scope=b.scope AND h.actor=b.actor
            AND h.decision=a.id AND h.retired=0
        LEFT JOIN events proof ON proof.scope=b.scope AND proof.id=h.id
            AND proof.kind='procedure_check'
        LEFT JOIN events p ON p.scope=b.scope AND p.kind='judgment_plan' AND p.id=a.id
        LEFT JOIN events j ON j.scope=b.scope AND j.kind='judgment_result' AND j.id=a.id
        WHERE b.enabled=1 AND b.actor=? AND b.protocol=? AND b.cohort=?
            AND json_extract(a.body,'$.actor')=b.actor
            AND json_extract(a.body,'$.protocol')=b.protocol
    """
    args = [binding["actor"], binding["protocol"], binding["cohort"]]
    if project_only:
        query += " AND b.scope=?"
        args.append(book.scope)
    else:
        query += " AND json_extract(a.body,'$.memory_model')=?"
        args.append(model)
    for row in db.execute(query, args):
        spec = learn._validated_binding(row, row["grant_body"])
        if book.state.node_type not in spec["nodes"]:
            continue
        event = json.loads(row["attempt"])
        decision = json.loads(row["decision"])
        if digest(decision) != event["answer"]["digest"] or decision["run"] != event["run"]:
            raise ValueError("decision_changed")
        verdict, score, gain = None, None, None
        if row["hard"]:
            if judgment or event["mode"]:
                continue
            proof = json.loads(row["proof"])
            if (
                digest(proof) != row["hard"]
                or proof["actor"] != binding["actor"]
                or proof["decision"] != row["decision_id"]
                or proof["verdict"] != row["verdict"]
                or proof["protocol"] != binding["protocol"]
                or encode(proof["choice"]) != decision["choice"]
            ):
                raise ValueError("invalid_hard_check")
            verdict = proof["verdict"]
        elif row["result"] and row["plan"]:
            plan = json.loads(row["plan"])
            result = json.loads(row["result"])
            if not project_only and (not judgment or plan["stratum"] != judgment.stratum()):
                continue
            if digest(plan) != result["plan"] or result["plan"] not in decision["refs"]:
                raise ValueError("judgment_changed")
            current = db.execute(
                """SELECT c.*,e.body,? AS protocol
                FROM method_comparisons c JOIN events e ON e.scope=c.scope
                AND e.kind='method_comparison' AND e.id=c.id
                WHERE c.scope=? AND c.actor=? AND c.decision=? AND c.retired=0 ORDER BY c.id""",
                (binding["protocol"], row["scope"], binding["actor"], row["decision_id"]),
            ).fetchall()
            if not current or result["pairs"] != [r["id"] for r in current]:
                continue
            losses = {}
            for r in current:
                pair = pairs._check(r)
                if (
                    pair["output"] != result["output"]
                    or encode(pair["choice"]) != decision["choice"]
                ):
                    raise ValueError("invalid_comparison")
                selected = next(iter(pair["choice"].values()))
                losses[selected] = pair["loss"]
                losses[pair["baseline"]] = pair["baseline_loss"]
            if digest(losses) != result["losses"]:
                raise ValueError("losses_changed")
            from .scientific_judgment import _gain

            score = (plan["probability"] - int(losses[selected] == min(losses.values()))) ** 2
            gain = _gain(losses, plan["local"], selected, result["uncertainty"])
            if score != result["brier"] or gain != result["gain_over_local"]:
                raise ValueError("calibration_changed")
            verdict = "judgment"
        if verdict:
            yield dict(
                run=digest(event["run"]),
                source=spec["lineage"],
                verdict=verdict,
                score=score,
                gain=gain,
            )


def self_assessment(state):
    """Bound observations only. Attempts, origins and genuinely scored decisions differ."""
    try:
        model = measurement_origin(state).get("memory_model")
        if not model:
            return dict(status="unavailable", attempts=0, reason="no_observed_model")
        book, _ = _private_book(state)
        if not book.path.is_file():
            return dict(status="unavailable", attempts=0, reason="no_bound_protocol")
        with book.transaction() as db:
            db.execute("BEGIN")
            binding, spec = learn._bound(book, db)
            if state.node_type not in spec["nodes"]:
                raise PermissionError("node_not_granted")
            rows = list(_measurements(book, db, model=model))
        counts = Counter(r["verdict"] for r in rows)
        calibrated = [r for r in rows if r["score"] is not None]
        return dict(
            status="ok",
            model=model,
            protocol=binding["protocol"],
            attempts=len(rows),
            lineages=len({r["source"] for r in rows}),
            hard_pass=counts["pass"],
            hard_fail=counts["fail"],
            unknown=counts["unknown"],
            calibrated=len(calibrated),
            brier=fmean(x["score"] for x in calibrated) if calibrated else None,
            mean_gain_over_local=fmean(x["gain"] for x in calibrated) if calibrated else None,
        )
    except Exception as exc:
        log.debug("Model assessment unavailable (%s)", type(exc).__name__)
        return dict(status="unavailable", attempts=0, reason="no_verified_protocol")


def _recent(db, book, principal, limit, run_only):
    rows = db.execute(
        """SELECT id,body,stamp FROM memory_episode WHERE scope=? AND principal=?
                        AND (?=0 OR json_extract(body,'$.kind')='run')
                        ORDER BY seq DESC LIMIT ?""",
        (book.scope, principal, run_only, limit),
    ).fetchall()
    return [dict(episode_id=r[0], recorded_at=r[2], **json.loads(r[1])) for r in rows]


def _history(state, limit=0, *, run_only=False):
    book, principal = _private_book(state)
    revision, body, recent = 0, {}, []
    if book.path.is_file():
        with book.transaction() as db:
            db.execute("BEGIN")
            if _exists(db):
                revision, body = _head(db, book, principal)
                if limit:
                    recent = _recent(db, book, principal, limit, run_only)
    plan = _plan(state, book, principal, revision, body)
    for r in recent:
        if r["kind"] == "project":
            r["current"] = r["revision"] == revision and plan["effective"]
            if r["current"]:
                for key in ("evidence_check", "case_check", "text_withheld"):
                    if key in plan:
                        r[key] = plan[key]
                r.update({k: plan[k] for k in ("decision", "reason", "next_step", "science_id")})
    return plan, recent


def episodes(state):
    plan, recent = _history(state, limit=12)
    book, _ = _private_book(state)
    checks = {}
    if recent and book.path.is_file():
        try:
            with book.transaction() as db:
                db.execute("BEGIN")
                for m in _measurements(book, db, model=None, project_only=True):
                    checks.setdefault(m["run"], Counter())[m["verdict"]] += 1
        except Exception as exc:
            checks = {}
            log.debug("Episode measurements unavailable (%s)", type(exc).__name__)
    for r in recent:
        if r["kind"] == "run":
            marks = checks.get(r["run"], {})
            r["measurements"] = dict(marks)
            r["next_step"] = (
                "核对失败原因和复测条件"
                if marks.get("fail")
                else "检查中断点和未完成工作"
                if r["status"] != "completed"
                else "按当前委托核实交付，不把流程完成当作研究结论"
            )
    return dict(items=recent, memory_id=plan["memory_id"], retention=EPISODE_CAP)


def recall(state, section, offset=0, limit=4000):
    if section == "user":
        if state.node_type != "_orchestrator":
            raise PermissionError("not_the_owner")
        if getattr(state, "tenant_id", None) and not getattr(state, "actor_id", None):
            raise PermissionError("actor_required")
        user_id = os.getenv("HARNESS_FRAMEWORK_USER_ID")
        if user_id and getattr(state, "actor_id", None) not in (None, user_id):
            raise PermissionError("not_the_owner")
        active = _active_directives(state)
        text = active["profile"] or ""
        data = dict(revision=active["digests"]["personal"], source="active_profile")
    elif section == "working":
        text = _working(state)
        data = dict(revision=getattr(state, "scratchpad_revision", 0))
    elif section == "self":
        return self_assessment(state)
    elif section == "project":
        plan, recent = _history(state, limit=1, run_only=True)
        latest = next((r for r in recent if r["kind"] == "run"), None)
        if latest:
            plan["last_run"] = {
                k: latest[k] for k in ("status", "node", "episode_id", "recorded_at")
            }
        return plan
    elif section == "episodes":
        return episodes(state)
    else:
        raise ValueError("unknown_memory_section")
    page = text[offset : offset + limit]
    end = offset + len(page)
    return dict(
        **data, text=page, total_chars=len(text), next_offset=end if end < len(text) else None
    )


def _numerical_brief(plan):
    check = plan["evidence_check"]
    # Do not replay a model's account of a disagreement as if it were a measurement.
    signals = {
        "science_id": plan["science_id"],
        "status": check["status"],
        "predicate": check["predicate"],
        "conditions": check["conditions"],
        "independent": check["independent"],
        "readings": [
            {k: r[k] for k in ("local", "n", "estimate", "direction")}
            for r in check["readings"][:2]
        ],
        "more": check["more_evidence"] + max(0, len(check["readings"]) - 2),
        "other_tests": check["additional_comparisons"],
    }
    if check["status"] == "conditional" and not signals["other_tests"]:
        candidate = dict(signals, proposed_decision=plan["decision"])
        if len(encode(candidate).encode()) <= 680:
            signals = candidate
    details = encode(signals)
    if len(details.encode()) > 680:
        details = encode(dict(science_id=plan["science_id"], status=check["status"],
                              independent=check["independent"], refutes=check["refutes"],
                              conditions_withheld=True))
    return (
        details
        + " "
        + check["interpretation"]
        + " 仅据当前获得的条件和依据判断，节选不完整时须先复核。"
    )


def briefing(state):
    """Smallest useful signal. The caller frames it as data and enforces the final budget."""
    if getattr(state, "node_type", None) == "_curator" or not getattr(
        state, "project_worktree", None
    ):
        return []
    try:
        plan, recent = _history(state, limit=1)
        rows = []
        expired = "旧交接已失效。" if plan.get("stale") else ""
        if "case_check" in plan:
            check = plan["case_check"]
            info = encode({k: check[k] for k in ("status", "independent", "limit")})
            rows.append(
                dict(
                    id="handoff",
                    content=expired + info + " 先复核当前条件与未决问题。",
                    contested=bool(plan.get("text_withheld")),
                )
            )
        elif "evidence_check" in plan:
            rows.append(dict(id="handoff", content=expired + _numerical_brief(plan),
                             contested=bool(plan.get("text_withheld"))))
        elif plan["effective"]:
            summary = encode(
                {k: plan[k] for k in ("decision", "reason", "next_step", "science_id", "revision")}
            )
            if len(summary.encode()) > 820:
                summary = "交接较长，未展示全部条件。先核实当前项目交接再使用。"
            rows.append(dict(id="handoff", content="历史计划，仅供复核。" + summary))
        elif plan.get("stale"):
            rows.append(dict(id="handoff", content="旧交接已失效，请重查当前约定与科学依据。"))
        if recent and recent[0]["kind"] == "run" and recent[0]["status"] != "completed":
            rows.append(dict(id="episode", content="前次流程未完成。检查本次范围和未完成步骤。"))
        return rows
    except Exception as exc:
        log.debug("Continuity briefing unavailable (%s)", type(exc).__name__)
        return []


def tool_error(exc):
    """Do not leak a path, user data or raw exception text into model context."""
    code = str(exc) if isinstance(exc, (ValueError, PermissionError)) else ""
    if not re.fullmatch(r"[a-z_]{3,64}", code):
        code = "continuity_unavailable"
    if code == "short_decision_reason_and_next_step_required":
        return dict(
            status="error",
            code=code,
            error="text、reason、next_step 各须为非空短句，每项至多 512 UTF-8 字节。",
        )
    return dict(status="error", code=code, error="无法核验这一记忆操作，请核对权限、版本或输入。")
