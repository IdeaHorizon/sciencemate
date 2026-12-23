"""Compatibility for a saved research mandate from an older platform.

Never create a mandate, select a scientific workflow or call a model here.
Old control revisions still protect pauses, amendments, cards and budgets.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from core import resource_budget
from core.kb_history import atomic_write
from core.research_deadline import closing, remaining
from core.secrets import redact

# The main loop's routed revision is checkpointed. A concurrent reply sees
# its own prompt and must never acknowledge new constraints for the main loop.
_reply_context = ContextVar("science_reply_context", default=None)


@contextmanager
def reply_tools(state, version):
    token = _reply_context.set((state, version))
    try:
        yield
    finally:
        _reply_context.reset(token)


def _now():
    return datetime.now(UTC).isoformat()


def _bytes(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False).encode()


def active_mandate(state):
    """A child shares its live coordinator's original instructions, never another turn's file."""
    owner = state
    while owner is not None and getattr(owner, "session_id", None) == getattr(state, "session_id", None):
        if control := getattr(owner, "science_goal", None):
            return control if control.engaged else None
        parent = getattr(getattr(owner, "execution", None), "parent", None)
        owner = getattr(parent, "owner_state", None)
    return None


class ScienceGoal:
    def __init__(self, state, directory: Path):
        self.state = state
        self.path = directory / "science_goal.json"
        self.data = dict(session_id=state.session_id, goal_id="", revision=-1, goal="", status="off")
        self.engaged = False
        self.owner = ""
        self.pending_card = None
        self.enabled = False
        if self.path.is_symlink():
            raise ValueError("Invalid science checkpoint path")
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if saved.get("session_id") != state.session_id:
                raise ValueError("Science checkpoint belongs to another session")
            self.data = saved

    def _save(self, event):
        data = self.data
        data.update(updated_at=_now(), remaining_seconds=remaining(self.state),
                    resource_usage=resource_budget.usage(self.state))
        atomic_write(self.path, _bytes(data))
        self.state.append_transcript(
            event, goal_id=data["goal_id"], revision=data["revision"], status=data["status"],
            reason=data["reason"][:500],
        )

    def declare(self, control):
        """Apply a host revision, including live pause while a model call is in flight."""
        if not isinstance(control, dict):
            raise ValueError("Invalid science goal")
        key, rev = control.get("goal_id"), control.get("revision")
        edits = control.get("amendments", [])
        if (not isinstance(key, str) or not key or len(key) > 128
                or type(rev) is not int or rev <= 0
                or type(control.get("enabled")) is not bool
                or not isinstance(edits, list) or any(
                    not isinstance(e, dict) or not isinstance(e.get("text"), str)
                    or not e["text"].strip() for e in edits)):
            raise ValueError("Invalid science goal control")
        d = self.data
        if not d["goal"] or d["goal_id"] != key or rev < d["revision"]:
            return False
        self.enabled = enabled = control["enabled"] and not control.get("ended")
        if rev == d["revision"]:
            return True
        changed = redact(edits) != d.get("amendments", [])
        d.update(revision=rev, amendments=redact(edits))
        if control.get("ended"):
            d.update(status="ended", reason="目标已结束，保留研究记录。", next_step="")
        elif d["status"] not in {"completed", "ended"}:
            if not enabled and control.get("switch_off"):
                # Return ownership to the ordinary conversation. Disabling the
                # enhancement must not cancel a turn or strand its decision card.
                self.engaged = False
                self.pending_card = None
                d.update(status="paused", reason="已解除旧目标的关联，保留研究记录。")
            elif not enabled:
                d.update(status="paused", reason="已暂停原研究目标，保留当前进度。")
            elif changed or d["status"] in {"paused", "blocked", "running"}:
                # Control revisions express the user's preference. Only the execution
                # owning this goal may publish that work is actually in progress.
                active = self.engaged and self.owner == key and d["status"] == "running"
                d.update(status="running" if active else "ready",
                         reason=("目标已修订，重新核对相关证据。" if active else
                                 "已保留研究目标，等待在对话中接续。"))
                if changed:
                    d["next_step"] = "重新核对用户修订与现有方案、计划和实验的关系。"
        self._save("science_goal_control")
        return True

    def begin(self, control, op, system=False):
        """Bind a single physical dispatch. A sync must never bind an older queued message."""
        self.engaged = False
        self.delivery = None
        d = self.data
        if not control:
            return
        resume = control.get("resume") is True
        # Chat already serialized and deduplicated this user action by predecessor.
        # It can recur after another stop without changing the switch revision.
        continuing = control.get("continue_previous") is True
        if not self.enabled or d["status"] in {"completed", "ended"}:
            if resume or continuing:
                raise ValueError("Science goal is no longer active")
            return
        if (control.get("goal_id"), control.get("revision")) != (d["goal_id"], d["revision"]):
            if system or continuing:
                raise ValueError("Superseded science continuation")
            return
        can_run = control.get("allow_continuation") is True
        if resume and (not system or not d["goal"] or not can_run or op != "run_unattended"
                       or d.get("last_resume_revision") == d["revision"]):
            raise ValueError("Cannot resume without an authorized existing science goal")
        if continuing and (system or not d["goal"] or not can_run or op != "run_unattended"):
            raise ValueError("Cannot continue without an authorized existing science goal")
        if not can_run or op not in {"run_unattended", "answer"}:
            return
        human = op == "run_unattended" and not system and control.get("allow_intake") is True
        answering = op == "answer" and self.pending_card and self.pending_card[0] == d["goal_id"]
        if resume or continuing or ((human or answering) and d["status"] == "ready"):
            if resume:
                d["last_resume_revision"] = d["revision"]
            d.update(status="running",
                     reason="恢复研究，先核对已有工作及剩余预算。")
            self._save("science_goal_resumed")
        self.engaged = d["status"] == "running" and bool(system or continuing or answering or human)
        self.owner = d["goal_id"]
        # A resume cannot extend an earlier research deadline.
        original = d.get("research_deadline")
        if self.engaged and original:
            current = self.state.research_deadline
            if current is None or datetime.fromisoformat(original["closeout_at"]) < (
                    datetime.fromisoformat(current["closeout_at"])):
                self.state.research_deadline = original

    @property
    def halted(self):
        return self.engaged and (
            self.data["goal_id"] != self.owner or not self.enabled
            or self.data["status"] in {"paused", "ended", "blocked"})

    @property
    def running(self):
        return (self.engaged and not self.halted
                and self.data["status"] == "running")

    def status(self):
        return {k: self.data[k] for k in ("goal_id", "revision", "status", "reason")}

    @property
    def context_version(self):
        return (self.data["revision"], len(self.data.get("followups", ())))

    def prompt_snapshot(self):
        """Capture instructions and their version together before awaiting the model."""
        return self.context_version, self.guidance()

    @property
    def needs_refresh(self):
        reply = _reply_context.get()
        version = (reply[1] if reply and reply[0] is self.state
                   else self.state.hook_state.get("_routed_science_revision"))
        return self.running and version != self.context_version

    def note_input(self, text):
        """Keep subsequent human constraints separate from design and automated turns."""
        if self.running and text.strip():
            self.data.setdefault("followups", []).append(
                dict(text=redact(text), at=_now(), revision=self.data["revision"]))
            self._save("science_goal_followup")

    def guidance(self):
        """Restore user instructions only. A past model plan is historical evidence."""
        if not self.running:
            return ""
        instructions = {key: self.data.get(key) for key in ("goal", "amendments", "followups")}
        return ("用户原委托、修订与后续对话。按最新要求执行，进度询问不改变委托。"
                + json.dumps(instructions, ensure_ascii=False))

    def stop_turn(self):
        if self.running:
            self.data.update(status="paused", reason="本轮已停止，研究进度已保留。")
            self._save("science_goal_paused")

    def block(self, reason):
        if self.running:
            self.data.update(status="blocked", reason=reason)
            self._save("science_goal_blocked")

    def finish(self, result, *, bounded):
        """A worker reply and a completed research goal are separate facts."""
        self.pending_card = (
            (self.owner, result["pause_id"])
            if result.get("pause_id") and self.data["goal"] else None
        )
        if result.get("status") == "paused" or result.get("dialogue_only"):
            return  # Keep the existing permission/decision card intact.
        if self.data["goal_id"] != self.owner:
            result.update(status="incomplete", final_text="原研究目标已结束。")
            return
        if self.running:
            if closing(self.state):
                reason = "原研究时限已到，保留已有进展。"
            elif self.state.hook_state.get("_unconfirmed_tool_calls"):
                reason = "存在未确认的执行结果，核对原作业前不会重复提交。"
            elif result.get("status") == "completed" and self._verified_delivery():
                self.data.update(status="completed", reason="已核验本次整稿和同版独审记录。未对外投稿。", next_step="")
                self._save("science_goal_completed")
                return
            elif bounded:
                reason = "本次续轮已达上限，原目标尚未完成。"
            else:
                reason = "本次执行已结束，尚未核实原目标的整稿及独审交付。"
            self.block(reason)
        if self.data["status"] in {"blocked", "paused", "ended"}:
            if result.get("status") == "completed":
                result["status"] = "incomplete"
            note = self.data["reason"]
            text = result.get("final_text") or ""
            if note and note not in text:
                result["final_text"] = f"{text}\n\n{note}".strip()

    def observe(self, papers, scope):
        target = self.data.get("target_manuscript_id")
        matches = [p for p in papers if not target or p["manuscript"]["artifact_id"] == target]
        self.delivery = None
        if len(matches) == 1 and matches[0]["checks_complete"]:
            paper = matches[0]
            self.delivery = dict(scope=scope, manuscript_id=paper["manuscript"]["artifact_id"],
                                 binding=paper["binding"], fingerprint=paper["fingerprint"])

    def _verified_delivery(self):
        from core.science_evidence import collect_science_evidence
        from core.study_feedback import available_goal_digest

        pin = self.delivery
        target = self.data.get("target_manuscript_id")
        if (not pin or (target and pin["manuscript_id"] != target)
                or not pin["scope"] or pin["scope"] != available_goal_digest(self.state)
                or pin["binding"] == self.data.get("unrelated_binding")):
            return False
        facts = collect_science_evidence(self.state, manuscript_id=pin["manuscript_id"])
        if not (facts["ready"] and facts["review_id"] and facts["binding"] == pin["binding"]
                and facts["fingerprint"] == pin["fingerprint"]):
            return False
        self.data.update(manuscript_id=facts["manuscript_id"], review_id=facts["review_id"],
                         formal_plan=facts["plan"], gaps=[])
        return True
