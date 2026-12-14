"""blocked 不再是终态 —— 无人值守模式唯一的终态是 complete。

现场（E2E-5b）：agent 报 blocked 说"需要 framework-owner 介入"，诊断完全正确
（16 次重试确实每次死在不同的平台问题上）。但 blocked 被做成不可逆终态：
求救没人接，停摆 12.7 小时。而判决性重放证明最后那个故障是 provider 瞬态 ——
**过几小时自己就好了**，只要"晾一会儿再试"就能爬出来。

"卡住了"描述的是暂态：此路（别的路可能通）此刻（世界会变）。
blocked = 停靠 + 按退避复查 + BLOCKED.md 呼救。人工介入能加速，但不是必需。
"""
from __future__ import annotations

from coordinator_turn_fixture import settle

import asyncio

import pytest

import chat as chat_mod
from core.bootstrap import bootstrap

# 讲的是续轮行为，前提是研究已经开始（见 conftest.research_under_way）。
pytestmark = pytest.mark.usefixtures("research_under_way")

bootstrap()

BLOCKED_REPLY = ("16 次尝试每次死在不同的框架问题上，需要 framework-owner 介入。\n"
                 "CONTINUOUS_STATUS: blocked")


def _state(tmp_path):
    st = chat_mod._make_or_load_orchestrator_state(None, tmp_path)
    st.hook_state.update(continuous_loop=True, continuous_phase="running")
    settle(st, observation=True)
    return st


def test_blocked_parks_instead_of_stopping(tmp_path):
    """blocked → 停靠并安排复查，绝不进入终态。"""
    st = _state(tmp_path)
    prompt, delay = chat_mod._continuous_followup(
        st, BLOCKED_REPLY, reason="turn_finished")

    assert prompt is not None, "blocked 不许返回 None（None = 终态停机）"
    assert st.hook_state.get("continuous_phase") == "running", \
        "不许把 phase 置成 blocked 终态"
    assert delay >= chat_mod._BLOCKED_PROBE_BASE_S, "首次复查应在退避间隔之后"
    assert "复查" in prompt and "仍然成立" in prompt, \
        "复查提示要让它逐项核查阻塞是否还在"
    tr = st.transcript_path.read_text(encoding="utf-8")
    assert "continuous_blocked_parked" in tr
    assert "human_only_blocked" not in tr, "旧的终态事件不许再出现"


def test_sos_file_is_written_loudly(tmp_path):
    """呼救文件必须落盘 —— 让人能尽快帮，但系统不依赖人才能活。"""
    st = _state(tmp_path)
    chat_mod._continuous_followup(st, BLOCKED_REPLY, reason="turn_finished")
    md = chat_mod._blocked_md_path(st)
    assert md.exists(), "BLOCKED.md 必须存在"
    body = md.read_text(encoding="utf-8")
    assert "framework-owner" in body, "agent 的原话要进呼救记录"
    assert "自动复查" in body, "要写明系统没停、会自动复查"


def test_probe_interval_backs_off_and_caps(tmp_path):
    """复查间隔 30min 起翻倍，封顶 6h —— 停靠状态便宜且永远不死。"""
    st = _state(tmp_path)
    delays = []
    for _ in range(6):
        _, d = chat_mod._continuous_followup(st, BLOCKED_REPLY,
                                             reason="turn_finished")
        delays.append(d)
    assert delays[0] == chat_mod._BLOCKED_PROBE_BASE_S
    assert delays[1] == chat_mod._BLOCKED_PROBE_BASE_S * 2
    assert max(delays) <= chat_mod._BLOCKED_PROBE_MAX_S
    assert delays[-1] == chat_mod._BLOCKED_PROBE_MAX_S


def test_agent_sets_its_own_probe_interval(tmp_path):
    """agent 可以自定复查间隔 —— 只有它知道等的是什么。"""
    st = _state(tmp_path)
    settle(st, observation=True, seconds=7200)
    _, d = chat_mod._continuous_followup(
        st, "等 HPC 队列。\nCONTINUOUS_STATUS: blocked check_in=7200",
        reason="turn_finished")
    assert d == 7200.0


def test_unblocking_stamps_resolution(tmp_path):
    """停靠后恢复推进 → 呼救文件盖"已解除"戳、计数清零。"""
    st = _state(tmp_path)
    chat_mod._continuous_followup(st, BLOCKED_REPLY, reason="turn_finished")
    assert st.hook_state.get("continuous_blocked_probes") == 1

    settle(st, observation=False)
    chat_mod._continuous_followup(
        st, "端点恢复了，继续推进。\nCONTINUOUS_STATUS: continue",
        reason="turn_finished")
    assert st.hook_state.get("continuous_blocked_probes") is None
    body = chat_mod._blocked_md_path(st).read_text(encoding="utf-8")
    assert "已解除" in body
    tr = st.transcript_path.read_text(encoding="utf-8")
    assert "continuous_blocked_resolved" in tr


def test_complete_is_still_terminal(tmp_path):
    """别把唯一合法的终态也改没了。"""
    st = _state(tmp_path)
    settle(st)
    prompt, _ = chat_mod._continuous_followup(
        st, "交付物齐全。\nCONTINUOUS_STATUS: complete", reason="turn_finished")
    assert prompt is None
    assert st.hook_state.get("continuous_phase") == "complete"


def test_long_probe_delay_is_interruptible(tmp_path, monkeypatch):
    """A stop during the first poll must prevent the scheduled recheck."""
    from unittest.mock import Mock

    st = _state(tmp_path)
    cs = chat_mod.ChatState()
    waits = []

    async def stop_during_poll(delay):
        assert not waits, "收到停止后还在等下一次复查"
        waits.append(delay)
        st.hook_state["continuous_phase"] = "aborted"

    monkeypatch.setattr(chat_mod, "asyncio", Mock(wraps=asyncio, sleep=stop_during_poll))
    queued = asyncio.run(chat_mod._queue_continuous_followup(
        st, cs, BLOCKED_REPLY, reason="turn_finished"))
    assert waits and 0 < waits[0] < chat_mod._BLOCKED_PROBE_BASE_S
    assert not queued and cs.input_queue.empty()


@pytest.mark.parametrize("text,detail", [
    ("", "zero_output_truncation"), ("partial", "partial_output_truncation"),
])
def test_output_limit_is_not_a_blank_stop_or_a_retryable_transport_error(text, detail):
    from core.agent_loop import LoopResult
    from core.executor import _classify_incomplete_failure_detail
    from shared.tools.run_node import _is_retryable_infra_failure

    result = LoopResult(final_text=text, turns=3, status="incomplete", terminal_cause="output_limit")
    category, cause = _classify_incomplete_failure_detail(result, missing_required_outputs=["log"])
    assert (category, cause) == ("output_limit", detail)
    assert not _is_retryable_infra_failure(dict(status=result.status, failure_category=category,
                                                 produced_artifact_types=[]))
