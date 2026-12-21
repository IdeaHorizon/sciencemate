"""Settled timeouts allow deliberate bounded continuation; unknown effects do not replay."""
from __future__ import annotations

import asyncio
import json
import shlex
import sys

import pytest

from core import sandbox, tool_registry
from core.agent_loop import run_loop
from core.conversation_store import UnconfirmedToolOutcome, unresolved_tool_calls
from core.harness import NodeHarness
from core.llm import LLMMessage
from nodes.experiment.tools import ledger, safe_bash, timeout_escalation
from nodes.experiment.tests.test_python_bounded_execution import _state


def _require_wall():
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)


@pytest.mark.parametrize("requested", [None, 1])
def test_actual_settled_timeout_can_be_followed_by_successful_same_sync_command(tmp_path, monkeypatch, requested):
    monkeypatch.setattr(sandbox, "FOREGROUND_COMMAND_SECONDS", 1)
    _require_wall()
    state, work = _state(tmp_path)
    code = "import time; from pathlib import Path; print('ACTUAL_PROGRESS', flush=True); time.sleep(1.5); Path('result.txt').write_text('completed')"
    command = shlex.quote(sys.executable) + ' -c ' + shlex.quote(code)
    try:
        first = asyncio.run(safe_bash._safe_run_bash(state, command, cwd=str(work), timeout=requested))
        assert first['status'] == 'timeout', first
        assert 'ACTUAL_PROGRESS' in first['partial_stdout']
        assert not (work / 'result.txt').exists()
        assert first['safe_to_retry'] is False  # Never turn this into automatic retry permission.
        second = asyncio.run(safe_bash._safe_run_bash(state, command, cwd=str(work), timeout=5))
        assert second['status'] == 'success', second
        assert (work / 'result.txt').read_text() == 'completed'
        assert timeout_escalation.timeout_count(state, command) == 1
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


def test_unknown_timeout_cleanup_stays_with_original_owner_and_cannot_blindly_replay(tmp_path, monkeypatch):
    _require_wall()
    state, work = _state(tmp_path)
    calls = []
    receipt = {'owner': {'run_id': state.run_id, 'tool_call_id': 'original'},
               'payload_status': 'timeout', 'payload_returncode': None,
               'scope': 'observed_tree', 'remaining': [{'pid': 999999}], 'safe_to_retry': False}
    async def unknown(*args, **kwargs):
        calls.append(args)
        return 'unknown', None, b'partial before timeout', ('HARNESS_PROCESS_TREE_UNCONFIRMED ' + json.dumps(receipt)).encode()
    monkeypatch.setattr(safe_bash, 'spawn_and_wait', unknown)
    arguments = {'cmd': 'sleep 0', 'cwd': str(work), 'timeout': 1}
    state.hook_state['_current_tool_call_id_being_executed'] = 'original'
    try:
        result = asyncio.run(safe_bash._safe_run_bash(state, **arguments))
        assert result['outcome'] == 'unknown' and result['do_not_resubmit']
        assert result['process_tree_receipt']['owner'] == receipt['owner']
        assert timeout_escalation.timeout_count(state, arguments['cmd']) == 0
        assert ledger.project_actions(ledger.open_ledger(state).records())[-1]['state'] == 'started'
        call = {'id': 'original', 'type': 'function', 'function': {'name': 'safe_run_bash', 'arguments': json.dumps(arguments)}}
        messages = [LLMMessage(role='assistant', tool_calls=[call]),
                    LLMMessage(role='tool', name='safe_run_bash', tool_call_id='original', content=json.dumps(result))]
        class NoModel:
            async def complete(self, *args, **kwargs):
                pytest.fail('an unreconciled child action must not request another model turn')
        harness = NodeHarness(node_type='experiment', system_prompt='owner recovery regression', tools=['safe_run_bash'], max_turns=1)
        with pytest.raises(UnconfirmedToolOutcome, match='reconciliation'):
            asyncio.run(run_loop(harness, state, messages, NoModel()))
        assert unresolved_tool_calls(messages) == {'original': 'safe_run_bash'}
        rejected = asyncio.run(tool_registry.execute('safe_run_bash', state, **arguments))
        assert rejected['error_code'] == 'unconfirmed_tool_outcome', rejected
        assert rejected['executed'] is False
        assert len(calls) == 1
    finally:
        state.hook_state.pop('_current_tool_call_id_being_executed', None)
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)
