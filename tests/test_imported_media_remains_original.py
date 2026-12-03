"""Real byte fixtures: semantic manuscript is not a PDF-to-TeX conversion."""
from __future__ import annotations

import asyncio
import hashlib
import subprocess
from pathlib import Path

import pytest

from core.state import State
from core.project_workspace import bind_project_workspace, ProjectWorkspaceError
from core import artifact_provenance as provenance
from shared.tools.library.artifact_intake import _import_artifact, _MAX_IMPORT_BYTES
from shared.tools.builtin import _read_file


def _state(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    for args in [("init", "-b", "main"), ("config", "user.name", "T"),
                 ("config", "user.email", "t@example.test")]:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / "project.yaml").write_text("schema_version: 2\n")
    subprocess.run(["git", "-C", str(root), "add", "project.yaml"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)
    state = State.new(node_type="_orchestrator", base_dir=tmp_path / "runs")
    bind_project_workspace(state, root)
    (root / "sources").mkdir()
    return state


def _pdf(padding=300000):
    text = b"BT /F1 12 Tf 50 700 Td (Original scientific source evidence.) Tj ET\n"
    stream = text + b"%" + b"p" * padding + b"\n"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
               b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"endstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    raw = bytearray(b"%PDF-1.4\n%\xff\xfe\xfd\xfc\n")
    offsets = [0]
    for i, body in enumerate(objects, 1):
        offsets.append(len(raw)); raw.extend(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(raw)
    raw.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        raw.extend(f"{off:010} 00000 n \n".encode())
    raw.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(raw)


def test_pdf_manuscript_import_keeps_all_original_bytes_and_safe_preview(tmp_path):
    st = _state(tmp_path)
    source = st.project_worktree / "sources/main.pdf"
    raw = _pdf(); source.write_bytes(raw)
    result = asyncio.run(_import_artifact(st, "manuscript", "original", str(source)))
    record = st.read_artifact(result["artifact_id"])
    assert result["status"] == "success" and result["artifact_type"] == "manuscript"
    assert result["preview_path"].endswith(".md") and result["preview_only"]
    assert source.read_bytes() == raw and len(raw) > _MAX_IMPORT_BYTES
    assert result["source_sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["source_size_bytes"] == len(raw)
    assert record["metadata"]["source_media_type"] == "application/pdf"
    assert record["metadata"]["content_role"] == "source_preview"
    assert "Original scientific source evidence." in record["content"]
    assert "not editable LaTeX" in record["content"]
    assert "\ufffd" not in record["content"] and "%PDF-" not in record["content"]
    assert len(record["content"].encode()) <= _MAX_IMPORT_BYTES


def test_pdf_magic_overrides_tex_suffix_and_keeps_line_limit_separate_from_chars(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/disguised.tex"
    raw = _pdf(); source.write_bytes(raw)
    first = asyncio.run(_read_file(st, str(source), limit=1, max_chars=200))
    second = asyncio.run(_read_file(st, str(source), offset=first["next_offset"], limit=400, max_chars=200))
    assert first["extraction"] == "pdf_text" and first["media_type"] == "application/pdf"
    assert first["content"].startswith("1\t===== Page 1 =====")
    assert "Original scientific source evidence." in second["content"]
    stamp = first["_source_observations"][0]
    assert stamp["sha256"] == hashlib.sha256(raw).hexdigest()
    assert stamp["offset"] == 0 and stamp["read_lines"] == 1
    assert stamp["position_unit"] == "numbered_lines"
    capped = asyncio.run(_read_file(st, str(source), offset=1, limit=400, max_chars=9))
    assert capped["chars_capped"] and capped["partial_line"]
    assert len(capped["content"]) == 9
    assert "\ufffd" not in first["content"] + second["content"]


@pytest.mark.parametrize("raw", [b"\x89PNG\r\n\x1a\n\x00binary", b"PK\x03\x04\x00archive", b"\x00\xff\x80binary"])
def test_other_binary_is_readable_as_an_original_but_never_dumped_as_text(tmp_path, raw):
    st = _state(tmp_path); source = st.project_worktree / "sources/mislabeled.tex"
    source.write_bytes(raw)
    read = asyncio.run(_read_file(st, str(source)))
    assert read["status"] == "error" and read["extraction"] == "unavailable"
    assert not read.get("content") and read["sha256"] == hashlib.sha256(raw).hexdigest()
    result = asyncio.run(_import_artifact(st, "manuscript", "binary", str(source)))
    assert result["status"] == "success" and result["preview_only"]
    assert source.read_bytes() == raw and result["preview_path"].endswith(".md")
    assert "No extractable text" in st.read_artifact(result["artifact_id"])["content"]


def test_truncated_legacy_pdf_preview_names_the_existing_scoped_original(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/main.pdf"
    raw = _pdf(); source.write_bytes(raw)
    damaged = raw[:256000].decode("utf-8", errors="replace")
    saved = st.save_artifact("manuscript", "legacy", damaged,
        provenance=provenance.imported(source_path=str(source), sha256=hashlib.sha256(raw).hexdigest(),
            size_bytes=len(raw), by_run_id=st.run_id))
    body = st.find_artifact_path(saved["id"])
    before = body.read_bytes()
    result = asyncio.run(_read_file(st, str(body)))
    assert result["status"] == "error" and not result.get("content")
    assert result["original_source_path"] == str(source)
    assert body.read_bytes() == before and source.read_bytes() == raw


def test_plain_text_reader_keeps_line_contract_and_hashes_actual_bytes(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/raw.txt"
    raw = "first\r\n方向：in-plane\nthird\n".encode(); source.write_bytes(raw)
    result = asyncio.run(_read_file(st, str(source), offset=1, limit=1))
    assert result["content"] == "2\t方向：in-plane"
    stamp = result["_source_observations"][0]
    assert stamp["sha256"] == hashlib.sha256(raw).hexdigest()
    assert stamp["position_unit"] == "numbered_lines" and stamp["offset"] == 1
    assert stamp["read_lines"] == 1 and stamp["total_lines"] == 3


def test_body_format_is_not_a_model_path_or_produced_content_override(tmp_path):
    st = _state(tmp_path)
    with pytest.raises(ValueError, match="host-imported"):
        st.save_artifact("manuscript", "mine", "text", _body_format="markdown")
    source = st.project_worktree / "sources/main.pdf"; source.write_bytes(_pdf())
    prov = provenance.imported(source_path=str(source), sha256="a" * 64, size_bytes=1, by_run_id=st.run_id)
    with pytest.raises(ValueError, match="Unsupported"):
        st.save_artifact("manuscript", "mine", "text", provenance=prov, _body_format="../../x")


def test_reimport_changes_only_current_preview_storage_and_preserves_frozen_history(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/main.pdf"
    raw = _pdf(); source.write_bytes(raw)
    damaged = raw[:256000].decode("utf-8", errors="replace")
    old = st.save_artifact("manuscript", "legacy", damaged,
        metadata={"scientifically_passed": True},
        provenance=provenance.imported(source_path=str(source), sha256=hashlib.sha256(raw).hexdigest(),
            size_bytes=len(raw), by_run_id=st.run_id))
    old_path = st.find_artifact_path(old["id"]); old_bytes = old_path.read_bytes()
    st.mark_frozen(old["id"])
    result = asyncio.run(_import_artifact(st, "manuscript", "legacy", str(source)))
    assert result["artifact_id"] == old["id"]
    assert st.find_artifact_path(old["id"]).suffix == ".md"
    assert old_path.suffix == ".tex" and old_path.read_bytes() == old_bytes
    current = st.read_artifact(old["id"])
    assert current["version"] == 2
    assert not current["metadata"].get("frozen")
    assert not current["metadata"].get("scientifically_passed")
    versions = st.artifact_versions(old["id"])
    assert versions[0]["content"] == damaged
    assert versions[0]["content_hash"] == hashlib.sha256(old_bytes).hexdigest()
    frozen = st.latest_frozen_artifact(old["id"])
    assert frozen["version"] == 1 and frozen["content"] == damaged
    # Directory remnants cannot become a second logical/current artifact.
    assert len([a for a in st.list_artifacts() if a["id"] == old["id"]]) == 1
    again = asyncio.run(_import_artifact(st, "manuscript", "legacy", str(source)))
    assert again["preview_path"] == result["preview_path"]
    assert st.read_artifact(old["id"])["version"] == 3


def test_preview_storage_cannot_follow_an_owner_symlink(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/main.pdf"
    source.write_bytes(_pdf())
    outside = tmp_path / "outside"; outside.mkdir()
    notes = st.project_worktree / "notes"
    if notes.exists():
        import shutil
        shutil.rmtree(notes)
    notes.symlink_to(outside, target_is_directory=True)
    with pytest.raises((ValueError, PermissionError)):
        asyncio.run(_import_artifact(st, "manuscript", "new", str(source)))
    assert not list(outside.iterdir())


def test_media_read_and_legacy_original_hint_do_not_widen_project_scope(tmp_path):
    st = _state(tmp_path); external = tmp_path / "outside.pdf"; external.write_bytes(_pdf())
    with pytest.raises(ProjectWorkspaceError, match="boundary"):
        asyncio.run(_read_file(st, str(external)))
    saved = st.save_artifact("manuscript", "legacy", "%PDF-1.4\ntruncated",
        provenance=provenance.imported(source_path=str(external), sha256="a" * 64,
            size_bytes=1, by_run_id=st.run_id))
    result = asyncio.run(_read_file(st, str(st.find_artifact_path(saved["id"]))))
    assert result["status"] == "error" and not result.get("original_source_path")


def test_reformat_preserves_an_existing_body_readonly_authority(tmp_path):
    from core.sandbox import manifest_for
    st = _state(tmp_path); source = st.project_worktree / "sources/main.pdf"; source.write_bytes(_pdf())
    old = st.save_artifact("manuscript", "legacy", "old preview")
    body = st.find_artifact_path(old["id"])
    manifest_for(st, writable_roots=[st.workspace_root], readonly_roots=[body])
    with pytest.raises(PermissionError, match="read-only"):
        asyncio.run(_import_artifact(st, "manuscript", "legacy", str(source)))
    assert body.read_text() == "old preview" and st.artifact_head(old["id"]).version == 1
    assert not body.with_suffix(".md").exists()


def test_reformat_cannot_snapshot_a_redirected_existing_body(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/main.pdf"; source.write_bytes(_pdf())
    old = st.save_artifact("manuscript", "legacy", "old preview")
    body = st.find_artifact_path(old["id"])
    victim = tmp_path / "outside.txt"; victim.write_text("not the old source")
    body.unlink(); body.symlink_to(victim)
    with pytest.raises(ValueError, match="owner directory"):
        asyncio.run(_import_artifact(st, "manuscript", "legacy", str(source)))
    assert victim.read_text() == "not the old source"
    assert st.artifact_head(old["id"]).version == 1
    assert not body.with_suffix(".md").exists()


def test_encoded_text_character_cap_also_bounds_utf8_output_bytes(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/utf16.txt"
    source.write_bytes(("😀" * 70000).encode("utf-16"))
    result = asyncio.run(_read_file(st, str(source), limit=1, max_chars=200000))
    assert result["chars_capped"] and result["partial_line"]
    assert len(result["content"]) == 60000
    assert len(result["content"].encode()) <= 256000


def test_generic_text_keeps_universal_newline_line_offsets(tmp_path):
    st = _state(tmp_path); source = st.project_worktree / "sources/newlines.txt"
    raw = b"a\rb\r\nc\nd"; source.write_bytes(raw)
    result = asyncio.run(_read_file(st, str(source), offset=1, limit=2))
    assert result["content"] == "2\tb\n3\tc"
    assert result["total_lines"] == 4 and result["next_offset"] == 3
    assert result["sha256"] == hashlib.sha256(raw).hexdigest()
