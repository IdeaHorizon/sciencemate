"""Byte-aware source media and text extraction, without interpreting claims.

Artifact labels and filename suffixes do not turn a PDF into editable TeX.
Callers keep original bytes; this module only produces a text view.
"""
from __future__ import annotations

from pathlib import Path


def media_type(raw: bytes) -> str:
    """Identify common binary containers before attempting strict text decoding."""
    sample = raw[:8192]
    signatures = (
        (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF8", "image/gif"), (b"II*\x00", "image/tiff"),
        (b"MM\x00*", "image/tiff"), (b"PK\x03\x04", "application/zip"),
        (b"PK\x05\x06", "application/zip"), (b"\x1f\x8b", "application/gzip"),
        (b"\x7fELF", "application/octet-stream"),
        (b"SQLite format 3\x00", "application/vnd.sqlite3"),
    )
    for signature, kind in signatures:
        if sample.startswith(signature):
            return kind
    if b"%PDF-" in sample[:1024]:
        return "application/pdf"
    if sample.startswith(b"RIFF") and sample[8:12] == b"WEBP":
        return "image/webp"
    if sample.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return "text/plain"
    if b"\x00" in sample or any(c < 32 and c not in (9, 10, 12, 13) for c in sample):
        return "application/octet-stream"
    try:
        # A sample can end inside a valid UTF-8 character.
        import codecs
        codecs.getincrementaldecoder("utf-8-sig")().decode(sample, final=False)
    except UnicodeDecodeError:
        return "application/octet-stream"
    return "text/plain"


def source_text(path: Path, *, raw: bytes | None = None) -> tuple[str, str]:
    """Return a real text view; never replacement-decode compressed bytes."""
    raw = path.read_bytes() if raw is None else raw
    kind = media_type(raw)
    if kind == "application/pdf":
        if b"%%EOF" not in raw:
            raise ValueError("Incomplete or damaged PDF: no end-of-file marker; use the complete original")
        import pypdfium2 as pdfium
        with pdfium.PdfDocument(raw) as document:
            texts = []
            has_text = False
            for number in range(len(document)):
                page = document[number]
                try:
                    textpage = page.get_textpage()
                    try:
                        body = textpage.get_text_range()
                        has_text = has_text or bool(body.strip())
                        texts.append(f"===== Page {number + 1} =====\n" + body)
                    finally:
                        textpage.close()
                finally:
                    page.close()
        return "\n\n".join(texts) if has_text else "", "pdf_text"
    if kind != "text/plain":
        raise ValueError(f"Binary input ({kind}): use its native data reader or image inspection; original bytes remain available")
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32"), "text"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "text"
    return raw.decode("utf-8-sig"), "text"


def _archive_selection(raw: bytes, kind: str, member: str | None):
    import io
    import json
    import tarfile
    import zipfile

    source = io.BytesIO(raw)
    try:
        archive = (zipfile.ZipFile(source) if kind == "zip" else tarfile.open(fileobj=source, mode="r:"))
        with archive:
            if kind == "zip":
                entries = [(e.filename, e.file_size, e) for e in archive.infolist() if not e.is_dir()]
                open_entry = archive.open
            else:
                entries = [(e.name, e.size, e) for e in archive if e.isfile()]
                open_entry = archive.extractfile
            if member is None:
                return "\n".join(json.dumps(name, ensure_ascii=False) for name, _, _ in entries)
            matches = [(size, entry) for name, size, entry in entries if name == member]
            if len(matches) != 1:
                raise ValueError("Select one unambiguous regular member by its exact name from the index")
            size, entry = matches[0]
            limit = 64 * 1024 * 1024
            if not 0 <= size <= limit:
                raise ValueError("Large member: read selected records with the native data reader")
            with open_entry(entry) as stream:
                data = stream.read(limit + 1)
            if len(data) != size:
                raise ValueError("Archived input size differs from the bounded record")
            return data
    except (zipfile.BadZipFile, tarfile.TarError, RuntimeError, NotImplementedError) as exc:
        raise ValueError(f"Unable to read archived source: {exc}") from exc


def tabular_observation(path: Path, text: str) -> dict | None:
    """Count recorded values in a complete, small, rectangular delimited table."""
    import csv
    from io import StringIO

    suffix = path.suffix.casefold()
    if suffix not in {".csv", ".tsv"} or len(text) > 512_000:
        return None
    reader = csv.reader(StringIO(text, newline=""), delimiter="," if suffix == ".csv" else "\t", strict=True)
    try:
        header = next(reader, [])
        if not 2 <= len(header) <= 32 or any(len(label) > 120 for label in header):
            return None
        levels = [set() for _ in header]
        empty = [0] * len(header)
        records = 0
        for row in reader:
            if not row:
                continue
            if len(row) != len(header):
                return None
            records += 1
            for i, cell in enumerate(row):
                if cell == "":
                    empty[i] += 1
                else:
                    levels[i].add(cell)
    except csv.Error:
        return None
    if not records:
        return None
    return {"data_records": records,
            "fields": [{"first_record": label, "distinct_nonempty_strings": len(values), "empty": blanks}
                       for label, values, blanks in zip(header, levels, empty)],
            "scope": "First record treated as headings; blank lines omitted. Counts distinguish exact field strings. "
                     "Variation in a recorded field does not by itself identify an independent design factor."}


def project_source_view(path: Path, raw: bytes, member: str | list[str] | None = None) -> tuple[str, str, dict]:
    """Read original file bytes, a container index, or a member, without extracting to disk."""
    import hashlib
    from core.secrets import is_sensitive_path

    chain = [] if member is None else [member] if isinstance(member, str) else member
    if (not isinstance(chain, list) or len(chain) > 4 or member == []
            or any(not isinstance(name, str) or not name or is_sensitive_path(name) for name in chain)):
        raise ValueError("Select one to four exact archive member names")
    for depth in range(len(chain) + 1):
        kind = media_type(raw)
        archive = "zip" if kind == "application/zip" else "tar" if raw[257:262] == b"ustar" or path.suffix.lower() == ".tar" else None
        if depth == len(chain):
            origin = ({"member": chain[0] if len(chain) == 1 else chain,
                       "member_sha256": hashlib.sha256(raw).hexdigest()} if chain else {})
            if archive:
                return _archive_selection(raw, archive, None), archive + "_index", origin
            text, method = source_text(path, raw=raw)
            return text, method, origin
        if not archive:
            raise ValueError("Selected member requires a ZIP or uncompressed TAR container")
        raw = _archive_selection(raw, archive, chain[depth])
        path = Path(chain[depth])


def source_observation(*, path: Path, sha256: str, extraction: str,
                       offset: int, content: str, total_chars: int | None = None,
                       position_unit: str = "characters", **location: int) -> dict:
    """Host reader metadata, not a model-supplied verification certificate."""
    return {"path": str(path.resolve()), "sha256": sha256,
            "extraction": extraction, "position_unit": position_unit,
            "offset": offset, "read_chars": len(content),
            **({"total_chars": total_chars} if total_chars is not None else {}),
            **location, "role": "source", "content_path": "content"}
