"""SQLite receives the real work/source permissions, with its actual errors intact."""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from core import sandbox
from nodes.experiment.tools import safe_bash
from nodes.experiment.tests.test_scientific_python_runroot_readonly import (
    _evict_attempt, _scientific_primary_state,
)


def _require_wall():
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(reason)


def _run(state, work, code):
    return asyncio.run(safe_bash._safe_execute_python(state, code, cwd=str(work), timeout=30))


def test_scientific_owned_sqlite_database_is_writable(tmp_path):
    _require_wall()
    state, work = _scientific_primary_state(tmp_path)
    try:
        result = _run(state, work, "import sqlite3\nc=sqlite3.connect('result.db')\nc.execute('create table t(x)')\nc.execute('insert into t values(42)')\nc.commit()\nprint(c.execute('select x from t').fetchall())")
        assert result['status'] == 'success', result
        assert '[(42,)]' in result['stdout_tail']
        with sqlite3.connect(work / 'result.db') as db:
            assert db.execute('select x from t').fetchone() == (42,)
        assert 'recovery' not in result
    finally:
        _evict_attempt(state)


@pytest.mark.parametrize('reflective', [False, True])
def test_explicit_readonly_source_database_rejects_real_writes(tmp_path, reflective):
    _require_wall()
    state, work = _scientific_primary_state(tmp_path)
    source = Path(state.root) / 'inputs' / 'source'
    source.mkdir(parents=True)
    target = source / 'input.db'
    with sqlite3.connect(target) as db:
        db.execute('create table t(x)')
        db.execute('insert into t values(7)')
    state.hook_state['path_roles'] = {'source_baseline_root': {'path': str(source), 'writable': False}}
    original = target.read_bytes()
    connect = "getattr(__import__('sqlite3'), 'connect')" if reflective else 'sqlite3.connect'
    code = f"import sqlite3\nprint('READONLY_PAYLOAD_ENTERED', flush=True)\nc={connect}({str(target)!r})\nc.execute('insert into t values(99)')\nc.commit()"
    try:
        result = _run(state, work, code)
        assert result['status'] == 'error', result
        assert result['returncode'] != 0
        assert 'READONLY_PAYLOAD_ENTERED' in result['stdout_tail']
        assert 'sqlite3.OperationalError' in result['stderr_tail']
        assert any(message in result['stderr_tail'] for message in ('readonly', 'unable to open database', 'disk I/O error'))
        assert target.read_bytes() == original
        assert 'scientific_primary' not in str(result.get('reason', ''))
        assert 'recovery' not in result
    finally:
        _evict_attempt(state)


def test_actual_readonly_error_does_not_gain_a_false_identity_diagnosis():
    original = {'status': 'error', 'returncode': 1, 'stderr_tail': 'sqlite3.OperationalError: unable to open database file'}
    assert safe_bash._python_resource_envelope(dict(original)) == original
