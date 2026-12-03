"""Version/currency contracts, not manuscript quality evaluation."""
import copy
import hashlib
import json

import pytest

from core.artifact_delivery import project_lookup_inventory, source_manifest_revision


def test_legacy_file_manifest_and_native_compile_identity_use_consistent_hashes():
    files = [{"path": "paper/main.tex", "sha256": "sha256:source"}]
    expected = "sha256:" + hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True,
                                                     separators=(",", ":")).encode()).hexdigest()
    assert source_manifest_revision({"files": files}) == expected
    manifest = {"schema_version": 2, "files": files,
                "project": {"working_root": "paper/native", "main_tex": "entry.tex", "project_cwd": "root"},
                "lookup_inventory": ["entry.tex"]}
    digest = source_manifest_revision(manifest)
    for key, value in (("main_tex", "other.tex"), ("working_root", "paper/another"), ("project_cwd", "main")):
        changed = copy.deepcopy(manifest)
        changed["project"][key] = value
        assert source_manifest_revision(changed) != digest
    changed = copy.deepcopy(manifest)
    changed["lookup_inventory"].append("article.cls")
    assert source_manifest_revision(changed) != digest
    changed["lookup_watch"] = {"root": "paper/native", "names": ["entry.tex", "article.cls"]}
    assert source_manifest_revision(changed) != source_manifest_revision({k: v for k, v in changed.items() if k != "lookup_watch"})


@pytest.mark.parametrize("manifest", [{"files": [], "schema_version": True}, {"files": [], "schema_version": "2"},
    {"files": [], "schema_version": 2}, {"files": "not a list"},
    {"files": [], "schema_version": 2, "project": {}, "lookup_inventory": [], "lookup_watch": []}])
def test_malformed_manifest_schema_is_rejected(manifest):
    with pytest.raises(ValueError):
        source_manifest_revision(manifest)


def test_lookup_watch_detects_shadow_candidates_without_binding_unrelated_note_bytes(tmp_path):
    root = tmp_path / "paper" / "native"
    root.mkdir(parents=True)
    (root / "entry.tex").write_text("source")
    (root / "notes.md").write_text("unrelated")
    watch = {"root": "paper/native", "names": ["entry.tex", "article.cls"], "stems": ["result"],
             "suffixes": [".pdf", ".png"], "exclude_parts": [".git"], "exclude_hidden": True}
    assert project_lookup_inventory(tmp_path, watch) == ["entry.tex"]
    (root / "notes.md").write_text("different unrelated note")
    assert project_lookup_inventory(tmp_path, watch) == ["entry.tex"]
    (root / "article.cls").write_text("new local shadow")
    (root / "result.png").write_bytes(b"new extensionless graphic candidate")
    (root / ".git").mkdir()
    (root / ".git" / "article.cls").write_text("not a build candidate")
    assert project_lookup_inventory(tmp_path, watch) == ["article.cls", "entry.tex", "result.png"]
    with pytest.raises(ValueError):
        project_lookup_inventory(tmp_path, {"root": "../outside"})


def test_conservative_unmeasured_watch_includes_new_names_but_keeps_safety_exclusions(tmp_path):
    root = tmp_path / "paper" / "native"
    root.mkdir(parents=True)
    (root / "entry.tex").write_text("source")
    watch = {"root": "paper/native", "all_files": True, "exclude_parts": [".git"],
             "exclude_paths": ["entry.pdf"], "exclude_hidden": False}
    before = project_lookup_inventory(tmp_path, watch)
    assert before == ["entry.tex"]
    (root / "new-local.cls").write_text("previously unknown shadow/input")
    (root / ".latexmkrc").write_text("editable original configuration, never executed by this projector")
    (root / "entry.pdf").write_bytes(b"generated build output")
    (root / ".git").mkdir()
    (root / ".git" / "new-local.cls").write_text("private history")
    assert project_lookup_inventory(tmp_path, watch) == [".latexmkrc", "entry.tex", "new-local.cls"]
