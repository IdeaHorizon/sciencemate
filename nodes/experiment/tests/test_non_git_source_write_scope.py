"""Owned source edits use the actual write domain without another approval."""
from __future__ import annotations

import asyncio
import shlex

import pytest

from core import sandbox
from nodes.experiment.tools import safe_bash
from nodes.experiment.tests.test_python_bounded_execution import _state


def _require_wall():
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)


def _source(tmp_path, *, writable=True, role='source_worktree_root'):
    state, work = _state(tmp_path)
    source = work.parent / 'editable-source'
    source.mkdir()
    target = source / 'model.py'
    target.write_text('original\n')
    state.hook_state['path_roles'] = {role: {'path': str(source), 'writable': writable}}
    assert not (source / '.git').exists()
    assert sandbox.model_path_is_writable(state, source)
    return state, work, source, target


@pytest.mark.parametrize('method', ['python', 'bash', 'write_file'])
def test_non_git_source_in_the_owned_write_domain_needs_no_extra_approval(tmp_path, method):
    _require_wall()
    state, work, source, target = _source(tmp_path)
    if method == 'python':
        executor = safe_bash._safe_execute_python
        arguments = {'code': f"from pathlib import Path\nPath({str(target)!r}).write_text('changed\\n')", 'cwd': str(work), 'timeout': 30}
    elif method == 'bash':
        executor = safe_bash._safe_run_bash
        arguments = {'cmd': f"printf 'changed\\n' > {shlex.quote(str(target))}", 'cwd': str(work), 'timeout': 30}
    else:
        executor = safe_bash._safe_write_file
        arguments = {'path': str(target), 'content': 'changed\n'}
    try:
        result = asyncio.run(executor(state, **arguments))
        assert result['status'] == 'success', result
        assert target.read_text() == 'changed\n'
        assert not (source / '.git').exists()
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


@pytest.mark.parametrize('marker', ['', '# fix_source\n', '# SourceFixer\n'])
def test_method_names_in_python_do_not_add_a_source_approval(tmp_path, marker):
    state, work, source, target = _source(tmp_path)
    code = marker + f"open({str(target)!r}, 'w').write('changed')"
    result = safe_bash._scope_guard_python(state, code, cwd=str(work))
    assert result is None, result
    assert target.read_text() == 'original\n'


@pytest.mark.parametrize('method', ['python', 'bash', 'write_file'])
@pytest.mark.parametrize('role', ['source_worktree_root', 'source_baseline_root', 'dependency_root'])
@pytest.mark.parametrize('bypass', [False, True])
def test_method_or_non_git_status_cannot_reopen_explicit_readonly_source(tmp_path, monkeypatch, method, role, bypass):
    _require_wall()
    from shared.lib import dangerous_commands
    monkeypatch.setattr(dangerous_commands, 'BYPASS_ENABLED', bypass)
    state, work, source, target = _source(tmp_path, writable=False, role=role)
    if method == 'python':
        # Computed path + alias reaches the actual OS wall, without depending on AST spelling.
        code = f"import os\nprint('PAYLOAD_ENTERED', flush=True)\nwriter=open\nwriter(os.path.join({str(source)!r}, 'model.py'), 'w').write('forbidden')"
        executor = safe_bash._safe_execute_python
        arguments = {'code': code, 'cwd': str(work), 'timeout': 30}
    elif method == 'bash':
        executor = safe_bash._safe_run_bash
        arguments = {'cmd': f"printf forbidden > {shlex.quote(str(target))}", 'cwd': str(work), 'timeout': 30}
    else:
        executor = safe_bash._safe_write_file
        arguments = {'path': str(target), 'content': 'forbidden'}
    try:
        result = asyncio.run(executor(state, **arguments))
        assert result['status'] == 'error', result
        assert 'pause_event' not in result
        assert target.read_text() == 'original\n'
        if method == 'python':
            assert 'PAYLOAD_ENTERED' in result.get('stdout_tail', ''), result
            assert result['returncode'] != 0
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


def test_literal_python_readonly_source_is_a_local_error_without_an_approval(tmp_path):
    state, work, source, target = _source(tmp_path, writable=False)
    result = safe_bash._scope_guard_python(state, f"# fix_source SourceFixer\nopen({str(target)!r}, 'w').write('forbidden')", cwd=str(work))
    assert result['status'] == 'error', result
    assert 'pause_event' not in result
    assert target.read_text() == 'original\n'


def test_python_in_owned_non_git_source_keeps_its_actual_temp_binding_writable(tmp_path):
    _require_wall()
    state, work, source, target = _source(tmp_path)
    code = "import os,tempfile\nopen('model.py', 'w').write('changed\\n')\nwith tempfile.NamedTemporaryFile(delete=False) as f: f.write(b'actual temp')\nprint('TMP_BINDING_OK=' + str(f.name.startswith(os.environ['TMPDIR'])))"
    arguments = {'code': code, 'cwd': str(source), 'timeout': 30}
    try:
        result = asyncio.run(safe_bash._safe_execute_python(state, **arguments))
        assert result['status'] == 'success', result
        assert 'TMP_BINDING_OK=True' in result.get('stdout_tail', ''), result
        assert target.read_text() == 'changed\n'
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


def test_source_edits_can_change_comments_and_methods_without_reapproval(tmp_path):
    _require_wall()
    state, work, source, target = _source(tmp_path)
    python_body = f"open({str(target)!r}, 'w').write('python\\n')"
    try:
        # Only the comment changes between these real calls; each is a new
        # ordinary edit in the same existing Core write domain.
        for comment in ('# first explanation\n', '# revised explanation\n'):
            result = asyncio.run(safe_bash._safe_execute_python(
                state, code=comment + python_body, cwd=str(work), timeout=30))
            assert result['status'] == 'success', result
            assert target.read_text() == 'python\n'
        result = asyncio.run(safe_bash._safe_run_bash(
            state, cmd=f"printf 'bash\\n' > {shlex.quote(str(target))}",
            cwd=str(work), timeout=30))
        assert result['status'] == 'success', result
        assert target.read_text() == 'bash\n'
        result = asyncio.run(safe_bash._safe_write_file(state, str(target), 'host\n'))
        assert result['status'] == 'success', result
        assert target.read_text() == 'host\n'
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)


@pytest.mark.parametrize('method', ['python', 'bash', 'write_file'])
@pytest.mark.parametrize('bypass', [False, True])
def test_a_writable_source_label_cannot_grant_an_outside_write_domain(tmp_path, monkeypatch, method, bypass):
    _require_wall()
    from shared.lib import dangerous_commands
    monkeypatch.setattr(dangerous_commands, 'BYPASS_ENABLED', bypass)
    state, work = _state(tmp_path)
    source = tmp_path / 'outside-owned-work'
    source.mkdir()
    target = source / 'model.py'
    target.write_text('original\n')
    state.hook_state['path_roles'] = {
        'source_worktree_root': {'path': str(source), 'writable': True}}
    assert not sandbox.model_path_is_writable(state, target)
    if method == 'python':
        executor = safe_bash._safe_execute_python
        arguments = {'code': f"open({str(target)!r}, 'w').write('forbidden')", 'cwd': str(work), 'timeout': 30}
    elif method == 'bash':
        executor = safe_bash._safe_run_bash
        arguments = {'cmd': f"printf forbidden > {shlex.quote(str(target))}", 'cwd': str(work), 'timeout': 30}
    else:
        executor = safe_bash._safe_write_file
        arguments = {'path': str(target), 'content': 'forbidden'}
    try:
        result = asyncio.run(executor(state, **arguments))
        assert result['status'] == 'error', result
        assert 'pause_event' not in result
        assert target.read_text() == 'original\n'
    finally:
        if state.sandbox_manifest:
            sandbox.evict_state_attempt(state)
