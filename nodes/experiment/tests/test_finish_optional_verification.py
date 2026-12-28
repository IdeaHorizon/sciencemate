"""Completion preserves checking facts without inventing task conditions.

Regression evidence: the real Ising production run was blocked by a proposed
grep demanding cached=0 in correct cached_count JSON, then had to correct the
method and resend its full 12.6KB finish request.
These are native lifecycle tests, not production acceptance evidence.
"""
import json
import shlex
import pytest
from core import tool_registry

from nodes.experiment.tests.test_060_natural_task_verification import (
    RESULT, _content_check, _payload, _run, _state,
)
from nodes.experiment.tools import delivery_transaction, finish, ledger


def _close(state, verification=None, **extra):
    return _run(finish._finish(
        state, outcome="success", summary="Delivered the actual run record; see recorded observations.",
        deliverables=[{"path": str(state.root / RESULT)}], verification=verification, **extra,
    ))


def _artifacts(state, result):
    return [json.loads(state.read_artifact(result['artifact_ids'][kind])['content'])
            for kind in ('raw_results', 'clean_results')]


def test_incorrect_optional_grep_does_not_rewrite_correct_output_or_require_replay(tmp_path):
    state = _state(tmp_path, task="Write a record of this real run's cache usage.")
    original = '{"cached_count": 0}\n'
    _payload(state, original)
    target = state.root / RESULT
    before = (target.read_bytes(), target.stat().st_mtime_ns)
    verification = [{"requirement": "Confirm this run used no cached points", "checks": [{
        "kind": "check", "command": f"grep -q 'cached=0' {shlex.quote(str(target))}", "expect_exit": 0,
    }]}]

    result = _close(state, verification)

    assert result['status'] == 'success', result
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before
    raw, clean = _artifacts(state, result)
    failed = [c for c in clean['evaluation']['checks'] if c.get('source') == 'model_interpretation' and not c['passed']]
    assert len(failed) == 1 and failed[0]['required'] is False
    assert failed[0]['evidence']['exit_code'] == 1
    assert 'Optional model-proposed' in json.dumps(result['delivery']['limitations'])
    assert 'cached=0' in json.dumps(raw)
    rows = ledger.open_ledger(state).records()
    assert sum(r.get('tool') == 'safe_run_bash' and r.get('kind') == 'action_started' for r in rows) == 1
    assert delivery_transaction.read_manifest(state) is not None
    receipt = finish._model_finish_receipt(result, state=state)
    assert receipt['verification_observations']['not_passed'] == 1
    assert receipt['verification_observations']['blocking'] is False
    replay = _close(state, verification)
    assert replay['reused_manifest']
    assert finish._model_finish_receipt(replay, state=state)['verification_observations'] == receipt['verification_observations']


def test_natural_task_completion_needs_no_parallel_model_checklist(tmp_path):
    state = _state(tmp_path)
    _payload(state)

    result = _close(state)

    assert result['status'] == 'success', result
    _, clean = _artifacts(state, result)
    assert clean['evaluation']['task_verification']['semantic_coverage'] == 'not_assessed'
    assert not clean['evaluation']['task_verification']['checks']


def test_invalid_optional_method_executes_nothing_and_does_not_block_delivery(tmp_path):
    state = _state(tmp_path)
    _payload(state)
    invalid = [{"requirement": "inspect result", "checks": [
        {"kind": "check", "command": "exit 1", "unknown_format_field": True},
    ]}]

    result = _close(state, invalid)

    assert result['status'] == 'success', result
    _, clean = _artifacts(state, result)
    assert clean['evaluation']['task_verification']['issues']
    assert not any(r.get('tool') == 'finish.check' for r in ledger.open_ledger(state).records())


def test_frozen_required_check_still_rejects_actual_wrong_content(tmp_path):
    state = _state(tmp_path, formal_required=lambda s: [
        {'id': 'formal_exact_content', **_content_check(s, expected='49\n')},
    ])
    _payload(state, '48\n')

    result = _close(state, [{"requirement": "an optional observation", "checks": [
        {"kind": "check", "command": "true"},
    ]}])

    assert result['status'] == 'success_unsupported', result
    assert any(g['obligation'] == 'formal_exact_content' for g in result['gaps'])
    assert delivery_transaction.read_manifest(state) is None


def test_actual_declared_missing_output_is_still_rejected(tmp_path):
    state = _state(tmp_path)
    _payload(state)
    result = _run(finish._finish(state, outcome='success', summary='A missing object cannot be delivered.',
                                deliverables=[{'path': 'missing-result.json'}]))

    assert result['status'] == 'success_unsupported', result
    assert any(g['kind'] == 'delivery_object' and g['gap'] == 'missing' for g in result['gaps'])
    assert delivery_transaction.read_manifest(state) is None


@pytest.mark.parametrize('method', [
    {'kind': 'unknown', 'command': 'exit 1'},
    {'kind': 'glob', 'pattern': '', 'min_count': 0},
    {'kind': 'check', 'command': 'exit 1', 'timeout_s': 0},
])
def test_common_dispatch_does_not_turn_optional_method_shape_into_a_gate(tmp_path, method):
    state = _state(tmp_path)
    _payload(state)
    result = _run(tool_registry.execute(
        'finish', state, outcome='success', summary='The produced object is delivered.',
        deliverables=[{'path': str(state.root / RESULT)}],
        verification=[{'requirement': 'an optional observation', 'checks': [method]}],
    ))

    assert result['status'] == 'success', result
    assert result['verification_observations']['invalid_methods'] == 1
    _, clean = _artifacts(state, result)
    assert clean['evaluation']['task_verification']['issues']
    assert not any(r.get('tool') == 'finish.check' for r in ledger.open_ledger(state).records())


def test_partial_real_output_does_not_need_a_checklist_to_remain_available(tmp_path):
    state = _state(tmp_path)
    _payload(state)
    result = _run(finish._finish(
        state, outcome='partial', summary='A real partial result is available.',
        deliverables=[{'path': str(state.root / RESULT)}], limitations=['Further measurement is needed.'],
    ))

    assert result['status'] == 'success', result
    assert result['delivery']['result_status'] == 'partial'


def test_advisory_only_reference_does_not_bind_an_undeclared_delivery_object(tmp_path):
    state = _state(tmp_path, task="Report the observations from this run.")
    _check_reference_replay(state, requested=False)


def test_original_file_requirement_survives_an_advisory_reference(tmp_path):
    _check_reference_replay(_state(tmp_path), requested=True)


def _check_reference_replay(state, *, requested):
    _payload(state)
    target = state.root / RESULT
    request = dict(outcome='success', summary='An observation, without claiming a file delivery.',
                   verification=[{'requirement': 'inspect a reference file',
                                  'checks': [{'kind': 'file', 'path': str(target)}]}])
    first = _run(finish._finish(state, **request))
    assert first['status'] == 'success', first
    _, clean = _artifacts(state, first)
    objects = finish._accepted_source_objects(clean)
    if requested:
        assert [obj['path'] for obj in objects] == [str(target)]
    else:
        assert objects == []
    target.unlink()

    again = _run(finish._finish(state, **request))

    if requested:
        assert not again.get('reused_manifest') and again.get('outcome') == 'partial', again
    else:
        assert again['status'] == 'success' and again['reused_manifest'], again
