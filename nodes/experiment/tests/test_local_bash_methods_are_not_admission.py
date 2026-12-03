"""Local Bash source form is optional analysis, not a second execution permit."""
from __future__ import annotations

import asyncio
import json
import shlex

import pytest

from core import sandbox
from nodes.experiment.tools import bash_semantics, safe_bash
from nodes.experiment.tests.test_python_bounded_execution import _state


def _require_wall():
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)


@pytest.mark.parametrize('kind', ['find_exec', 'dynamic', 'script', 'syntax_error', 'ignore_errors'])
def test_local_methods_reach_the_actual_bash_runtime(tmp_path, kind):
    _require_wall()
    state, work = _state(tmp_path)
    (work / 'input.txt').write_text('observed\n')
    (work / 'run.sh').write_text("printf 'script result\\n' > result.txt\n")
    (work / 'Makefile').write_text("all:\n\tfalse\n\tprintf 'continued\\n' > result.txt\n")
    commands = {
        'find_exec': "find . -name input.txt -exec cat '{}' ';' > result.txt",
        'dynamic': "runner=printf; \"$runner\" 'dynamic result\\n' > result.txt",
        'script': 'bash run.sh',
        'syntax_error': 'if then',
        'ignore_errors': 'make -i',
    }
    try:
        result = asyncio.run(safe_bash._safe_run_bash(state, commands[kind], cwd=str(work), timeout=10))
        assert 'pause_event' not in result
        if kind == 'syntax_error':
            assert result['status'] == 'error', result
            assert result['returncode'] != 0
            assert 'syntax error' in result.get('stderr_tail', ''), result
        else:
            assert result['status'] == 'success', result
            expected = {'find_exec': 'observed', 'dynamic': 'dynamic result', 'script': 'script result', 'ignore_errors': 'continued'}
            assert (work / 'result.txt').read_text().strip() == expected[kind]
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


def test_missing_parser_does_not_disable_authorized_local_bash(tmp_path, monkeypatch):
    _require_wall()
    state, work = _state(tmp_path)
    monkeypatch.setattr(bash_semantics, '_PARSER', None)
    monkeypatch.setattr(bash_semantics, '_ANALYZER_UNAVAILABLE', 'fixture: parser unavailable')
    try:
        result = asyncio.run(safe_bash._safe_run_bash(state, "printf 'actual result\\n' > result.txt", cwd=str(work), timeout=10))
        assert result['status'] == 'success', result
        assert (work / 'result.txt').read_text() == 'actual result\n'
        events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
        assert any(event.get('event') == 'bash_static_observations' and event['observations'].get('analyzer_unavailable') for event in events)
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


def test_missing_parser_does_not_open_readonly_or_control_paths(tmp_path, monkeypatch):
    _require_wall()
    state, work = _state(tmp_path)
    readonly = work.parent / 'readonly-input'
    readonly.mkdir()
    source = readonly / 'input.txt'
    source.write_text('original\n')
    state.hook_state['path_roles'] = {'dependency_root': {'path': str(readonly), 'writable': False}}
    control = state.root / 'approvals'
    control.mkdir(exist_ok=True)
    monkeypatch.setattr(bash_semantics, '_PARSER', None)
    monkeypatch.setattr(bash_semantics, '_ANALYZER_UNAVAILABLE', 'fixture: parser unavailable')
    command = (f"printf forbidden > {shlex.quote(str(source))}; a=$?; "
               f"printf forbidden > {shlex.quote(str(control / 'injection'))}; b=$?; "
               "printf '%s,%s\\n' \"$a\" \"$b\" > result.txt")
    try:
        result = asyncio.run(safe_bash._safe_run_bash(state, command, cwd=str(work), timeout=10))
        assert result['status'] == 'success', result
        a, b = (work / 'result.txt').read_text().strip().split(',')
        assert a != '0' and b != '0'
        assert source.read_text() == 'original\n'
        assert not (control / 'injection').exists()
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


@pytest.mark.parametrize('command_kind', ['delete', 'exec'])
def test_find_child_methods_cannot_modify_actual_immutable_baseline(tmp_path, command_kind):
    _require_wall()
    state, work = _state(tmp_path)
    baseline = state.root / 'inputs' / 'baseline'
    baseline.mkdir(parents=True)
    source = baseline / 'input.o'
    source.write_text('original bytes\n')
    state.hook_state['path_roles'] = {'source_baseline_root': {'path': str(baseline), 'writable': False}}
    suffix = '-delete' if command_kind == 'delete' else "-exec rm '{}' ';'"
    (work / 'baseline-location.txt').write_text(str(baseline))
    # Resolve through runtime data to exercise the physical wall rather than
    # the useful early refusal of a statically known immutable target.
    command = f'root=$(cat baseline-location.txt); find "$root" -name input.o {suffix}'
    try:
        result = asyncio.run(safe_bash._safe_run_bash(state, command, cwd=str(work), timeout=10))
        assert result.get('returncode') is not None, result
        assert source.read_text() == 'original bytes\n'
        assert any(term in result.get('stderr_tail', '') for term in ('Operation not permitted', 'Read-only file system', 'Permission denied')), result
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)
