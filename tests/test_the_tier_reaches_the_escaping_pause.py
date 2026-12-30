"""pause 的归宿只在 worker 的操作出口判一次：给人，还是按档位在进程内消化。

## 现场（2026-09-09 node20，qinp 的课题）

09:23 切成「连续」，worker 当场收到 `["*"]`。此后 09:38、09:47、16:04、16:07 每一张
post-node 决策卡照样停下问人。`auto_resume_pauses`（连续档就地消化非高危 pause）
散在三处才有意义的地方（等后台子节点、turn 逃逸、answer 逃逸），只接通了第一处。
所有操作在发布结果前通过同一个入口处理审批。
"""
from __future__ import annotations

import ast
import pathlib
from unittest.mock import AsyncMock

import pytest

from core import pause, session_driver
from core.bootstrap import bootstrap
from tests.test_execution_lifecycle import Answers, call, session

_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _calls_in(fn: ast.AST) -> set[str]:
    return {
        getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
    }


def test_operations_share_one_inbox_lifetime_and_one_approval_policy() -> None:
    tree = ast.parse((_ROOT / "platform_runtime.py").read_text(encoding="utf-8"))
    session_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PlatformSession")
    calls = {fn.name: _calls_in(fn) for fn in session_cls.body
             if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert {name for name, body in calls.items() if "_operation_start" in body} == {"_run_operation"}
    assert {"_inbox_consumer", "_finish_work"} <= calls["_run_operation"]
    assert {name for name, body in calls.items() if "_auto_resume_pauses" in body} == {"_finish_work"}

    tree = ast.parse((_ROOT / "core" / "session_driver.py").read_text(encoding="utf-8"))
    run_turn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_turn")
    assert "auto_resume_pauses" not in _calls_in(run_turn), "脊柱里又长出了一处散着的判断"


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_each_pause_consults_the_current_policy_once_before_publication(tmp_path, resume):
    bootstrap()
    ask = call("request_human_input", {
        "question": "Which data?", "options": ["Local", "Public"], "recommended_option_index": 0,
    })
    worker = session(tmp_path, Answers(ask), ["request_human_input"])
    policy = AsyncMock(return_value=None)
    worker._auto_resume_pauses = policy
    published = []
    worker._event_sink = lambda kind, **kw: published.append(kind)
    first = await worker.turn("turn", "Study the data")
    policy.assert_awaited_once_with()
    assert first["status"] == "paused" and published.count("pause_required") == 1
    policy.reset_mock()
    published.clear()
    if resume:
        async def accept():
            pause.clear_pause(pause.get_deepest_paused().run_id)
            return "completed", "auto-answered"
        policy.side_effect = accept
    result = await worker.answer("review", first["pause_id"], "", review_pending=True)
    policy.assert_awaited_once_with()
    assert published.count("result") == 1
    if resume:
        assert (result["status"], result["final_text"]) == ("completed", "auto-answered")
        assert "pause_required" not in published
    else:
        assert result["status"] == "paused" and result["pause_id"] == first["pause_id"]
        assert published.count("pause_required") == 1


def test_the_platform_no_longer_ships_a_dead_environment_switch() -> None:
    text = (_ROOT / "platform" / "backend" / "app" / "services" / "harness_sessions.py").read_text(
        encoding="utf-8"
    )
    assert 'child_env["HARNESS_AUTO_APPROVE"]' not in text


def test_auto_resume_lives_in_the_shared_spine() -> None:
    assert callable(session_driver.auto_resume_pauses)
