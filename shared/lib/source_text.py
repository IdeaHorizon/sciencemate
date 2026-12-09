"""Byte-aware source media and text extraction, without interpreting claims.

Artifact labels and filename suffixes do not turn a PDF into editable TeX.
Callers keep original bytes; this module only produces a text view.
"""
from __future__ import annotations

from pathlib import Path


def file_revision(path: Path) -> tuple[str, int, int, int, int, int] | None:
    """Detect replacement or mutation without reading the file again."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def media_type(raw: bytes) -> str:
    """Identify common binary containers before attempting strict text decoding."""
    sample = raw[:8192]
    if b"%PDF-" in sample[:1024]:
        return "application/pdf"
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


def source_observation(*, path: Path, sha256: str, extraction: str,
                       offset: int, content: str, total_chars: int | None = None,
                       position_unit: str = "characters", **location: int) -> dict:
    """Host reader metadata, not a model-supplied verification certificate."""
    return {"path": str(path.resolve()), "sha256": sha256,
            "extraction": extraction, "position_unit": position_unit,
            "offset": offset, "read_chars": len(content),
            **({"total_chars": total_chars} if total_chars is not None else {}),
            **location, "role": "source", "content_path": "content"}
