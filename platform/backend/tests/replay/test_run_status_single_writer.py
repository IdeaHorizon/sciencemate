"""真实历史回放：`run.status` 只能由投影器写（RFC 异步运行时 D11）。

## 为什么是回放，不是单测

RFC 的验收条款写死了：

    验收必须是真实历史回放 —— 单测造不出这个形状（要连着 pause/resume/
    多轮 turn 才显形）。

它说的是实话。8-21 那条 run 收到**两次**终态、8-21 晚那条 run「出生 9 秒即被
判死」，都不是某一次调用的返回值错了，而是**一条 run 一生的状态序列**在多个
写者之间被交替覆盖。构造单测时人会不自觉地只造自己想到的那条路径
（「单测只验我想到的失败方式」），而这类缺陷恰恰活在没想到的那条上。

所以判据取自真实现场：`scripts/export_run_replay.py` 从库里导出一条 run 的
生命周期事件 + 落库状态，两者的**差集**就是证据。

## 不变量

    run.status 的每一个取值，都必须能在这条 run 自己的事件流里找到依据。

投影器（`execution_ingest`）把 worker 说的话翻译成 status —— 那是转述事实。
平台在投影器之外直接写 status，写的是**判决**（「我猜它没主了」）。判决写进
事实字段，错了也没人知道，而下游已经按它行动过了（[[证据可持久化，判决不可以]]）。

`born-dead` 这条把后果摆得最清楚 —— 同一行里两个互相矛盾的说法并存：

    status  = running                          ← 后来被改回来的事实
    summary = staleReason: app_server_restart  ← 当时平台下的判决
              resumable: false
    事件流  = run.started / completed / paused / resumed …
              **没有任何一条 run.status_unknown**

那个 `stale_unknown` 从头到尾没有事件依据。它把一条正在正常推进的研究（子节点
hypothesis→_reviewer→observation 全跑完了）在 UI 上判成了「这一轮没跑完」，
而且前端据此停止轮询五分钟。

## 两份旧事故是检测器的阳性对照

保留迁移前的原始事件和落库结果，逐项核对当年缺少依据的状态及判决。
少报、误报和解析异常都应使测试失败。其余现场（包括有 run.failed 依据的
provider-connect-lost）必须没有违规。当前写入路径另由
`tests/test_run_status_has_one_writer.py` 检查。
"""
from __future__ import annotations

import json
import pathlib

import pytest

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

#: 平台在投影器之外下判决时留在 summary 里的痕迹。
PLATFORM_VERDICT_FIELDS = ("staleReason", "staleFromStatus", "staleDetectedAt", "pauseAbandonedAt")

#: 事件 → 它能为哪个 status 提供依据。投影器的映射表（execution_ingest）。
EVENT_JUSTIFIES = {
    "run.started": {"running"},
    "run.completed": {"completed", "completed_with_warning"},
    "run.failed": {"failed"},
    "run.cancelled": {"cancelled"},
    "run.incomplete": {"incomplete"},
    "run.paused": {"waiting_human", "waiting_permission"},
    "run.resumed": {"running"},
    "run.retrying": {"retrying", "running"},
    "run.blocked": {"blocked", "running"},
    "run.status_unknown": {"stale_unknown"},
    "run.queued": {"queued"},
    "run.recovering": {"running", "retrying"},
}


def _cases() -> list[pathlib.Path]:
    return sorted(FIXTURES.glob("*.json"))


def _unjustified(case: dict) -> list[tuple[str, dict]]:
    """这份现场里，找不到事件依据的 status 取值。"""
    justified: dict[str, set[str]] = {}
    for event in case.get("lifecycle") or []:
        justified.setdefault(event["runId"], set()).update(
            EVENT_JUSTIFIES.get(event["kind"], set()))
    findings: list[tuple[str, dict]] = []
    for run in case.get("runs") or []:
        seen = justified.get(run["id"], set())
        summary = run.get("summary") or {}
        # 落库的终态本身。
        if run["status"] not in seen:
            findings.append((run["nodeType"], {"status": run["status"]}))
        # summary 里留下的判决痕迹 —— 平台动过手的直接证据。
        verdicts = {k: summary[k] for k in PLATFORM_VERDICT_FIELDS if summary.get(k) is not None}
        if verdicts and "stale_unknown" not in seen:
            findings.append((run["nodeType"], verdicts))
    return findings


# 仅记录两份迁移前的历史数据。新现场始终以零违规为准。
HISTORICAL_FINDINGS = {
    "born-dead": [
        ("project_chat", {"staleReason": "app_server_restart", "staleFromStatus": "running"}),
    ],
    "deploy-interrupted": [
        ("project_chat", {"status": "stale_unknown"}),
        ("project_chat", {"staleReason": "app_server_restart", "staleFromStatus": "running"}),
        ("observation", {"status": "stale_unknown"}),
        ("observation", {"staleReason": "app_server_restart", "staleFromStatus": "retrying"}),
    ],
}


@pytest.mark.parametrize("path", _cases(), ids=lambda p: p.stem)
def test_only_historical_violations_lack_event_evidence(path: pathlib.Path) -> None:
    case = json.loads(path.read_text(encoding="utf-8"))
    assert _unjustified(case) == HISTORICAL_FINDINGS.get(path.stem, [])


def test_the_replay_corpus_actually_contains_the_known_incidents() -> None:
    """防止误删阳性或阴性对照后，参数化测试静默少跑。"""
    cases = _cases()
    assert {*HISTORICAL_FINDINGS, "provider-connect-lost"} <= {p.stem for p in cases}
    total = sum(len(json.loads(p.read_text(encoding='utf-8')).get("lifecycle") or []) for p in cases)
    assert total >= 50, f"语料里只有 {total} 条生命周期事件，不足以构成回放"
