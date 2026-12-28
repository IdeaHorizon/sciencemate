"""Shell line diagnostics must not execute substitutions or read arbitrary targets."""
import io
import os
from pathlib import Path
import subprocess
import sys

import pytest

from nodes.experiment.tools import script_probe as probe


class Bounded(io.BytesIO):
    def read(self, size=-1):
        assert 0 < size <= 65536
        return super().read(size)

    def readline(self, size=-1):
        assert 0 < size <= 8193
        return super().readline(size)


@pytest.mark.parametrize("prefix", [
    b"val=ok # value\n",
    b"val=ok # not shell: $( and ' in comment\r\n",
    b"val=$(printf x)\n",
    b'val="$(date +%Y-%m-%d)"\n',
    b'printf "text" # data\r\n',
    b"#" + b"x" * probe.LIMIT + b"\n",
], ids=["comment", "inert-syntax", "substitution", "date", "quoted", "large"])
@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_probe_observes_next_command_after_complete_line(prefix, ending):
    data = prefix + b"printf OK > result" + ending + b"printf done\n"
    expected = 2 if ending == b"\r\n" else None
    assert probe.inspect_stream(Bounded(data), False) == (expected, None)
    assert probe.proven_line(data.decode(), False) == expected


def test_probe_tracks_physical_lines_across_blocks_and_validates_only_observed_bytes():
    # Split CRLF across chunks. Keep the command short and padding in a comment.
    data = b"#" + b"x" * (65536 - 5) + b"\n: \r\n"
    assert data[65535:] == b"\r\n"
    assert probe.inspect_stream(Bounded(data), False) == (2, None)
    big = b"#" + b"z" * probe.SCAN_LIMIT + b"\n: \r\n"
    assert probe.inspect_stream(Bounded(big), False) == (None, "scan_limit")
    assert probe.inspect_stream(Bounded(b"echo yes\r\n" + big), False) == (1, None)


@pytest.mark.parametrize("data,reason", [
    (b"val=ok # data\r\n", None),
    (b"printf '%s' 'a\r\nb'\n", None),
    (b'printf "a\r\nb"\n', None),
    (b"cat <<'END'\ncd nowhere\r\nEND\n", "syntax"),
    (b"val=$(cat <<'END'\ncd nowhere\r\nEND\n)\n", "syntax"),
    (b"val=$(printf 'abc\r\ndef')\n", "syntax"),
    (b"x=$(touch marker)\n", None),
    (b"x=$(touch marker)\n# comment\r\n", None),
    (b"a" * 8192 + b"\r\n", "line_limit"),
    (b"cd nowhere\r\n\x00", "binary"),
    (b"\xff\r\n", "encoding"),
], ids=["comment", "quoted", "double", "heredoc", "substitution-heredoc", "multiline",
        "selector", "selector-comment", "long-line", "binary", "encoding"])
def test_data_or_unsupported_syntax_is_not_a_definite_failure(data, reason):
    assert probe.inspect_stream(Bounded(data), False) == (None, reason)


@pytest.mark.parametrize("data", [b"\x7fELF" + b"x" * probe.LIMIT, b"#!/usr/bin/python3\r\nprint(1)\r\n"],
                         ids=["binary", "python"])
def test_non_shell_executables_are_not_reclassified(data):
    stream = Bounded(data)
    assert probe.inspect_stream(stream, True) == (None, None)
    assert stream.tell() <= 8192


@pytest.mark.skipif(os.name != "posix", reason="standalone target-side POSIX probe")
@pytest.mark.parametrize("operand,mode,data,status,stderr", [
    ("run.sh", "0", b"v=$(touch marker)\nprintf X > result\r\n", 74, b"shell_script_crlf 2\n"),
    ("run.sh", "shell", b"#" + b"x" * probe.LIMIT + b"\ncd here\r\n", 74, b"shell_script_crlf 2\n"),
    ("./run.sh", "source", b"cat <<DATA\nsecret line\r\nDATA\n", 0, b"shell_script_unchecked syntax\n"),
    ("./run.sh", "direct", b"#!/bin/sh\necho hi # literal\r\n", 0, b""),
    ("run.sh", "0", b"\xff\r\n", 0, b"shell_script_unchecked encoding\n"),
], ids=["selector", "large", "incomplete", "direct", "encoding"])
def test_target_probe_reports_no_paths_or_contents(tmp_path, operand, mode, data, status, stderr):
    script = tmp_path / "run.sh"
    script.write_bytes(data)
    source = Path(probe.__file__).read_text(encoding="utf-8")
    result = subprocess.run([sys.executable, "-I", "-B", "-c", source, operand, mode],
                            cwd=tmp_path, capture_output=True, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (status, b"", stderr)
    assert script.read_bytes() == data
    assert list(tmp_path.iterdir()) == [script]


@pytest.mark.parametrize("path", ["credential.key", "a/.env", ".git/config", "/any", "p/../a", "private/ssh/key"])
def test_out_of_scope_rejected_before_any_open(path, monkeypatch):
    with monkeypatch.context() as scoped:
        scoped.setattr(os, "open", lambda *args, **kw: pytest.fail("unexpected open"))
        assert probe.read_relative(path) is None
