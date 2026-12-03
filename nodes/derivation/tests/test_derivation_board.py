"""推导进度板：框架现算，不是模型自报。

## 这块板子的判据

板子的价值全在**它说的是不是当前真相**。一块永远挂着已经修好的东西的板子，
两轮之后就没人看了 —— 所以最重要的一条测试不是"failed 会显示"，
而是"**补上适用域重验之后 failed 会从板上消失**"。

体积也是判据的一部分：verified 的式子不上板（它们是历史，占板面不产生
决策），这与"局面只出计数与单行摘要"是同一条硬约束。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from core.bootstrap import bootstrap  # noqa: E402
from shared.tools.library import derivation_check as D  # noqa: E402


class _Ctx:
    """够 hook 用的最小 HookContext 替身。"""

    def __init__(self, state, turn=1):
        self.state = state
        self.turn = turn


class _State:
    def __init__(self, tmp_path: Path):
        self.transcript_path = tmp_path / "transcript.jsonl"
        self.transcript_path.touch()
        self.hook_state: dict = {}

    def append_transcript(self, event_type: str, **payload):
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event": event_type, **payload},
                               ensure_ascii=False, default=str) + "\n")


def _hooks():
    """拿到本节点注册的 hook（bootstrap 会 import nodes/derivation/hooks.py）。"""
    bootstrap()
    from core.loop_hooks import get_loop_hook

    hook = get_loop_hook("derivation_board")
    assert hook is not None, "derivation_board 没注册 —— bootstrap 没 import 到 hooks.py"
    return hook


def _inject(hook, state, turn=1) -> str:
    msgs = hook.on_turn_start(_Ctx(state, turn))
    return "\n".join(m.content for m in (msgs or []))


def test_empty_ledger_injects_nothing(tmp_path):
    """一次没验过 → 不占板面。空板子比没有板子更糟：它教模型忽略这块区域。"""
    assert _inject(_hooks(), _State(tmp_path)) == ""


def test_the_board_counts_what_was_verified(tmp_path):
    hook, state = _hooks(), _State(tmp_path)
    asyncio.run(D._check_step(state, "(a+b)**2", "a**2+2*a*b+b**2"))
    board = _inject(hook, state)
    assert "已验式子 1 条" in board
    assert "verified=1" in board


def test_failures_are_listed_but_successes_are_not(tmp_path):
    """还红着的上板，验过的不上 —— 板面留给要做的事。"""
    hook, state = _hooks(), _State(tmp_path)
    asyncio.run(D._check_step(state, "(a+b)**2", "a**2+2*a*b+b**2"))   # verified
    asyncio.run(D._check_step(state, "exp(x+y)", "exp(x)+exp(y)"))     # failed
    board = _inject(hook, state)
    assert "不成立" in board
    assert "exp(x + y)" in board or "exp(x+y)" in board
    assert "(a+b)**2" not in board and "a**2+2*a*b+b**2" not in board, (
        "verified 的式子不该占板面 —— 它是历史，不产生决策")


def test_a_repaired_step_leaves_the_board(tmp_path):
    """★ 最重要的一条：补上适用域重验之后，它必须从板上消失。

    取"曾经 failed 过"会让板子永远挂着已经修好的东西 ——
    而一块永远在喊狼来了的板子，两轮之后就没人看了。
    """
    hook, state = _hooks(), _State(tmp_path)
    asyncio.run(D._check_step(state, "sqrt(x**2)", "x"))
    assert "不成立" in _inject(hook, state), "先得真的红起来"

    asyncio.run(D._check_step(state, "sqrt(x**2)", "x",
                              assumptions={"x": "positive"}))
    state.hook_state.clear()          # 清签名，强制重渲染
    repaired = _inject(hook, state)
    assert "不成立" not in repaired, "补假设重验之后不该还挂在板上"
    assert "verified=1" in repaired


def test_the_board_does_not_repeat_itself(tmp_path):
    """账本没变就不再注入 —— 每轮重推同一块板子是在给 context 交租金。"""
    hook, state = _hooks(), _State(tmp_path)
    asyncio.run(D._check_step(state, "(a+b)**2", "a**2+2*a*b+b**2"))
    assert _inject(hook, state, turn=1) != ""
    assert _inject(hook, state, turn=2) == "", "第二轮账本没变，不该重复注入"

    asyncio.run(D._check_step(state, "exp(x+y)", "exp(x)+exp(y)"))
    assert _inject(hook, state, turn=3) != "", "新验了一条，板子该更新"


def test_numeric_only_steps_are_flagged(tmp_path):
    hook, state = _hooks(), _State(tmp_path)
    result = asyncio.run(D._check_step(state, "sin(x)**2+cos(x)**2", "1"))
    if result["verification"]["status"] == "numerically_supported":
        assert "只有数值支持" in _inject(hook, state)


# ── 收尾闸 ──────────────────────────────────────────────────────────────────







def test_the_hook_is_wired_into_the_harness():
    """机制存在 ≠ 接到路径：harness.yaml 里要真的启用了它。"""
    from core.loader import load_harness

    bootstrap()
    harness = load_harness("derivation")
    assert "derivation_board" in (harness.loop_hooks or []), (
        "hook 注册了但节点没启用 —— 那它等于不存在")
    assert "write_scratchpad" in (harness.tools or []), (
        "启用了 scratchpad hook 就得配 write_scratchpad 工具，"
        "否则引导里教的做法模型做不到（文案许诺的能力，API 得给得出）")


# ── 收尾闸的第二条：你答的是题目问的那个问题吗 ──────────────────────────────
#
# 2026-08-23 三臂对照的真实案例：一道题问**振幅**共振曲线的半高全宽，
# 模型算出了**功率**的半高宽。它的账本 **10 次验证全 verified、0 次 failed** ——
# 每一步都对，算出的量本身也没错，错在**回答的不是题目问的那个问题**。
#
# `check_step` 保证"这一步的变换成立"，验不出"你在回答另一个问题"。
# 框架能做的是**把两句话并排摆出来**（机械），判断切不切题归模型（语义）。


class _StateWithPrereg(_State):
    """带冻结 prereg 与一份 derivation_log 的 state。

    ⚠️ 替身必须遵守真 State 的契约（2026-08-23 血的教训）：
    `list_artifacts()` 返回的条目**只有 {id, type, name}**，不带 metadata；
    要读内容必须 `read_artifact(id)`（见 core/state.py 里 entry 的构造）。

    上一版替身的 list_artifacts 直接返回了带 metadata 的完整记录 —— 于是
    被测代码里 `art.get("metadata")` 这个**永远读到空**的写法在测试里一路绿灯，
    真跑时每次都误判成"没有 main_result"。**替身遮住了被测的真实契约**：
    替身比真货宽容一分，就有一分的错漏测不出来。

    末尾 `test_the_stub_matches_the_real_state_contract` 用真 State 钉住这条，
    防止替身再次漂移。
    """

    def __init__(self, tmp_path, proposition: str, main_statement: str,
                 main_expression: str = "", frozen: bool = False):
        super().__init__(tmp_path)
        self._prereg = f"""## Research Questions

### Q1: 测试问题
- output_kind: 一条命题的裁决
- proposition: {proposition}
- 闭合条件:
```yaml
- id: X
  statement: "随便一条"
```
"""
        self._main = {"statement": main_statement, "expression": main_expression}
        self._frozen = frozen

    def _records(self) -> list[dict]:
        """完整记录 —— 只有 read_artifact 看得到这一层。"""
        log_metadata: dict = {"frozen": self._frozen}
        if self._main.get("statement") or self._main.get("expression"):
            log_metadata["main_result"] = self._main
        return [
            {"id": "pre_registration__T", "type": "pre_registration",
             "name": "T", "content": self._prereg, "metadata": {"frozen": True}},
            {"id": "derivation_log__T", "type": "derivation_log",
             "name": "T", "metadata": log_metadata},
        ]

    def list_artifacts(self):
        # 与真 State 一致：**只有摘要三件套**。
        return [{k: r[k] for k in ("id", "type", "name")} for r in self._records()]

    def read_artifact(self, artifact_id):
        for r in self._records():
            if r["id"] == artifact_id:
                return r
        return None








def _unfinished_log(tmp_path, *, frozen: bool) -> _StateWithPrereg:
    """有 derivation_log、但 main_result 缺失（可选：还没冻结）—— 真事故形态。"""
    return _StateWithPrereg(tmp_path, proposition="振幅共振曲线的半高全宽",
                            main_statement="", main_expression="", frozen=frozen)










# ── 替身与真货的契约 ────────────────────────────────────────────────────────

def test_the_stub_matches_the_real_state_contract(tmp_path):
    """★ 用**真 State** 钉住 list_artifacts 的返回形状。

    2026-08-23：上一版替身的 list_artifacts 返回了带 metadata 的完整记录，
    而真 State 只返回 {id, type, name}。被测代码里 `art.get("metadata")`
    因此永远读到空 —— 单元测试一路绿灯，真跑每次都误判成"没有 main_result"。

    **替身比真货宽容一分，就有一分的错漏测不出来。** 这条测试不测业务，
    只测"我的替身有没有在撒谎"：真 State 存一份产物，列举出来的条目必须
    **不含** metadata，内容必须靠 read_artifact 才拿得到。
    """
    from core.state import State

    bootstrap()
    real = State(run_id="r-contract", node_type="derivation",
                 root=tmp_path / "run")
    real.save_artifact("derivation_log", "t", "正文",
                       metadata={"main_result": {"statement": "结论"}})

    listed = [a for a in real.list_artifacts() if a.get("type") == "derivation_log"]
    assert listed, "存进去了却列不出来"
    assert "metadata" not in listed[0], (
        "真 State 的 list_artifacts 开始带 metadata 了 —— "
        "那么 hooks 里那句 read_artifact 可以简化；"
        "但在此之前，依赖 list_artifacts 拿 metadata 的代码全是空读")

    full = real.read_artifact(listed[0]["id"])
    assert (full.get("metadata") or {}).get("main_result"), (
        "read_artifact 也读不到 metadata —— 那 hook 无论怎么写都拿不到主结果")




def test_quality_board_has_no_completion_authority(tmp_path):
    hook, state = _hooks(), _State(tmp_path)
    asyncio.run(D._check_step(state, "exp(x+y)", "exp(x)+exp(y)"))
    assert hook.on_before_finish is None
    message = hook.on_turn_start(_Ctx(state))
    assert message and "failed=1" in message[0].content
