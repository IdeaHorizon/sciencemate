"""调度器的认知与实际节点集合不能分叉。

## 这条测试防的是什么

2026-08-23 真跑抓到：`observation` 和 `derivation` 早就存在、`callable_nodes`
是 `["*"]`、框架也扫盘注入了它们的输入契约 —— 但 `_orchestrator` 的引导里
点名次数是 **1 和 0**（对比 writing 20 / experiment 17 / hypothesis 14）。
那张「先读这张表再调度」的分类表里，producing 一行只写了三个节点。

后果不是派不了，是**没有依据去判断该不该派**：真跑里调度器面对一道命题裁决
题直接自己答了 —— 答案数学上完全正确，但只有自述，没有验证章、没有假设账本、
没有冻结时间戳。同一道题派 derivation 跑得到 17 轮 + 6 条账本可反查的章。

## 判据：扫盘对比，不是断言字符串在不在

「断言文案还在 ≈ 什么都没断言」。这里测的是**两个集合相等**：
框架实际存在的 producing 节点，和调度器实际收到的运行时契约分类。
调度用途仍在引导中说明；分类只从各节点声明投影，不再维护第二张手写名单。

新增一个 producing 节点却忘了让调度器知道，这条测试会红 —— 而这正是
2026-08-23 那个缺陷的形态（机制到位、认知缺席）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from core.bootstrap import bootstrap  # noqa: E402
from core.loader import list_harnesses, load_harness  # noqa: E402


@pytest.fixture(autouse=True)
def _boot():
    bootstrap()


def _producing_nodes() -> set[str]:
    """框架里实际存在的 producing 节点（扫盘现算，不写名单）。"""
    out = set()
    for name in list_harnesses():
        if name.startswith("_"):
            continue
        try:
            harness = load_harness(name)
        except Exception:
            continue
        if not harness.is_service:
            out.add(name)
    return out


def _orchestrator_prompt() -> str:
    return load_harness("_orchestrator").system_prompt or ""


def _dispatch_guidance(tmp_path):
    from core import callee_policy, coordinator_tools, tool_registry
    from core.state import State

    state = State.new("_orchestrator", tmp_path)
    callee_policy.bind(state, load_harness(state.node_type))
    schemas = [tool_registry.to_openai_schema(tool_registry.get_tool("run_node"))]
    coordinator_tools.describe_delegations(schemas, state, compact=True)
    schema, = coordinator_tools.mounted(schemas, (), ())
    return schema["function"]["parameters"]["properties"]["node_type"]["description"]


def test_every_producing_node_is_named_in_the_dispatch_guidance(tmp_path):
    """Inspect the live dispatch schema, not a second list in the system prompt."""
    prompt = _dispatch_guidance(tmp_path)
    missing = sorted(n for n in _producing_nodes() if n not in prompt)
    assert not missing, (
        f"这些 producing 节点在 _orchestrator 引导里一次都没被点名：{missing}。\n"
        f"框架能派它们（callable_nodes + 契约扫盘注入），但调度器没有依据判断"
        f"**什么时候**该派 —— 2026-08-23 实测：derivation 因此在一道该派它的"
        f"命题裁决题上被跳过，调度器自己答了（答案对，但没有可核验记录）。")


def test_runtime_contracts_classify_all_producing_nodes_for_the_orchestrator(tmp_path):
    """The classification seen by the model must cover the actual node set."""
    import re
    from core.loop_hooks import HookContext
    from core.loop_hooks_builtin import _callee_contracts_on_turn_start
    from core.state import State

    harness = load_harness("_orchestrator")
    state = State.new("_orchestrator", tmp_path)
    state.hook_state["_callable_nodes"] = list(harness.callable_nodes)
    messages = _callee_contracts_on_turn_start(HookContext(
        harness=harness, state=state, messages=[], turn=1))
    assert messages, "The caller did not receive its callee contracts"
    body = "\n".join(message.content for message in messages)
    seen = set(re.findall(r"^### `([^`]+)`（producing）$", body, re.MULTILINE))
    assert seen == _producing_nodes(), f"Model-visible producing classification differs: {seen}"


def test_dispatch_follows_actual_work_instead_of_requiring_a_run_for_every_citation():
    prompt = _orchestrator_prompt()
    assert "按实际工作选择专业节点" in prompt
    assert "现有结果已经足够时直接使用" in prompt
    assert "不能仅因将被论文引用就重跑一次" in prompt
    assert "简单引理可以直接写清前提和证明" in prompt


def test_the_three_evidence_modalities_are_distinguished(tmp_path):
    """★ 三种取证方式的**种差**要写清 —— 不然调度器只能按名字猜。

    experiment / observation / derivation 是并列的取证方式，不是流程先后。
    最常见的误派是「算一下」听起来像跑东西 → 派给 experiment，
    而防伪造执行的闸拦不住偷换假设。
    """
    guide = _dispatch_guidance(tmp_path)
    for node, activity in (("experiment", "可重复测量"), ("observation", "可追溯的观测"),
                           ("derivation", "前提与推导")):
        brief = load_harness(node).delegation_summary
        assert activity in brief and brief in guide
