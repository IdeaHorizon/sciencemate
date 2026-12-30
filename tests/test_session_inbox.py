"""会话邮箱：话怎么进来、怎么被消费、以及每条的终局（RFC D12 + P1-2）。

这个文件接替 `test_interrupt_inbox.py`。被接替的那套验的是**文件投递**
（写目录、rename、轮询、坏文件挪走…），而那整条投递面已经退休 ——
它当初存在的理由是"协议不能多路复用"，那件事在 P1-1 修好了。

保留下来的是**语义**，一条不少：顺序、有界、空话拒收、超长截断、
message_id 全程带着、停止机械不过模型、停止作废排队的话。
新增的是 D12 要求的两件：每条消息必有终局，以及毒丸熔断在消费路径上。

## 2026-08-24：停止搬出了这个队列

停止曾经是队列里的一条 `KIND_STOP`。队列必须有人取，而消费者的寿命绑在
"某一种操作"上 —— `answer` 那条路一个都没有，于是自主档的停止按钮**完全
失效**（node20 会话 a6f156e4：19 次点击、19 条 received、0 条 consumed）。
现在停止在分发点同步施加，不入队。这个文件因此分成两半：队列只管话，
停止的行为验在 `stop_now` / 分发点上，判据是「不管有没有消费者都生效」。
"""
from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

import pytest

from core import cancellation, session_inbox
from core.session_inbox import KIND_MESSAGE, Inbox, make


def _msg(text: str = "换个思路", **kwargs):
    return make(KIND_MESSAGE, text, **kwargs)


# ── 队列语义（原文件里那些，去掉文件系统的部分）──────────────────────────────

def test_order_is_delivery_order() -> None:
    """连按几次回车时顺序不能乱 —— 后一句常常是对前一句的补充。"""
    inbox = Inbox()
    for text in ("先别用 CNKI", "补充：优先英文库", "再补一句"):
        inbox.put(_msg(text))
    seen = []
    while (item := inbox.take()) is not None:
        seen.append(item.text)
    assert seen == ["先别用 CNKI", "补充：优先英文库", "再补一句"]


def test_empty_text_is_rejected_at_the_boundary() -> None:
    """空话不许进 —— 否则 agent 会为一句空白跑一个决策轮，白烧钱。"""
    with pytest.raises(ValueError):
        _msg("   ")


def test_overlong_text_is_truncated_not_rejected() -> None:
    """误粘一整个文件时截断，而不是拒收：人的本意通常在开头。"""
    item = _msg("x" * (session_inbox.MAX_TEXT_CHARS + 500))
    assert len(item.text) < session_inbox.MAX_TEXT_CHARS + 100
    assert item.text.startswith("x" * 100)
    assert "截断" in item.text


def test_stop_is_not_a_queue_item_at_all() -> None:
    """停止不再是一种可入队的东西 —— 这是"信号不进消息队列"的机械判据。

    它曾经是 `KIND_STOP`。造得出这条条目，就意味着它要等人来取，而"谁来取"
    的答案是一份会变长的操作名单 —— 那正是 08-24 停止失效的出处。
    """
    assert session_inbox.KINDS == (KIND_MESSAGE,)
    assert not hasattr(session_inbox, "KIND_STOP")
    with pytest.raises(ValueError, match="unknown inbox kind"):
        make("stop", "停止当前轮")


def test_unknown_kind_is_rejected_at_the_boundary() -> None:
    """拼错的 kind 在造它的那一刻就炸，不是被静默当成 message。"""
    with pytest.raises(ValueError, match="unknown inbox kind"):
        make("stopp", "停")


def test_message_id_is_carried_all_the_way() -> None:
    """App Server 落了消息行才投递，worker 的回执和答复靠它锚回那条消息。
    丢了它，答复只能挂进 run 的活动窗口，渲染在提问上面（2026-08-18 实测）。"""
    inbox = Inbox()
    inbox.put(_msg("跑的怎么样了？", message_id="msg-80112a58"))
    assert inbox.take().message_id == "msg-80112a58"


# ── 每条消息必有终局（D12）──────────────────────────────────────────────────

def test_claim_transfers_ownership_before_any_work_begins():
    inbox = Inbox()
    first, second = _msg("first"), _msg("second")
    inbox.put(first)
    inbox.put(second)
    assert inbox.take() is first
    assert inbox.drain_pending() == [second]
    assert inbox.take() is None


@pytest.mark.asyncio
async def test_failed_effect_is_not_replayed_and_next_message_runs(tmp_path):
    from platform_runtime import PlatformSession

    session, state, _ = _stop_probe(tmp_path)
    writes = []
    async def handle(item):
        writes.append(item.message_id)
        if item.message_id == "first":
            raise ValueError("failure after write")

    session._handle_drained_interrupt = handle
    for key in ("first", "next"):
        session._inbox.put(_msg(key, message_id=key))
    await PlatformSession.consume_inbox(session)
    assert writes == ["first", "next"]
    assert [(r["event"], r["message_id"]) for r in _transcript(state)
            if r["event"] in {"user_interrupt_failed", "inbox_item_consumed"}] == [
                ("user_interrupt_failed", "first"), ("inbox_item_consumed", "next")]


# ── 停止：到达即生效，不依赖任何消费者（platform_runtime）───────────────────


def _stop_probe(tmp_path: Path, *, operation_active: bool = True):
    """一个刚好够 `stop_now` 用的会话替身 —— 方法全绑**真的**那几个。

    绑真方法而不是塞假的：手工替身一旦和真对象分叉，测的就是替身
    （[[替身遮住被测实现]]）。
    """
    import platform_runtime
    from core.state import State

    state = State.new(node_type="_orchestrator", base_dir=tmp_path)
    emitted: list[dict] = []
    session = types.SimpleNamespace(
        state=state,
        request_id="req-1",
        _inbox=Inbox(),
        _operation_active=operation_active,
        _suppress_terminal_result=False,
        _app_binding={"run_id": "run-1"},
        _wake=None,
        # 第一位是帧类型（"progress"），字段里另有 event="user.stop" ——
        # 参数名不能叫 event，会跟字段撞。
        emit=lambda frame, **fields: emitted.append({"frame": frame, **fields}),
    )
    for name in ("_wake_signal", "stop_now"):
        setattr(session, name, types.MethodType(
            getattr(platform_runtime.PlatformSession, name), session))
    return session, state, emitted


def _transcript(state) -> list[dict]:
    return [json.loads(line) for line
            in state.transcript_path.read_text(encoding="utf-8").splitlines() if line]


def test_stop_takes_effect_with_no_consumer_running(tmp_path: Path) -> None:
    """**08-24 事故的回放**：没有任何收件箱消费者时，停止照样生效。

    当天的现场：无人值守跑到高危点 paused → 平台走 `answer` 答复并续跑，
    而 `answer` 这条路从来没有开过消费者。用户点 19 次，19 条
    `inbox_item_received`、**0 条 consumed**，停止后 12 分钟 agent 还在调工具。

    所以判据不是"消费者取走之后停止会生效"，而是**根本不问有没有消费者**：
    这个测试全程没有事件循环、没有 drain 任务、没有跑轮 —— 停止仍须落地。
    """
    session, state, emitted = _stop_probe(tmp_path)

    occupancy = session.stop_now(author="u1")

    assert cancellation.signal_for(state)["requested_by"] == "user_stop:u1"
    assert occupancy == "working"
    assert [e["frame"] for e in emitted] == ["progress"]
    assert emitted[0]["event"] == "user.stop"
    received = [r for r in _transcript(state) if r.get("event") == "user_stop_received"]
    assert received and received[0]["author"] == "u1"


def test_the_stop_op_applies_at_the_dispatch_point(tmp_path: Path) -> None:
    """走**真入口**（`_handle_management_op`）：op=stop 进门就生效，不入队。

    ⚠️ 这条是本文件里唯一咬得住"接线"的测试，别删。其余几条直接调
    `stop_now`，验的是那个方法自己对不对；而 08-24 的 bug 根本不在方法里，
    在**入口把 stop 变成了一条队列条目**。变异实测：把这一行接线换成
    `occupancy = "working"`（假装收下、什么也不做），只调 stop_now 的那些
    测试全绿 —— 正是当天生产的形状（后端 200、agent 照跑）。
    """
    import platform_runtime

    session, state, _ = _stop_probe(tmp_path)
    session._authorized_risk_classes = []
    accepted: list[dict] = []
    session.emit = lambda frame, **f: accepted.append({"frame": frame, **f})

    asyncio.run(platform_runtime._handle_management_op(
        session, "stop", {"author": "u1", "run_id": "run-1"}, "req-stop-1"))

    assert cancellation.signal_for(state)["requested_by"] == "user_stop:u1", (
        "op=stop 走完真入口之后 kill_signal 没落地 —— 接线断了，"
        "而后端仍会如实回 200「已送达」"
    )
    assert len(session._inbox) == 0, "停止又变回队列条目了 —— 它就会重新需要一个消费者"
    ack = [e for e in accepted if e["frame"] == "accepted"]
    assert ack and ack[0]["item_id"] == "", "停止没有队列条目，回执不该编一个 item_id"


def test_the_interject_op_still_goes_through_the_queue(tmp_path: Path) -> None:
    """同一个入口的另一半：话仍然入队（它需要一轮真实待命轮才能回答）。

    与上一条成对 —— 只删停止那条分支，别把插话也一起"简化"掉。
    """
    import platform_runtime

    session, state, _ = _stop_probe(tmp_path)
    session._authorized_risk_classes = []
    accepted: list[dict] = []
    session.emit = lambda frame, **f: accepted.append({"frame": frame, **f})
    session.receive = types.MethodType(
        platform_runtime.PlatformSession.receive, session)

    asyncio.run(platform_runtime._handle_management_op(
        session, "interject", {"author": "u1", "text": "先别用 CNKI"}, "req-say-1"))

    assert len(session._inbox) == 1
    assert session._inbox.take().text == "先别用 CNKI"
    assert cancellation.signal_for(state) is None, "插话不该顺手把这一轮停了"


def test_stop_never_asks_the_model(tmp_path: Path) -> None:
    """停止是一个布尔：直接写 kill_signal，不跑待命轮（不烧模型、不会判错）。

    判据落在"它够不够得着模型"上：替身连 harness/client 都没有，一旦有人
    把停止改回走 `_handle_drained_interrupt`（那条路要 `chat._handle_interrupt`），
    这里就会 AttributeError 而不是悄悄多烧一轮。
    """
    session, state, _ = _stop_probe(tmp_path)
    assert not hasattr(session, "client") and not hasattr(session, "harness")

    session.stop_now(author="u1")

    assert cancellation.signal_for(state)
    assert not any(r.get("event") == "user_interrupt_received"
                   for r in _transcript(state))


def test_stop_supersedes_the_words_queued_for_this_turn(tmp_path: Path) -> None:
    """那些话是说给"这一轮"听的，而这一轮马上就没了。

    作废本身是旧语义（原来由 `Inbox.put` 在收下 stop 时做）；停止搬出队列
    之后，它由**施加停止的那一处**做 —— 同一件事，发生在它真正发生的地方。
    每条都必须说出口（终局 = superseded），不能就那么躺着。
    """
    session, state, _ = _stop_probe(tmp_path)
    session._inbox.put(_msg("先别用 CNKI"))
    session._inbox.put(_msg("补充：优先英文库"))

    session.stop_now(author="u1")

    assert len(session._inbox) == 0
    gone = [r for r in _transcript(state) if r.get("event") == "inbox_item_superseded"]
    assert len(gone) == 2
    assert {r["reason"] for r in gone} == {"stop_cancels_queued_messages"}


def test_stop_wakes_a_parked_loop(tmp_path: Path) -> None:
    import platform_runtime

    async def go():
        owner, state, _ = _stop_probe(tmp_path)
        cancellation.begin(state)
        parked = asyncio.create_task(
            platform_runtime.PlatformSession._park_until_woken(owner, 3600)
        )
        await asyncio.sleep(.01)
        owner.stop_now(author="user")
        assert await asyncio.wait_for(parked, 1)
        assert not owner._wake_signal().is_set(), "stopping must not impersonate an inbox message"
    asyncio.run(go())


# ── 消费者：一份实现，嵌套时只有最外层负责 ──────────────────────────────────


@pytest.mark.asyncio
async def test_exactly_one_inbox_consumer_when_nested(tmp_path: Path) -> None:
    """`run_unattended` 套着 `turn` 时，收件箱只能有一个消费者。

    这曾经是两份手写的记账，而 `run_unattended` 那份**忘了加计数** —— 于是
    内层每个 turn 都自认最外层，两个消费者抢同一个收件箱（正是那段注释声称
    要避免的"同一条话被处理两次"）。两份抄件只改对一份，分叉时两边都不报错。
    """
    import platform_runtime

    started = 0

    async def _fake_drain(self) -> None:
        nonlocal started
        started += 1
        while self._inbox_consumers > 0:
            await asyncio.sleep(0)

    import asyncio

    drained = 0

    async def _fake_consume(self) -> bool:
        # 收尾排空（"每条消息必有终局"）也走这个 stub —— 桩要满足被测方法的
        # 完整契约，否则测的是一个现实里不存在的对象。
        nonlocal drained
        drained += 1
        return False

    session = types.SimpleNamespace(
        _inbox_consumers=0,
        state=types.SimpleNamespace(append_transcript=lambda *a, **k: None),
    )
    session._drain_interrupts_forever = types.MethodType(_fake_drain, session)
    session.consume_inbox = types.MethodType(_fake_consume, session)
    ctx = types.MethodType(platform_runtime.PlatformSession._inbox_consumer, session)

    async with ctx():                          # 外层（run_unattended）
        await asyncio.sleep(0)
        assert started == 1
        async with ctx():                      # 内层（turn）
            await asyncio.sleep(0)
            assert started == 1, "内层又开了一个 —— 两个消费者抢同一个收件箱"
        assert session._inbox_consumers == 1, "内层退出把外层的账也销了"
    assert session._inbox_consumers == 0
    # 最外层退出时必须再排空一次：只 cancel 不排空，排队的话就凭空消失
    # （2026-08-31 实测 received=5 / consumed=2 / superseded=0）。
    assert drained == 1, "最外层收尾没有排空邮箱"


@pytest.mark.asyncio
async def test_operation_end_does_not_cancel_and_repeat_an_inflight_tool():
    import asyncio

    import platform_runtime

    entered, release = asyncio.Event(), asyncio.Event()
    calls, writes = 0, 0

    async def consume(self):
        nonlocal calls, writes
        if entered.is_set():
            return False
        calls += 1
        entered.set()
        await release.wait()
        writes += 1
        return True

    session = types.SimpleNamespace(
        _inbox_consumers=0, INTERRUPT_POLL_S=0.01,
        state=types.SimpleNamespace(append_transcript=lambda *a, **kw: None),
    )
    session.consume_inbox = types.MethodType(consume, session)
    session._drain_interrupts_forever = types.MethodType(
        platform_runtime.PlatformSession._drain_interrupts_forever, session,
    )
    context = types.MethodType(platform_runtime.PlatformSession._inbox_consumer, session)

    async def operation():
        async with context():
            await entered.wait()

    task = asyncio.create_task(operation())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        await asyncio.wait_for(task, 1)
        assert calls == writes == 1
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_background_and_wake_drains_cannot_handle_the_same_message_twice(tmp_path):
    import asyncio

    import platform_runtime

    session, state, _ = _stop_probe(tmp_path)
    session._inbox.put(_msg("写下新安排"))
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    async def handle(item):
        effects.append(item.item_id)
        entered.set()
        await release.wait()

    session._handle_drained_interrupt = handle
    consume = types.MethodType(platform_runtime.PlatformSession.consume_inbox, session)
    first = asyncio.create_task(consume())
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(consume())
        await asyncio.sleep(0)
        assert len(effects) == 1
        release.set()
        assert await asyncio.wait_for(first, 1) is True
        assert await asyncio.wait_for(second, 1) is False
        assert len(effects) == 1 and len(session._inbox) == 0
        assert sum(e["event"] == "inbox_item_consumed" for e in _transcript(state)) == 1
    finally:
        release.set()
        tasks = [t for t in (first, second) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)



@pytest.mark.asyncio
async def test_scoped_steering_refuses_the_previous_or_stopping_turn(tmp_path):
    from platform_runtime import _handle_management_op, RequestError, PlatformSession

    session, state, _ = _stop_probe(tmp_path)
    session.receive = types.MethodType(PlatformSession.receive, session)
    session._inbox_consumers = 1
    async def steer(target):
        await _handle_management_op(session, "interject", {"run_id": target, "text": "note"}, "msg")
    with pytest.raises(RequestError, match="no longer accepts") as stale:
        await steer("previous")
    assert stale.value.details["reason"] == "run_mismatch"
    session._inbox_consumers = 0
    with pytest.raises(RequestError, match="no longer accepts") as closed:
        await steer("run-1")
    assert closed.value.details["reason"] == "inbox_closed"
    session._inbox_consumers = 1
    await steer("run-1")
    assert len(session._inbox) == 1
    session.stop_now(author="user")
    with pytest.raises(RequestError, match="no longer accepts") as stopping:
        await steer("run-1")
    assert stopping.value.details["reason"] == "stopping"
    assert not session._inbox
