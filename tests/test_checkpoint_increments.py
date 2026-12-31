"""Check the on-disk contract as well as the work done between commits."""
import json
import os

import pytest

from core import materials, secrets
from core.agent_loop import _persist_messages_checkpoint
from core.conversation_store import checkpoint_path, msg_to_jsonable, state_snapshot
from core.llm import LLMMessage
from core.state import State


def test_unchanged_receipt_pages_not_reprocessed_on_metadata_change(tmp_path, monkeypatch):
    state = State("unit", "literature", tmp_path)
    receipts = {str(i): {"label": f"unchanged-{i}"} for i in range(200)}
    state.hook_state.update({f"field{i}": i for i in range(70)})
    state.hook_state.update({"read_progress": {"receipts": receipts}, "skip": {1, 2}})
    messages = [LLMMessage("user", "go")]
    visited = []
    walk = secrets._walk

    def observe(value, credentials):
        if isinstance(value, str) and value.startswith("unchanged-"):
            visited.append(value)
        return walk(value, credentials)

    monkeypatch.setattr(secrets, "_walk", observe)
    _persist_messages_checkpoint(state, messages, turn=1)
    assert "unchanged-0" in visited
    visited.clear()
    state.scratchpad = "new"
    receipts["199"]["label"] = "revised"
    _persist_messages_checkpoint(state, messages, turn=1)
    assert "unchanged-0" not in visited
    saved = json.loads(checkpoint_path(state).read_bytes())
    assert saved["hook_state"] == state_snapshot(state)["hook_state"]
    assert saved["scratchpad"] == "new"


def test_recovery_file_survives_aborted_publication(tmp_path, monkeypatch):
    state = State("unit", "literature", tmp_path)
    msgs = [LLMMessage("user", "initial")]
    _persist_messages_checkpoint(state, msgs, turn=1)
    path = checkpoint_path(state)
    committed = path.read_bytes()
    before = set(tmp_path.iterdir())
    msgs.append(LLMMessage("user", "added"))

    def fail(*args):
        raise OSError("device unavailable")

    with monkeypatch.context() as failure:
        failure.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="device unavailable"):
            _persist_messages_checkpoint(state, msgs, turn=2)
    assert path.read_bytes() == committed
    assert set(tmp_path.iterdir()) == before
    _persist_messages_checkpoint(state, msgs, turn=2)
    assert json.loads(path.read_bytes())["messages"] == list(map(msg_to_jsonable, msgs))


@pytest.mark.parametrize("available", [False, True])
def test_incremental_commit_checks_actual_bytes_and_handles_rollback(tmp_path, monkeypatch, available):
    from core import conversation_store as store

    # Exercise both paths even on filesystems without native copy-on-write.
    def clone(source, target):
        if available:
            with os.fdopen(os.dup(source), "rb") as prior:
                target.write_bytes(prior.read())
        return available

    monkeypatch.setattr(materials, "clone_file_descriptor", clone)
    state = State("unit", "literature", tmp_path)
    messages = [LLMMessage("user", str(i) + "测" * 730) for i in range(196)]
    path = checkpoint_path(state)
    _persist_messages_checkpoint(state, messages, turn=1)
    prior = path.read_bytes()
    written = []
    original = store._write_segments

    class CountingWriter:
        def __init__(self, target):
            self.target = target

        def __getattr__(self, key):
            return getattr(self.target, key)

        def write(self, data):
            written.append(len(data))
            return self.target.write(data)

    def track(stream, segments, *, cloned):
        assert cloned == available
        original(CountingWriter(stream), segments, cloned=cloned)

    monkeypatch.setattr(store, "_write_segments", track)
    _persist_messages_checkpoint(state, messages, turn=2)
    if available:
        assert 0 < sum(written) < 1024
    else:
        assert sum(written) == path.stat().st_size

    # The cache is not proof of what a separate writer left on disk.
    path.write_bytes(b"?" * len(prior))
    messages[80].content = "edited"
    messages.pop()
    _persist_messages_checkpoint(state, messages, turn=3)
    saved = json.loads(path.read_bytes())
    assert saved["turn"] == 3
    assert saved["messages"] == list(map(msg_to_jsonable, messages))
    messages.clear()
    _persist_messages_checkpoint(state, messages, turn=4)
    assert json.loads(path.read_bytes())["messages"] == []


def test_paged_metadata_preserves_order_and_redaction_contract(tmp_path, monkeypatch):
    from enum import Enum

    class Kind(str, Enum):
        VALUE = "str subclass"

    state = State("unit", "literature", tmp_path)
    secret = "registered-after-first-write"
    nested = {str(i): {"label": secret, "value": Kind.VALUE} for i in range(150)}
    state.hook_state.update({
        "first": "1", "nested": {"rows": nested, "PASSWORD": nested},
        "password": nested, "second": {"passwd": "secret"}, "last": None,
    })
    messages = [LLMMessage("user", "go")]
    for turn in range(1, 4):
        if turn == 2:
            monkeypatch.setenv("TEST_RECEIPT_API_KEY", secret)
        if turn == 3:
            nested.pop("10")
            nested["late"] = {"value": "🧪"}
        _persist_messages_checkpoint(state, messages, turn=turn)
        saved = json.loads(checkpoint_path(state).read_bytes())
        expected = secrets.redact(state_snapshot(state))["hook_state"]
        assert json.dumps(saved["hook_state"]) == json.dumps(expected)
        if turn >= 2:
            assert secret not in str(saved)


def test_nonstandard_key_cannot_alias_sensitive_plain_key(tmp_path):
    from enum import Enum

    class Label(str, Enum):
        PASSWORD = "password"
        VALUE = "value"

    state = State("unit", "literature", tmp_path)
    state.hook_state = {Label.PASSWORD: "hidden", "key": Label.VALUE}
    _persist_messages_checkpoint(state, [], turn=1)
    state.hook_state = {"password": "hidden", "key": Label.VALUE}
    _persist_messages_checkpoint(state, [], turn=2)
    assert "hidden" not in checkpoint_path(state).read_text()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_replacing_read_only_snapshot_does_not_inherit_its_mode(tmp_path, monkeypatch):
    def clone(source, target):
        with os.fdopen(os.dup(source), "rb") as prior:
            target.write_bytes(prior.read())
        target.chmod(0o444)
        return True

    monkeypatch.setattr(materials, "clone_file_descriptor", clone)
    state = State("unit", "literature", tmp_path)
    messages = [LLMMessage("user", "q" * 300_000)]
    _persist_messages_checkpoint(state, messages, turn=1)
    _persist_messages_checkpoint(state, messages, turn=2)
    path = checkpoint_path(state)
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_bytes())["turn"] == 2
