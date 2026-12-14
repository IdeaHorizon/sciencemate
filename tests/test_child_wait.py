"""忙等的根因修复（E2E-4 实测事故的类级修法）。

现场：writing 在后台正常跑到 turn 27，orchestrator 无事可做，于是每 3-7 秒被
唤醒一次、每轮烧一次 200+ 消息的 LLM 调用只为说一句"检查 writing 进度" ——
10 分钟 47 轮、6.7M prompt tokens。副作用比浪费更糟：

  1. 被问了 47 次"要不要做点什么"之后，模型开始怀疑子节点卡死并去掐它；
  2. 等待时自然说同样的话，撞上一字不差重复检测 → 整个 continuous 被停掉。

根因不是阈值不对，而是**"等"这件事被交给了模型**。这里断言等待已经收回框架。
"""
from __future__ import annotations

from coordinator_turn_fixture import settle

import asyncio
import json
import time
from unittest.mock import Mock

import pytest

import chat as chat_mod
from core import run_history
from core.bootstrap import bootstrap

# 讲的是续轮行为，前提是研究已经开始（见 conftest.research_under_way）。
pytestmark = pytest.mark.usefixtures("research_under_way")

bootstrap()

POLL_REPLY = "检查 writing 进度。\nCONTINUOUS_STATUS: continue"


def _state(tmp_path):
    st = chat_mod._make_or_load_orchestrator_state(None, tmp_path)
    st.hook_state.update(continuous_loop=True, continuous_phase="running")
    return st


def _inflight_child(base, name="1785313204-4fbe72", *, node_type="writing"):
    """在飞子 run：有 transcript、没 summary.json。"""
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "transcript.jsonl").write_text(
        json.dumps({"event": "run_start", "node_type": node_type}) + "\n",
        encoding="utf-8")
    return d


def _child_appends(d, n=1):
    with (d / "transcript.jsonl").open("a", encoding="utf-8") as f:
        for i in range(n):
            f.write(json.dumps({"event": "llm_response", "turn": i}) + "\n")


def _finish_child(d, *, node_type="writing", project_id):
    (d / "summary.json").write_text(json.dumps({
        "node_type": node_type, "project_id": project_id,
        "status": "completed", "artifacts": [],
    }), encoding="utf-8")


def _fast(monkeypatch, *, first_budget=0.3):
    """把秒级常量压到亚秒，测试才跑得动。语义不变。

    注意 first_budget 现在是**默认等待**（agent 没设 check_in 时用），
    不再是"第一档阶梯" —— 阶梯已删，见 _CHILD_WAIT_DEFAULT_S 的说明。
    """
    monkeypatch.setattr(chat_mod, "_CHILD_POLL_S", 0.02)
    monkeypatch.setattr(chat_mod, "_CHILD_WAIT_DEFAULT_S", first_budget)
    monkeypatch.setattr(chat_mod, "_CHILD_WAIT_MAX_S", first_budget * 20)
    monkeypatch.setattr(chat_mod, "_CHILD_CHECK_IN_MIN_S", 0.01)
    # 续问退避也得压 —— 它原来是内联的魔法数字，压不到，一条测试因此实等
    # 31.75 秒（0.25/0.5/1/2/4/8/8/8）。语义不变：仍然是"翻倍、封顶"。
    monkeypatch.setattr(chat_mod, "_FOLLOWUP_BACKOFF_BASE_S", 0.002)
    monkeypatch.setattr(chat_mod, "_FOLLOWUP_BACKOFF_MAX_S", 0.05)


# ── 观测层：一个事实来源 ────────────────────────────────────────────────────

def test_child_activity_sees_inflight_and_its_writes(tmp_path):
    d = _inflight_child(tmp_path)
    act = run_history.child_activity(tmp_path, project_id=None)
    assert act.any_inflight and act.n_inflight == 1
    assert act.node_types == ("writing",)
    before = act.total_bytes
    _child_appends(d, 3)
    after = run_history.child_activity(tmp_path, project_id=None)
    assert after.total_bytes > before, "子节点在写 = 可观测"
    assert after.last_write_ns == (d / "transcript.jsonl").stat().st_mtime_ns
    assert after.quiet_seconds(after.last_write_ns / 1e9) == 0


def test_child_activity_ignores_finished_runs(tmp_path):
    d = _inflight_child(tmp_path)
    _finish_child(d, project_id=None)
    assert not run_history.child_activity(tmp_path, project_id=None).any_inflight


def test_unreadable_mtime_reports_infinite_quiet():
    """读不到 mtime → 倾向唤醒模型。

    反方向（当成刚写过）会让框架永久等一个已经死掉的子节点 —— 静默挂死比多叫
    一次模型坏得多。这是 fail-open 方向的显式断言。
    """
    act = run_history.ChildActivity(n_inflight=1, last_write_ns=0)
    assert act.quiet_seconds(time.time()) == float("inf")


# ── 退避：自身空转才等 ──────────────────────────────────────────────────────

@pytest.mark.parametrize("requested,actual", [(3600, 3600), (5, 30), (999999, 21600)])
def test_observation_tool_returns_actual_check_in(tmp_path, requested, actual):
    state = _state(tmp_path)
    receipt = settle(state, observation=False, seconds=requested)
    assert receipt["observation"]["check_in_seconds"] == actual
    assert state.hook_state["continuous_check_in_s"] == actual


def test_no_inflight_child_means_no_waiting(tmp_path, monkeypatch):
    """没有在飞子节点 → 行为完全不变（改动的爆炸半径就这么大）。"""
    _fast(monkeypatch)
    st = _state(tmp_path)
    assert asyncio.run(chat_mod._wait_for_child_progress(st)) is None


def _record_waits(monkeypatch, on_poll=None):
    """Advance only the coordinator's clock. Run history and the event loop stay real."""
    waits = []
    now = time.time()

    async def sleep(seconds):
        nonlocal now
        now += seconds
        waits.append(seconds)
        if on_poll:
            on_poll()
        await asyncio.sleep(0)

    monkeypatch.setattr(chat_mod, "time", Mock(wraps=time, time=lambda: now))
    monkeypatch.setattr(chat_mod, "asyncio", Mock(wraps=asyncio, sleep=sleep))
    return waits


def test_new_dispatch_is_never_blocked(tmp_path, monkeypatch):
    st = _state(tmp_path)
    waits = _record_waits(monkeypatch)
    _inflight_child(st.root.parent)
    asyncio.run(chat_mod._wait_for_child_progress(st))
    _inflight_child(st.root.parent, name="1785399999-newrun", node_type="experiment")
    assert asyncio.run(chat_mod._wait_for_child_progress(st)) is None
    assert not waits


@pytest.mark.parametrize("own_write", [False, True], ids=["quiet", "housekeeping"])
@pytest.mark.parametrize("check_in", [None, 1800], ids=["default", "requested"])
def test_only_the_requested_check_in_wakes_a_quiet_child(tmp_path, monkeypatch, own_write, check_in):
    st = _state(tmp_path)
    _inflight_child(st.root.parent)
    if check_in is not None:
        st.hook_state["continuous_check_in_s"] = check_in
    waits = _record_waits(monkeypatch)
    asyncio.run(chat_mod._wait_for_child_progress(st))
    if own_write:
        st.save_artifact("scratchpad", "note", "自己的上下文压缩产物", {})
    w = asyncio.run(chat_mod._wait_for_child_progress(st))
    assert w["woke_on"] == "check_in_elapsed"
    assert sum(waits) == (check_in or chat_mod._CHILD_WAIT_DEFAULT_S)
    assert w["child_quiet_seconds"] is not None


@pytest.mark.parametrize("event", ["children_finished", "user_stopped"])
def test_child_wait_ends_on_the_first_poll_with_new_information(tmp_path, monkeypatch, event):
    st = _state(tmp_path)
    child = _inflight_child(st.root.parent)
    asyncio.run(chat_mod._wait_for_child_progress(st))

    def interrupt():
        if event == "children_finished":
            _finish_child(child, project_id=st.project_id)
        else:
            _child_appends(child)
            st.hook_state["continuous_phase"] = "aborted"

    waits = _record_waits(monkeypatch, interrupt)
    w = asyncio.run(chat_mod._wait_for_child_progress(st))
    assert w["woke_on"] == event
    assert len(waits) == 1


def test_replays_e2e4_busywait_no_longer_aborts(tmp_path, monkeypatch):
    """47 轮"检查 writing 进度"不再把 continuous 停掉。

    走 `_queue_continuous_followup` 真路径 —— 只测 `_wait_for_child_progress`
    的话，把那行接线摘掉测试照样全绿（今天已经因为这个吃过三次亏）。
    """
    _fast(monkeypatch, first_budget=0.05)
    st = _state(tmp_path)
    d = _inflight_child(st.root.parent)
    cs = chat_mod.ChatState()

    async def _go():
        for _ in range(10):
            _child_appends(d)          # writing 一直在正常干活
            ok = await chat_mod._queue_continuous_followup(
                st, cs, POLL_REPLY, reason="turn_finished")
            if not ok:
                return False
        return True

    assert asyncio.run(_go()) is True, "子节点正常工作时不该被判空转而停机"
    assert st.hook_state["continuous_phase"] == "running"
    tr = st.transcript_path.read_text(encoding="utf-8")
    assert "no_delta_repeat" not in tr, "一字不差检测不该咬到忙等自己的尾巴"
    assert "continuous_child_wait" in tr, "等待必须留痕"


def test_wait_note_tells_the_model_time_passed(tmp_path, monkeypatch):
    """框架静悄悄吞掉几分钟是不行的 —— 广告的和默认给的必须一致。"""
    _fast(monkeypatch, first_budget=0.05)
    st = _state(tmp_path)
    d = _inflight_child(st.root.parent)
    cs = chat_mod.ChatState()

    async def _go():
        for _ in range(3):
            _child_appends(d)
            await chat_mod._queue_continuous_followup(
                st, cs, POLL_REPLY, reason="turn_finished")
        out = []
        while not cs.input_queue.empty():
            out.append(cs.input_queue.get_nowait())
        return out

    prompts = asyncio.run(_go())
    assert any("框架已代你等待" in p for p in prompts)
    assert any("不消耗你的轮次" in p for p in prompts)
    assert any("writing" in p for p in prompts), "要指名在等谁"
    assert any("observe_later" in p for p in prompts), \
        "没设 check_in 时要就地教它怎么设（在它正要决定的那一刻）"


WAITING_REPLY = "Writing 在飞。不重复查进度。\nCONTINUOUS_STATUS: continue"


def test_waiting_on_a_live_child_is_not_stuck(tmp_path, monkeypatch):
    """子节点在飞时反复说"我在等"**不算卡死** —— 那正是我们要它做的。

    E2E-4 实测（07:45:53 / 07:45:56 / 07:46:15 / 07:46:33）：writing 在后台跑，
    orchestrator 正确地说"Writing 在飞。不重复查进度。"，一字不差三次 →
    被 no_delta_repeat 停机。而 writing **5 分钟后就跑完了**，停机纯属白挨一刀，
    项目从此空转 21.9 小时。

    症状是"模型重复"，根因是"框架在没事时反复问它" + "把正确的稳定状态当卡死"。
    """
    _fast(monkeypatch, first_budget=0.05)
    st = _state(tmp_path)
    d = _inflight_child(st.root.parent)
    cs = chat_mod.ChatState()

    async def _go():
        for _ in range(8):
            # 子节点静默（正卡在一次长工具调用里 —— 事故现场就是这样）
            ok = await chat_mod._queue_continuous_followup(
                st, cs, WAITING_REPLY, reason="turn_finished")
            if not ok:
                return False
        return True

    assert asyncio.run(_go()) is True, "子节点在飞时说'我在等'不该被判卡死停机"
    assert st.hook_state["continuous_phase"] == "running"
    tr = st.transcript_path.read_text(encoding="utf-8")
    assert "no_delta_repeat" not in tr


def test_still_stops_when_nothing_is_running(tmp_path, monkeypatch):
    """什么都没跑却原地重复 → 仍然该停（别把卡死检测整个废掉）。"""
    _fast(monkeypatch)
    st = _state(tmp_path)
    cs = chat_mod.ChatState()

    async def _go():
        for _ in range(6):
            ok = await chat_mod._queue_continuous_followup(
                st, cs, WAITING_REPLY, reason="turn_finished")
            if not ok:
                return False
        return True

    assert asyncio.run(_go()) is False, "无子节点在飞 + 一字不差 = 真卡死，该停"
    assert st.hook_state["continuous_phase"] == "aborted"


def test_agent_check_in_controls_how_long_we_wait(tmp_path, monkeypatch):
    """agent 说等多久就等多久 —— 框架不再写死阶梯。"""
    from core.session_driver import next_action

    st = _state(tmp_path)
    _inflight_child(st.root.parent)
    waits = _record_waits(monkeypatch)

    async def _go():
        await next_action(st, WAITING_REPLY, reason="turn_finished")
        waits.clear()
        st.hook_state["continuous_check_in_s"] = 3600
        return await next_action(st, WAITING_REPLY, reason="turn_finished")

    action = asyncio.run(_go())
    # The driver returns a separate delay for follow-up delivery.
    assert action.kind == "prompt"
    assert action.waited["woke_on"] == "check_in_elapsed"
    assert sum(waits) == action.waited["waited_seconds"] == 3600
    assert st.hook_state["continuous_check_in_s"] == 3600
