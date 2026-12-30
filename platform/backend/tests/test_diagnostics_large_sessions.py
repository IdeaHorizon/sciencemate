"""Check the amount of work, not the speed of the CI machine."""
import io
import json
from datetime import datetime
from pathlib import Path

import pytest

from app.services import redaction
from app.services import session_diagnostics as diagnostics


def test_sparse_secrets_do_not_trigger_a_full_rescan_per_field(monkeypatch):
    calls = 0
    scrub = redaction._finish_scrub

    def count_scans(*args):
        nonlocal calls
        calls += 1
        return scrub(*args)

    monkeypatch.setattr(redaction, "_finish_scrub", count_scans)
    ordinary = '{"event":"tool_result","data":{"text":"任务完成","items":["x","y"]}}\n'
    private = '{"text":"prefix known-value-one","auth_token":"private-content"}\n'
    source = ordinary * 5000 + private + ordinary * 5000
    safe, hits = redaction.scrub_secrets_in_text(
        source, known_secrets=("known-value-one", "known-value-two"),
    )
    assert hits == 2
    assert safe == source.replace("known-value-one", "[REDACTED]").replace(
        "private-content", "[REDACTED]",
    )
    assert calls <= 3


@pytest.mark.parametrize("value", [
    "bEaReR abcdefghijklmnop", "AKIA" + "A" * 16, "ghp_" + "a" * 36,
    "github_pat_" + "x" * 22, "sk_0123456789", "pk_0123456789", "sk-0123456789",
    "pOsTgReSQL://example", "mongodb+srv://example", "-----BEGIN PRIVATE KEY",
    "configured-secret-one", "configured-secret-two",
])
def test_plain_and_escaped_secrets_keep_the_surrounding_json(value):
    # A connection-string regex over the outer JSON alone would eat closing quotes.
    source = json.dumps({"proof": "科学", "item": value, "next": "intact"}, ensure_ascii=False)
    for text in (source, source.replace(value, f"\\u{ord(value[0]):04x}" + value[1:])):
        safe, hits = redaction.scrub_secrets_in_text(
            text, known_secrets=("configured-secret-one", "configured-secret-two"),
        )
        assert hits == 1
        assert json.loads(safe) == {
            "proof": "科学", "next": "intact",
            "item": "[REDACTED_CONNECTION_STRING]" if "://" in value else "[REDACTED]",
        }


def test_repeated_invalid_quotations_do_not_rescan_the_prefix_or_hide_later_keys(monkeypatch):
    calls = 0
    scan = json.decoder.scanstring

    def counted(text, start):
        nonlocal calls
        calls += 1
        return scan(text, start)

    monkeypatch.setattr(json.decoder, "scanstring", counted)
    source = '{"bad":[' + r'"\q",' * 5000 + r'"ok"],"pass\u0077ord":"private"}'
    safe, hits = redaction.scrub_secrets_in_text(source)
    assert hits == 5001 and "private" not in safe
    assert json.loads(safe)["bad"][-1] == "ok"
    assert calls <= 3


def test_plain_tokens_respect_nesting_limit_and_duplicate_sensitive_fields(monkeypatch):
    source = r'{"to-ken":"first","to-ken":"second","value":"kept"}'
    safe, hits = redaction.scrub_secrets_in_text(source)
    assert hits == 2 and "first" not in safe and "second" not in safe
    monkeypatch.setattr(redaction, "MAX_DECODED_STRING_DEPTH", 0)
    assert redaction.scrub_secrets_in_text('["private"]') == ('["[REDACTED]"]', 1)


def test_large_tail_stops_reading_at_archive_budget_and_never_follows_appends(monkeypatch):
    line = b'{"event":"ok"}\n'
    size = len(line) * 5000
    path = Path("events.jsonl")
    monkeypatch.setattr(diagnostics, "FILE_CAP_BYTES", size - 3)

    class File(io.BytesIO):
        def close(self):
            self.read_to = self.tell()
            super().close()

    stream = File(line * 5000)
    monkeypatch.setattr(Path, "open", lambda *args: stream)
    assert diagnostics._read_jsonl(path, size, "s", 2 * len(line))[0] is None
    assert stream.read_to == 4 * len(line)

    stream = File(line * 5000 + b"appended")
    data, retained = diagnostics._read_jsonl(path, size, "s", size)
    assert data == line * 4999 and retained == len(data)
    assert stream.read_to == size


def test_irrelevant_log_headers_need_no_date_parsing_or_traceback(tmp_path, monkeypatch):
    class Clock(datetime):
        parsed = 0

        @classmethod
        def fromisoformat(cls, value):
            cls.parsed += 1
            return super().fromisoformat(value)

    header = "timestamp=2026-01-01 12:00:00 "
    wrong = header + "session_id=elsewhere\nTraceback mentions this-id\n"
    right = header + "session_id=this-id\nTraceback for this session\n"
    mixed = header + "session_id=this-id\ntrace /sessions/other-id/secret\n"
    log = tmp_path / "backend.log"
    log.write_bytes((wrong * 5000 + right + wrong + mixed).encode())
    monkeypatch.setattr(diagnostics, "datetime", Clock)
    data, facts = diagnostics.slice_backend_log(
        log, since_local=datetime(2026, 1, 1), naming=("this-id",),
    )
    assert data == right.encode() and facts["records"] == 1
    assert Clock.parsed == 2
