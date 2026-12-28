"""Report and navigation from the same delivery frozen in clean_results.

No directory walk, command replay or new acceptance criteria. Only an explicit
request can attach the text of one identity-checked authored report.
"""
from collections import Counter
from pathlib import Path
import re

from core import secrets
from . import content_verification, finish_findings, report_support
from .claim_evidence import _inline, unresolved_preview


_OUTCOME = {"success": "成功", "partial": "部分交付", "failed": "失败",
            "blocked": "受阻", "cancelled": "已取消"}
_TOOLS = {"safe_run_bash": "Shell", "safe_execute_python": "Python", "safe_write_file": "写文件",
          "fetch_resource": "资源获取", "finish.check": "收尾检查"}
_JOB_STATE = {"intent": "提交意向", "submitted": "已提交，终态未确认", "unknown": "状态未知",
              "absent": "确认未入队"}


def _report_text(state, declaration, check, retained):
    """Reuse the selected original if the same checked object has both roles."""
    if Path((check.get("evidence") or {}).get("path") or "").suffix.lower() != ".md":
        return None, "只能随附当前工作区内可分享的 Markdown 报告"
    if retained is None:
        retained, reason = report_support.verified_text(state, declaration, check, content_verification.MAX_BYTES)
        if retained is None:
            return None, reason
    return retained.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n"), None


def _material_lines(files, locations, root, selected, support):
    """Show exact indices even for unverified or duplicate declarations."""
    yield "## 交接导读"
    yield ""
    yield ("用途按提交说明列出，文件检查只说明来源与状态。完整申报见 `raw_results.declared_deliverables`，"
           "按下标到同版 `clean_results.evaluation.checks` 查证据、完整路径及可用的文件哈希。")
    if support:
        yield ("关键原件按 `clean_results.evaluation.support_files` 中的版本引用或 `raw_pointer` "
               "从同版 `raw_results` 取回。读取项目路径须核对哈希，内容不符时不能代替旧版。")
    if len(support) < len(files):
        yield "只提供路径的材料可能已被修改。复核历史报告时应查同版原件，未取得时标明无法核对。"
    yield ""
    # Keep the first window useful. The unabridged map stays in raw and clean.
    budget = 2800
    order = sorted(range(len(files)), key=lambda i: (
        i != selected, locations.get(i, (None, {}))[1].get("passed") is True))
    for shown, i in enumerate(order):
        item = files[i]
        index, row = locations.get(i, (None, {}))
        evidence = row.get("evidence") or {}
        path = Path(evidence.get("path") or item.get("path") or "未指定路径")
        label = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name
        identity = evidence.get("identity_now") or {}
        status = "未核实"
        if row.get("passed"):
            status = {"existing_input_reference": "已有输入", "runtime_record_reference": "运行记录"}.get(
                evidence.get("object_kind"), "对象检查通过")
        title = _inline(secrets.redact(label), 128)
        line = f"- `declared_deliverables[{i}]` {title} · {status}"
        if index is not None:
            line += f" · `checks[{index}]`"
        if identity.get("sha256"):
            line += f" · SHA-256 前缀 `{identity['sha256'][:12]}`"
        if i in support:
            position, source = support[i]
            state = {"embedded": "已随附原件", "versioned": "已有版本引用",
                     "unavailable": "未保存原件"}[source["status"]]
            line += f" · `support_files[{position}]` {state}"
            if source.get("reason"):
                line += "（" + source["reason"] + "）"
        if isinstance(item.get("note"), str) and item["note"].strip():
            line += " · " + _inline(secrets.redact(item["note"]), 120)
        budget -= len(line) + 1
        if budget < 0:
            yield f"- 另有 {len(files) - shown} 项，按 `declaration_indices` 回查对应申报。"
            break
        yield line
    yield ""


def reader_intro(state, clean, files, *, authored_limits=(), support_bodies=None):
    """Return Markdown and optional half-open character span in this log only."""
    delivery = clean["delivery"]
    lines = ["# 实验交付报告", "", f"**本轮交付状态**　{_OUTCOME[delivery['outcome']]}", ""]
    coverage = finish_findings.verification_notice(finish_findings.verification_counts(clean["evaluation"]))
    if coverage:
        lines.extend([f"**核验范围**　{coverage}。跳过的组不计为通过，独立读到的反证仍保留。", ""])
    if delivery["gaps"] or delivery["contradictions"]:
        lines.extend([f"**待核对**　{len(delivery['gaps'])} 项缺口、{len(delivery['contradictions'])} 项矛盾。"
                      "详见同版整理结果的 `delivery`。", ""])
    if authored_limits:
        lines.extend(["**限制摘录**　" + "、".join(
            _inline(secrets.redact(item), 180) for item in authored_limits[:3]
        ) + "。全部见 `delivery.limitations`。", ""])
    lines.extend(unresolved_preview(clean["evaluation"].get("claim_evidence")))
    lines.extend(["## 科学报告" if delivery["scope"] == "scientific" else "## 任务与结果",
                  "", delivery["summary"], ""])
    if delivery.get("next_step"):
        lines.extend(["**下一步**　" + _inline(secrets.redact(delivery["next_step"]), 200), ""])
    if not files:
        return "\n".join(lines), None
    locations = {i: (n, row) for n, row in enumerate(clean["evaluation"]["checks"])
                 if row.get("assessment_kind") == "delivery_object"
                 for i in row.get("declaration_indices", [])}
    marked = [i for i, f in enumerate(files) if f.get("include_in_log") is True]
    selected = marked[0] if len(marked) == 1 else None
    root = Path(state.project_worktree or state.root)
    support = {s["declaration_index"]: (i, s)
               for i, s in enumerate(clean["evaluation"].get("support_files", []))}
    lines.extend(_material_lines(files, locations, root, selected, support))
    if not marked:
        return "\n".join(lines), None

    check_index, check = locations.get(selected, (None, {}))
    if selected is None:
        text, reason = None, "指定了多份正文，无法确定主报告"
    else:
        retained = next(((support_bodies or {}).get(row["sha256"]) for _, row in support.values()
                         if row["check_index"] == check_index and row["status"] == "embedded"), None)
        text, reason = _report_text(state, files[selected], check, retained)
    if text is None:
        lines.extend([f"**正文未收录**　{reason}。文件状态见上方，不能凭路径认定已取得全文。", ""])
        preview = {"status": "not_included", "reason": reason}
        if check_index is not None:
            preview["check_index"] = check_index
        return "\n".join(lines), preview

    lines.extend(["## 随附的报告正文", "",
                  f"原件见 `checks[{check_index}]`。正文按 UTF-8 读取并统一为 LF，"
                  "文中相对路径以原文件所在目录为准。下文为作者报告，核验记录另附。", ""])
    prefix = "\n".join(lines) + "\n"
    return prefix + text + "\n", {
        "status": "included", "check_index": check_index,
        "start": len(prefix), "end": len(prefix) + len(text),
    }


def _action_lines(actions):
    tools = Counter(_TOOLS.get(a.get("tool"), "其他工具") for a in actions)
    codes = [a.get("exit_code") for a in actions]
    zero = sum(type(rc) is int and rc == 0 for rc in codes)
    nonzero = [i for i, rc in enumerate(codes) if type(rc) is int and rc != 0]
    missing = [i for i, rc in enumerate(codes) if type(rc) is not int]
    mix = "、".join(f"{name} {n} 项" for name, n in tools.items())
    yield f"- 工具操作 {len(actions)} 项（{mix}）。退出码为 0 的有 {zero} 项，非零 {len(nonzero)} 项，未记录整数退出码 {len(missing)} 项。"
    for name, positions in (("非零退出码", nonzero), ("缺少退出码", missing)):
        if positions:
            refs = "、".join(f"`actions[{i}]`" for i in positions[:3])
            yield f"- {name}可查 {refs}。"
    yield ("- 按 `clean_results.actions` 中的动作编号到 `raw_results.ledger_records` 查原记录。"
           "写文件和核验也会留下操作记录，退出码为 0 不代表实验已经复现。")


def _job_state(job):
    if job.get("state") != "terminal":
        return _JOB_STATE.get(job.get("state"), "终态未确认")
    terminal = job.get("terminal") or {}
    status = str(terminal.get("derived_state") or "")
    # Never copy arbitrary scheduler diagnostics or submission commands into prose.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", status):
        status = "未注明"
    code = terminal.get("exit_code")
    exit_note = f"退出码 {code}" if re.fullmatch(r"-?[0-9]+(:[0-9]+)?", str(code)) else "未记录退出码"
    return f"终态 {status}，{exit_note}"


def _job_lines(jobs):
    states = Counter(_job_state(job) for job in jobs)
    uncertain = sum(job.get("state") not in {"terminal", "absent"} for job in jobs)
    examples = "、".join(f"{n} 项（{state}）" for state, n in states.most_common(3))
    suffix = "，另有其他状态" if len(states) > 3 else ""
    yield f"- 受管作业 {len(jobs)} 项，{examples}{suffix}。按 `clean_results.jobs` 核对原作业编号与终态。"
    if uncertain:
        yield f"- 其中 {uncertain} 项还不能确认是否结束，继续前需先核对原作业。"


def engineering(clean):
    delivery = clean["delivery"]
    evaluation = clean["evaluation"]
    actions, jobs = clean["actions"], clean["jobs"]
    lines = ["## 工程报告", "", f"本轮交付状态为**{_OUTCOME[delivery['outcome']]}**。", ""]
    formal = delivery["formal_input"]
    binding = formal.get("binding") or {}
    digest = str(binding.get("content_hash") or "")
    if formal["status"] == "valid" and re.fullmatch("[a-fA-F0-9]{64}", digest):
        lines.append(f"- 预注册版本按内容哈希 `{digest[:12]}` 核对，完整绑定见 `delivery.formal_input`。")
    elif formal["status"] != "none":
        lines.append("- 预注册绑定详情见 `delivery.formal_input`，请核对状态和版本。")
    if actions:
        lines.extend(_action_lines(actions))
    if jobs:
        lines.extend(_job_lines(jobs))
    if not actions and not jobs:
        lines.append("- 本轮没有工具操作或受管作业记录。读取已有文件不能证明重新执行了实验。")

    total = evaluation.get("required_total")
    if total:
        lines.append(f"- 正式检查通过 {evaluation['required_satisfied']}/{total} 项。")
    else:
        lines.append("- 本轮没有可计数的正式检查项。")
    checks = evaluation.get("checks") or []
    command_checks = [c["evidence"] for c in checks if "executed" in (c.get("evidence") or {})]
    if command_checks:
        ran = sum(c["executed"] is True for c in command_checks)
        skipped = sum(c["executed"] is False for c in command_checks)
        lines.append(f"- 本次核验命令中，确认执行 {ran} 项，确认未执行 {skipped} 项，"
                     f"执行情况未知 {len(command_checks) - ran - skipped} 项。")
    claims = (evaluation.get("claim_evidence") or {}).get("items") or []
    for label, group in (
        ("交付对象", [c for c in checks if c.get("assessment_kind") == "delivery_object"]),
        ("单项检查" if claims else "补充核查", [c for c in checks if c.get("source") == "model_interpretation"
                  and c.get("applicable") is not False]),
    ):
        if group:
            passed = sum(c.get("passed") is True for c in group)
            lines.append(f"- {label}通过 {passed}/{len(group)} 项。")
    if claims:
        comparisons = [c for c in claims if c.get("agree") and c["status"] != "not_triggered"]
        if comparisons:
            conflicts = sum(c["status"] == "conflicting" for c in comparisons)
            lines.append(f"- 一致性对照 {len(comparisons)} 项，其中冲突 {conflicts} 项。单项检查通过只说明各自的检查结果。")
    counts = finish_findings.evidence_counts(evaluation)
    notice = finish_findings.evidence_notice(counts)
    if notice:
        lines.append(f"- 待复核　{notice}。同一项材料可能影响多条判断。")
    if counts.get("skipped_groups"):
        plan = evaluation["task_verification"]
        lines.append("- 跳过的原因见同版 `clean_results.evaluation.task_verification.issues`，"
                     "原始申报见 `raw_results.finish_request.verification`。")
        # Keep only the generated location. Error text can contain arbitrary input.
        for skipped in (plan.get("skipped_groups") or [])[:3]:
            match = re.match(r"verification\[\d+\](?:\.checks\[\d+\])?", skipped["reason"])
            location = match.group() if match else f"verification[{skipped['index']}]"
            lines.append(f"  - 跳过的核验组见 `{location}`。")
    if delivery["gaps"] or delivery["contradictions"]:
        lines.append(f"- 仍有 {len(delivery['gaps'])} 项缺口、{len(delivery['contradictions'])} 项矛盾，详见文末记录。")
    lines += ["", "**复核与复现**　先按同版 `clean_results.evaluation.checks` 核对文件、来源和检查结果。"
              "如需重做，还要核实输入版本、环境及完整脚本。操作记录可能只含命令摘要，传入参数也不能单独证明程序实际采用了它们。", ""]
    return lines
