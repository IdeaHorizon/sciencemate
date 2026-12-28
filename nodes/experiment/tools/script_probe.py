"""Small, standalone target-side reader. Never return source text from a job."""
import io
import os
import re
import shlex
import stat
import sys

LIMIT = 1 << 20
SCAN_LIMIT = 8 * LIMIT
BAD_EOL = 74
MARKER = "shell_script_crlf"
UNCHECKED = "shell_script_unchecked"


def _observe(path, reader):
    """Open just the named regular file, without following directory aliases."""
    parts = path.split("/")
    if runtime_input(path, "shell") != path:
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(".", flags | os.O_DIRECTORY)
    try:
        for name in parts[:-1]:
            child = os.open(name, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        st = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            def stamp(s):
                return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns

            if stamp(os.fstat(fd)) != stamp(st):
                return None
            result = reader(stream, st.st_size)
            if stamp(os.fstat(fd)) == stamp(st):
                return result
    finally:
        os.close(parent)
    return None


def read_relative(path):
    """Retain the small, byte-for-byte read API. Job checks use a bounded stream."""
    def read(stream, size):
        raw = stream.read(LIMIT + 1) if size <= LIMIT else None
        return raw if raw is not None and len(raw) == size else None
    return _observe(path, read)


def runtime_input(path, mode):
    """Limit the launch-time check to an explicit job-relative argv entry.

    A bare source name may be found through PATH, an option may be code,
    and an expanded executable need not be a script. Never guess a file.
    """
    if (not path or path.startswith(("-", "/", "~")) or "\\" in path or ":" in path
            or any(ord(c) < 32 for c in path)
            or mode == "direct" and not path.startswith("./")
            or mode == "source" and "/" not in path):
        return None
    parts = [part for part in path.split("/") if part != "."]
    if (not parts or any(not p or p.startswith(".") for p in parts)
            or parts[-1].casefold() == "credential.key" or "private/ssh" in "/".join(parts).casefold()):
        return None
    return "/".join(parts)


def shell_header(line):
    return bool(re.fullmatch(r"#!\s*/(?:usr/)?bin/(?:env\s+)?(?:bash|sh|dash)(?:\s+.*)?", line))


def inspect_stream(stream, direct):
    """Return (bad physical line, incomplete-check reason). Never evaluate shell code."""
    if direct:
        first = stream.readline(8192)
        if not shell_header(first.rstrip(b"\n").decode("ascii", "replace")):
            return None, None  # e.g. native executable
        if first.endswith(b"\r\n"):
            return 1, None
        stream.seek(0)
    # No lexical pass for LF-only input. Include a CR/LF across chunks.
    tail, mixed, remaining = b"", False, SCAN_LIMIT
    while remaining >= 0:
        chunk = stream.read(min(65536, remaining + 1))
        if not chunk:
            break
        remaining -= len(chunk)
        if b"\0" in chunk:
            return None, "binary"
        mixed = mixed or b"\r\n" in tail + chunk
        tail = chunk[-1:]
    truncated = remaining < 0
    if not mixed:
        return None, "scan_limit" if truncated else None
    # Validate complete lines in the observed prefix even above the budget.
    remaining = SCAN_LIMIT - max(0, remaining)
    stream.seek(0)
    pending = ""
    number = 0
    while remaining:
        raw = stream.readline(min(8193, remaining))
        if not raw:
            return None, "changed"
        remaining -= len(raw)
        number += 1
        if not pending and raw.lstrip(b" \t").startswith(b"#"):
            while raw and not raw.endswith(b"\n") and remaining:
                raw = stream.readline(min(8193, remaining))
                remaining -= len(raw)
            continue
        if len(raw) > 8192 or len(pending) > 8192:
            return None, "line_limit"
        if not raw.endswith(b"\n"):
            break
        if not pending and not re.search(rb"""["'\\<#$\x60\r]""", raw):
            continue
        try:
            line = raw[:-1].decode("utf-8")
        except UnicodeDecodeError:
            return None, "encoding"
        code = pending + line
        # Only cross a comment after an unescaped separator in a complete
        # command. A simple substitution cannot start a multiline construct.
        code, comment, _ = code.partition("#")
        if comment and (not code.endswith((" ", "\t")) or code.endswith(("\\ ", "\\\t"))):
            return None, "syntax"
        if "$(" in code:
            code = re.sub(r"\$\([a-zA-Z0-9_ .:+,@/%=-]*\)", "_", code)
        if any(c in code for c in ("<<", "$(", "\x60", "\r\r", "${", "$'")):
            return None, "syntax"
        if not pending and not line.endswith("\r") and not any(c in code for c in "'\"\\"):
            continue
        try:
            tokens = shlex.split(code.rstrip("\r"))
        except ValueError:
            if comment or code.rstrip("\r").endswith("\\") or code.count("\n") >= 16:
                return None, "syntax"
            pending = code + "\n"
            continue
        pending = ""
        if tokens and not comment and code.endswith("\r"):
            return number, None
    if truncated:
        return None, "scan_limit"
    return None, "syntax" if pending else None


def proven_line(text, direct):
    return inspect_stream(io.BytesIO(text.encode("utf-8")), direct)[0]


if __name__ == "__main__":
    try:
        path, mode = sys.argv[1:3]
        if mode not in ("0", "1"):
            path = runtime_input(path, mode)
        observation = _observe(path, lambda f, _: inspect_stream(f, mode in ("1", "direct"))) if path else None
        bad, reason = observation or (None, "inaccessible" if path else "path")
    except (OSError, ValueError, NotImplementedError, AttributeError):
        bad, reason = None, "inaccessible"
    if reason:
        print(UNCHECKED, reason, file=sys.stderr)
    if bad:
        print(MARKER, bad, file=sys.stderr)
        sys.exit(BAD_EOL)
