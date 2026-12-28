"""无人值守之前，先问这台机器守不守得住。

## 现场（issue #798）

`enforcement_record` 一直在算 `missing_for_unattended` —— 这台机器离"能放着不管
地跑"还差哪几条不变量。它被记进 `app.state.execution_boundary`、被
`/health/ready` 交出去、被写进日志……**然后没有任何人读它做决定**。

一个算出来没人消费的判据，等于那道防线不在场。自主档照样能开，作业照样在一台
守不住写边界的机器上跑起来，而"我们知道它守不住"这件事只存在于一行日志里。

## 判据分两档，因为缺的东西性质不同

- **不可恢复**（写边界 / .git 不可写 / 断网）：缺了就不是"弱一点"，是这台机器
  上根本没有边界。放着不管地跑 = 把整台机器交给模型。拒绝，并说清楚缺什么。
- **可恢复**（内存 / 进程数）：在**自己的电脑**上只在大实验前提醒，
  运行中的异常按实际占用报告；在组织的共享
  执行器上不行 —— 那里跑飞会踩到别人。

这两档的区别不是我们发明的：`core.isolation.UNRECOVERABLE` 早就这么分好了。
这里只是终于有人按它做决定。

**一条例外，按发行档位分**（#931，wangd 2026-10-21）：断网在**用户自己的机器**上降为
可恢复 —— 外泄的对象与承担者是同一个人；组织的共享执行器上仍不可恢复。写边界与 .git
两边都不让步。见 `RECOVERABLE_ON_YOUR_OWN_MACHINE`。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

#: 缺了就没有边界可言的那几条。与 `core.isolation.UNRECOVERABLE` 同一份名单 ——
#: 这里按值（字符串）写，因为记录跨进程传过来的就是字符串。
UNRECOVERABLE = frozenset({"write_boundary", "git_unwritable", "net_deny"})
# The bridge reports every member of core.isolation.UNATTENDED_MINIMUM in
# either enforced or missing_for_unattended. Missing observations are unknown.
_UNATTENDED_MINIMUM = UNRECOVERABLE | {"walltime", "group_kill", "mem_cap", "pids_cap"}
EXECUTION_BOUNDARY_UNKNOWN = "execution_boundary_unknown"


def complete_boundary_record(record: object) -> bool:
    """Only a complete probe can report that no unattended limits are missing."""
    if not isinstance(record, dict):
        return False
    if not isinstance(record.get("policy"), str) or not record["policy"].strip():
        return False
    for key in ("enforced", "missing_for_unattended", "missing_for_attended"):
        values = record.get(key)
        if not isinstance(values, list) or not all(
            isinstance(v, str) and v.strip() for v in values
        ):
            return False
    enforced = set(record["enforced"])
    missing = set(record["missing_for_unattended"])
    if record.get("unavailable_reason"):
        # A working probe can explicitly report that no backend was found.
        return not enforced and UNRECOVERABLE <= missing
    return (
        isinstance(record.get("backend"), str) and bool(record["backend"].strip())
        and not enforced.intersection(missing)
        and _UNATTENDED_MINIMUM <= (enforced | missing)
    )


#: 在**用户自己的机器**上降为可恢复的那几条（#931，RFC_CAPABILITY_GRANTS_LAYERING D9）。
#:
#: 断网守的是「数据不外泄」。个人档那台机器是用户自己的，跑的是他自己点开的 agent，
#: 外泄的对象与承担者是同一个人 —— 这和「写边界 / .git 不可写」不同：那两条缺了，
#: 他的文件和历史会**在他看不见的时候**被改掉或分叉，所以照旧不可恢复。
#: 组织的共享执行器上断不掉网仍是不可恢复：那里的数据不只是他一个人的。
#: 此前 Windows 上 `net_deny` 永远缺（MSYS bash 进不了 AppContainer），于是每一台 Windows
#: 都被判「不能无人值守」，长课题跑到每个 turn 边界就停下等人 —— 把一条本该由用户承担的
#: 风险，做成了所有个人用户的硬停机。
RECOVERABLE_ON_YOUR_OWN_MACHINE = frozenset({"net_deny"})

#: 缺的那一条，说成一个能接在「缺少 / 没有」后面的名词短语。两种语言并排写。
_HOW_TO_FIX: dict[str, dict[str, str]] = {
    "write_boundary": {
        "zh": "可用的沙箱（macOS 需要 sandbox-exec，Linux 需要内核 5.13 以上的 Landlock 或 bubblewrap）",
        "en": "a usable sandbox (sandbox-exec on macOS; Landlock with kernel 5.13+ or bubblewrap on Linux)",
    },
    "git_unwritable": {"zh": "禁止写入 .git", "en": "blocking writes to .git"},
    "net_deny": {"zh": "断开网络", "en": "cutting off network access"},
    "mem_cap": {"zh": "内存上限", "en": "a memory limit"},
    "pids_cap": {"zh": "进程数上限", "en": "a process limit"},
    "cpu_cap": {"zh": "CPU 配额", "en": "a CPU quota"},
    "walltime": {"zh": "运行时长上限", "en": "a run time limit"},
    "group_kill": {"zh": "结束整个进程组", "en": "stopping the whole process group"},
}


def _say(phrase: dict[str, str], lang: str, **fields: object) -> str:
    return (phrase.get(lang) or phrase["zh"]).format(**fields)


def _named(items: Iterable[str], lang: str) -> str:
    """把缺的几条连成一串：中文用顿号，英文用逗号。认不出的 code 原样说。"""
    words = [_HOW_TO_FIX[item].get(lang) or _HOW_TO_FIX[item]["zh"] if item in _HOW_TO_FIX else item
             for item in items]
    return (", " if lang == "en" else "、").join(words)


@dataclass(frozen=True)
class UnattendedVerdict:
    """能不能放着不管地跑，以及为什么。"""

    allowed: bool
    #: 拒绝时给人看的一句话：缺什么、为什么这条不能让步。
    reason: str = ""
    #: 影响整轮的提示。内存和进程数限制只在高负载实验前提示。
    note: str = ""


def judge_unattended(
    missing_for_unattended: Iterable[str],
    *,
    weak_resource_walls_are_acceptable: bool,
    lang: str = "zh",
) -> UnattendedVerdict:
    """`missing_for_unattended` → 一个判决。

    `weak_resource_walls_are_acceptable` 是"这台机器是不是用户自己的"：个人档
    为真（自己的电脑、自己看着），组织的共享执行器为假（跑飞会踩到别人）。
    在自己的机器上，`RECOVERABLE_ON_YOUR_OWN_MACHINE` 里的那几条（断网）从不可恢复
    降为"标注后放行"；写边界与 .git 两边都不让步。
    """
    missing = sorted({str(item) for item in missing_for_unattended if str(item).strip()})
    if not missing:
        return UnattendedVerdict(allowed=True)
    if EXECUTION_BOUNDARY_UNKNOWN in missing:
        return UnattendedVerdict(
            allowed=False,
            reason=_say({
                "zh": "未能确认这台电脑的执行保护是否生效。本次执行结束后不会自动开始下一次。"
                      "请检查运行环境后重试。",
                "en": "The execution safeguards on this computer could not be verified. "
                      "The next run will not start automatically. Check the runtime and try again.",
            }, lang),
        )

    blocking = [
        item for item in missing
        if item in UNRECOVERABLE
        and not (weak_resource_walls_are_acceptable and item in RECOVERABLE_ON_YOUR_OWN_MACHINE)
    ]
    if blocking:
        return UnattendedVerdict(
            allowed=False,
            reason=_say({
                "zh": "这台电脑缺少无人值守运行所需的安全限制：{what}。因此这次执行结束后不会自动开始"
                      "下一次。审批仍按当前设置处理。",
                "en": "This computer lacks safety limits needed for unattended runs: {what}. So the next "
                      "run will not start automatically after this one ends. Your approval "
                      "settings still apply.",
            }, lang, what=_named(blocking, lang)),
        )

    if weak_resource_walls_are_acceptable:
        notes = []
        if "net_deny" in missing:
            notes.append(_say({
                "zh": "这台电脑无法限制联网，助手运行的命令可以访问网络。",
                "en": "This computer cannot restrict network access, so commands the assistant runs "
                      "can reach the internet.",
            }, lang))
        others = [i for i in missing if i not in {"net_deny", "mem_cap", "pids_cap"}]
        if others:
            notes.append(_say({
                "zh": "当前环境缺少{x}。", "en": "This environment lacks {x}.",
            }, lang, x=_named(others, lang)))
        return UnattendedVerdict(allowed=True, note=" ".join(notes))
    weak = _named(missing, lang)
    return UnattendedVerdict(
        allowed=False,
        reason=_say({
            "zh": "共享算力缺少{weak}，为避免影响他人，这次执行结束后不会自动开始下一次。"
                  "审批仍按当前设置处理。请管理员补上资源限制后即可恢复。",
            "en": "The shared compute has no {weak}. To avoid affecting others, the next run will not "
                  "start automatically after this one ends. Your approval settings still apply. "
                  "Ask an administrator to add resource limits to restore this.",
        }, lang, weak=weak),
    )
