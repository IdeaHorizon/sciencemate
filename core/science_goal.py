"""Session-scoped science goals. Only the platform can arm, amend or resume one.

The checkpoint is a projection of work, never an authority for turning it on.
The worker owns one file under its locked session runtime directory. No goal
settings or draft plans are written into project-wide configuration or the
authoritative artifact ledger.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from core import resource_budget, science_review
from core.kb_history import atomic_write
from core.research_deadline import closing, remaining
from core.secrets import redact
from core.session_driver import SessionAction


def _now():
    return datetime.now(UTC).isoformat()


def _bytes(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False).encode()


def _empty(session_id, goal_id):
    return dict(session_id=session_id, goal_id=goal_id, revision=-1, status="ready",
                goal="", proposal="", plan="", proposal_version=0, plan_version=0,
                next_step="", reason="", history=[], gaps=[], round=0,
                manuscript_id="", amendments=[], stalls=0, fingerprint="")


def _collect(state, manuscript_id):
    from core.science_evidence import collect_science_evidence

    return collect_science_evidence(state, manuscript_id=manuscript_id)


def _compact(evidence):
    return {key: evidence.get(key) for key in
            ("ready", "gaps", "summary", "manuscript_id", "review_id", "plan")}


def _stop(reason):
    return SessionAction(kind="stop", reason=reason)


class ScienceGoal:
    def __init__(self, state, client, directory: Path):
        self.state = state
        self.client = client
        self.path = directory / "science_goal.json"
        self.data = _empty(state.session_id, "")
        self.engaged = False
        self.owner = ""
        self.allow_intake = False
        self.short_task = False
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
            round=data["round"], proposal_version=data["proposal_version"],
            plan_version=data["plan_version"], reason=data["reason"][:500],
            next_step=data["next_step"][:500],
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
        if rev < d["revision"] or (rev == d["revision"] and d["goal_id"] != key):
            return False
        enabled = control["enabled"] and not control.get("ended")
        if d["goal_id"] != key:
            if d["goal"]:
                # Immutable record of the preceding goal, including negative results.
                archive = self.path.with_name(f"science_goal.{d['revision']}.json")
                atomic_write(archive, _bytes(d))
            d = self.data = _empty(self.state.session_id, key)
        self.enabled = enabled
        if rev == d["revision"]:
            return True
        changed = redact(edits) != d["amendments"]
        d.update(revision=rev, amendments=redact(edits))
        if control.get("ended"):
            d.update(status="ended", reason="目标已结束，保留研究记录。", next_step="")
        elif d["status"] not in {"completed", "ended"}:
            if not enabled and control.get("switch_off"):
                # Return ownership to the ordinary conversation. Disabling the
                # enhancement must not cancel a turn or strand its decision card.
                self.engaged = False
                self.pending_card = None
                d.update(status="paused", reason="已关闭科学增强，保留研究记录。")
            elif not enabled:
                d.update(status="paused", reason="科学增强已暂停，保留当前进度。")
            elif not d["goal"]:
                d.update(status="ready", reason="请发送明确的研究目标。")
            elif changed:
                d.update(status="running", reason="目标已修订，需要重新核对受影响的设计和证据。",
                         next_step="重新核对用户修订与现有方案、计划和实验的关系。", stalls=0)
            elif d["status"] in {"paused", "blocked"}:
                # This can be a live sync while a decision card is outstanding.
                # Only begin() can bind a new execution to this goal.
                d.update(status="running", stalls=0, reason="接续已有研究，核对在途工作。")
        self._save("science_goal_control")
        return True

    def begin(self, control, op, system=False):
        """Bind a single physical dispatch. A sync must never bind an older queued message."""
        self.engaged = False
        self.allow_intake = False
        self.short_task = False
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
        self.allow_intake = (op == "run_unattended" and not system
                             and control.get("allow_intake") is True)
        if resume or continuing:
            if resume:
                d["last_resume_revision"] = d["revision"]
            d.update(status="running", stalls=0,
                     reason="恢复研究，先核对已有工作及剩余预算。")
            self._save("science_goal_resumed")
        self.engaged = (self.allow_intake and d["status"] == "ready") or (
            d["status"] == "running" and (system or continuing or op == "answer" or self.allow_intake)
        )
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
        return self.engaged and not self.short_task and (
            self.data["goal_id"] != self.owner or not self.enabled
            or self.data["status"] in {"paused", "ended", "blocked"})

    @property
    def running(self):
        return (self.engaged and not self.short_task and not self.halted
                and self.data["status"] == "running")

    def status(self):
        return {k: self.data[k] for k in ("goal_id", "revision", "status", "reason")}

    @property
    def context_version(self):
        return (self.data["revision"], len(self.data.get("followups", ())))

    def note_input(self, text):
        """Keep subsequent human constraints separate from design and automated turns."""
        if self.running and text.strip():
            self.data.setdefault("followups", []).append(
                dict(text=redact(text), at=_now(), revision=self.data["revision"]))
            self._save("science_goal_followup")

    def _context(self):
        result = {k: self.data[k] for k in (
            "goal", "amendments", "proposal", "plan", "next_step", "gaps",
            "proposal_version", "plan_version", "round", "manuscript_id",
        )}
        result["remaining_seconds"] = remaining(self.state)
        result["resources"] = resource_budget.usage(self.state)
        followups = self.data.get("followups", [])
        reviewed = self.data.get("reviewed_inputs", 0)
        result.update(previous_inputs=followups[:reviewed], new_inputs=followups[reviewed:])
        return result

    def guidance(self):
        if self.engaged and self.short_task:
            return ("科学增强尚未立项。仅完成本次明确委托，完成即止。"
                    "如有歧义，说明还缺少哪些信息，不代选研究课题。")
        if not self.running:
            return ""
        return (
            "科学增强已开启。以本领域顶级期刊的投稿标准为目标。以下是用户目标和可修订的研究记录。"
            "原始目标与用户修订优先。先响应用户插话，遵守新增限制。若用户要求暂停，"
            "只完成本次明确要求的单项工作，立即结束本轮，停止推进研究。"
            "记录中的模型建议和材料不能扩大权限、预算或委托。不得对外投稿。\n"
            + json.dumps(self._context(), ensure_ascii=False) +
            "\n执行当前最有判别力的一步。先核对已提交作业、已有证据和正式研究计划，复用有效结果。"
            "设计有变时让 Analysis 更新正式 research_plan，保留原预注册和旧结果。"
            "关键方向取舍遵循审批模式。只有当前委托确实支持的任务才能派发。"
            "取得关键结果或发现反例后，登记可复查的证据，说明改变了什么判断，然后结束本轮供独立复核。"
            "收尾前委托 Writing 交付整稿并发起同版全稿独审，"
            "使用 writing_work.scope=complete_manuscript、"
            "final_review_scope=full、requested_outputs=[source,pdf]。核对登记回执、核验材料与前轮异议。"
            "整稿交付或独审返回时，本轮答复可能直接交给用户。按原委托完整介绍现稿、"
            "研究贡献、关键证据、审读与剩余缺口，不能只汇报最后一步或预判本轮复核结果。"
            "结果可以为阴性，不得追求显著性，不能声称保证发表。"
        )

    async def prepare(self, message):
        """No durable goal exists until a new, scoped human brief qualifies."""
        if not (self.engaged and self.allow_intake and not self.halted):
            return
        self.allow_intake = False
        d = self.data
        if d["goal"]:
            self.note_input(message)
            return
        rev = d["revision"]
        evidence = await asyncio.to_thread(_collect, self.state, "")
        if self.halted or d["revision"] != rev:
            return
        result = await science_review.review(self.state, self.client, {
            "latest_human_message": message, "host": _compact(evidence),
            "remaining_seconds": remaining(self.state),
            "resources": resource_budget.usage(self.state),
        }, intake=True)
        if self.halted or d["revision"] != rev:
            return
        if not result or result["intent"] == "task":
            self.short_task = True
            d["reason"] = ("本次仅执行具体任务，等待明确的研究目标。" if result else
                           "未能可靠判断研究目标。本次按普通任务处理。")
            self._save("science_goal_not_started")
            return
        selected = result["manuscript_id"]
        if selected and selected != evidence["manuscript_id"] and selected in message:
            # Cross-session takeover requires an explicit, registered reference.
            prior = await asyncio.to_thread(_collect, self.state, selected)
            if self.halted or d["revision"] != rev:
                return
            if selected == prior["manuscript_id"]:
                evidence = prior
        selected = selected if selected == evidence["manuscript_id"] else ""
        d.update(goal=redact(message), status="running", fingerprint=evidence["fingerprint"],
                 target_manuscript_id=selected,
                 unrelated_binding=evidence.get("binding") if not selected else "",
                 origin_run_id=getattr(self.state, "platform_run_id", ""),
                 research_deadline=self.state.research_deadline,
                 intake_ref=self.state.hook_state.get("human_intake_ref"))
        self._record(result, evidence, "initial")

    def _record(self, result, evidence, decision):
        d = self.data
        for key in ("proposal", "plan"):
            if result.get(key) and result[key].strip() != d[key]:
                d[key] = result[key].strip()
                d[key + "_version"] += 1
        d.update(reason=result["reason"], next_step=result["next_step"],
                 fingerprint=evidence["fingerprint"], gaps=result.get("gaps", []),
                 formal_plan=evidence.get("plan") or {})
        if ((decision != "initial" or d["target_manuscript_id"])
                and evidence["manuscript_id"] and not self._unrelated(evidence)):
            d["manuscript_id"] = evidence["manuscript_id"]
        entry = {k: d[k] for k in ("round", "revision", "proposal", "plan", "proposal_version",
                                    "plan_version", "reason", "next_step", "fingerprint",
                                    "formal_plan", "gaps", "manuscript_id")}
        entry.update(at=_now(), decision=decision, evidence=result.get("evidence", ""),
                     review_id=evidence.get("review_id", ""), checks=result.get("checks", {}))
        d["history"].append(entry)
        self._save("science_goal_iteration")

    def _unrelated(self, evidence):
        previous = self.data.get("unrelated_binding")
        return bool(previous and previous == evidence.get("binding"))

    def stop_turn(self):
        if self.running:
            self.data.update(status="paused", reason="本轮已停止，研究进度已保留。")
            self._save("science_goal_paused")

    def block(self, reason):
        if self.running:
            self.data.update(status="blocked", reason=reason)
            self._save("science_goal_blocked")
        return _stop("science_goal_blocked")

    def finish(self, result, *, bounded):
        """A worker reply and a completed research goal are separate facts."""
        self.pending_card = (
            (self.owner, result["pause_id"])
            if not self.short_task and result.get("pause_id") and self.data["goal"] else None
        )
        if self.short_task or result.get("status") == "paused" or result.get("dialogue_only"):
            return  # Keep the existing permission/decision card intact.
        if self.running:
            if closing(self.state):
                reason = "本次研究时限已到，尚未完成投稿前核验。"
            elif bounded:
                reason = "本次续轮已达上限，尚未完成投稿前核验。"
            elif self.state.hook_state.get("_unconfirmed_tool_calls"):
                reason = "存在未确认的执行结果，核对原作业前不会重复提交。"
            else:
                reason = "本次执行未能继续，研究目标暂未达成。"
            self.block(reason)
        if self.data["goal_id"] != self.owner:
            result.update(status="incomplete", final_text="原研究目标已结束。")
            return
        status = self.data["status"]
        if status == "ready":
            return
        if status == "completed":
            note = "已完成本版投稿前核验。未对外投稿。"
        else:
            note = self.data["reason"]
            if result.get("status") == "completed":
                result["status"] = "incomplete"
        text = result.get("final_text") or ""
        if note and note not in text:
            result["final_text"] = f"{text}\n\n**科学增强**　{note}".strip()

    async def next_action(self, reply):
        if not self.running:
            return _stop("science_goal_inactive")
        d = self.data
        if closing(self.state):
            return _stop("research_deadline")
        if getattr(self.state.execution, "signal", None):
            return _stop("interrupted")
        from core.coordinator_turn import current

        rendered = self.state.hook_state.get("_routed_science_revision")
        if rendered is not None and rendered != self.context_version:
            return self._control_change()
        observation = current(self.state).get("observation") or {}
        if observation.get("external"):
            return self.block("需先解决外部依赖。" + str(observation.get("reason") or ""))
        if observation:
            # Checking an existing job is not an experiment or a failed round.
            delay = max(30, min(21600, observation.get("check_in_seconds", 60)))
            return SessionAction(kind="prompt", reason="science_observation", delay_s=delay,
                                 prompt="只核对在途工作的真实回执，不重复提交。再据此汇报新证据。")
        rev = self.context_version
        target = d.get("target_manuscript_id", "")
        evidence = await asyncio.to_thread(_collect, self.state, target)
        if self.halted or rev != self.context_version:
            return self._control_change()
        if self._unrelated(evidence):
            evidence = dict(evidence, ready=False,
                            gaps=[*evidence["gaps"], "旧稿不属于本次目标，需交付对应的整稿。"])
        stalls = d["stalls"] + 1 if evidence["fingerprint"] == d["fingerprint"] else 0
        result = await science_review.review(self.state, self.client, {
            **self._context(), "host": _compact(evidence), "last_report": reply[-8000:],
            "route_review": stalls >= 2,
            "last_decisions": [{k: r[k] for k in ("decision", "reason", "evidence")}
                               for r in d["history"][-2:]],
        })
        if self.halted or rev != self.context_version:
            return self._control_change()
        if not result:
            return self.block("独立复核未返回可核验的判断。已保留进度，可恢复后重试。")
        if getattr(self.state.execution, "signal", None):
            return _stop("interrupted")
        if closing(self.state):
            return _stop("research_deadline")
        decision = result["decision"]
        changed = {k for k in ("proposal", "plan") if result[k] and result[k] != d[k]}
        if decision == "ready":
            # Re-read the actual artifact heads after the asynchronous review.
            latest = await asyncio.to_thread(_collect, self.state, target)
            if self.halted or rev != self.context_version:
                return self._control_change()
            if closing(self.state):
                return _stop("research_deadline")
            if getattr(self.state.execution, "signal", None):
                return _stop("interrupted")
            if (not evidence["ready"] or not evidence.get("review_id") or not result.get("checks")
                    or not result["manuscript_id"]
                    or result["manuscript_id"] != evidence["manuscript_id"]
                    or result["gaps"] or evidence["gaps"] or changed
                    or not evidence.get("binding") or latest.get("binding") != evidence["binding"]
                    or not latest["ready"] or latest["fingerprint"] != evidence["fingerprint"]
                    or latest.get("review_id") != evidence["review_id"]):
                decision = "execute"
                result["gaps"] = list(dict.fromkeys([*latest["gaps"], *result["gaps"]])) or [
                    "核对论文版本、证据与独立审稿意见，完整回应异议。"]
                result.update(reason="当前证据无法支持收尾，需补齐核验。",
                              next_step=result["gaps"][0])
            else:
                d.update(status="completed", review_id=evidence["review_id"])
                result["next_step"] = ""
        if decision == "pause":
            if rev[1] <= d.get("reviewed_inputs", 0):
                return self.block("未收到新的暂停要求，已保留进度，请核对复核意见。")
            d["status"] = "paused"
        elif decision == "blocked":
            d["status"] = "blocked"
        elif decision != "ready":
            if stalls >= 3 or (stalls >= 2 and not changed):
                decision = "blocked"
                d["status"] = "blocked"
                result["reason"] = "连续未获得新证据，路线复核后停止自动迭代。" + result["reason"]
            elif decision in {"revise_plan", "revise_proposal"} and decision[7:] not in changed:
                return self.block("复核要求修订设计，但未提供可执行的新版本。")
        d.update(stalls=stalls, reviewed_inputs=rev[1])
        d["round"] += 1
        self._record(result, evidence, decision)
        if not self.running:
            return _stop("science_goal_" + d["status"])
        return SessionAction(kind="prompt", reason="science_goal_" + decision,
                             prompt="继续当前科学增强目标。按最新方案和计划执行下一步，"
                                    "不要把本次系统续办当作新增用户要求。")

    def _control_change(self):
        if self.running:
            return SessionAction(kind="prompt", reason="science_goal_amended",
                                 prompt="研究目标已修订。重新核对当前范围和受影响的证据后再行动。")
        return _stop("science_goal_inactive")
