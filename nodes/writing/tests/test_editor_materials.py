"""The independent Editor receives project bytes, never direct project access."""

import hashlib
import json
from pathlib import Path

import pytest

from core.side_effect_contract import declare_read_only
from core.tool_call_cache import generation
from nodes.writing.editor_materials import apply_files, check_materials, prepare
from nodes.writing.tests.test_claim_context import _state
from nodes.writing.tests.test_w_rebuild import _brief
from nodes.writing.tests.test_w_rebuild import _state as rebuild_copy
from nodes.writing.tools.w_common import load_genre
from nodes.writing.tools.w_render import _assemble


@pytest.fixture
def project(tmp_path):
    state, paper, manuscript = _state(tmp_path)
    state.hook_state["node_inputs"] = {"writing_work": {"scope": "complete_manuscript"}}
    return state, paper, manuscript


def test_freeze_full_rebuild_fixture_on_copy_only(tmp_path):
    state = rebuild_copy(tmp_path)
    state.hook_state["node_inputs"].update(
        writing_work={"scope": "complete_manuscript"}, material_paths=["sources"]
    )
    with pytest.raises(ValueError, match="Missing"):
        prepare(state, mode="substantive")  # Fragments alone are not the selected paper.
    brief = _brief(state)
    entry = _assemble(state, brief, load_genre(brief["genre"]))
    root = state.project_worktree
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    packet = prepare(state, mode="substantive")
    assert packet["entry"] == "paper/manuscript/main.tex"
    assert packet["files"] == {
        p.relative_to(root).as_posix(): p.read_bytes().decode()
        for p in [entry, *(entry.parent / "sections").glob("*.tex")]
    }
    assert list(packet["evidence"]) == ["sources/four_model_tables_excerpt.md"]
    assert check_materials(state, json.loads(json.dumps(packet)))
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_selected_native_entry_and_recursive_sources_round_trip_exact_bytes(project):
    state, paper, manuscript = project
    spec = {"working_root": "paper/manuscript", "main_tex": "src/paper.tex", "project_cwd": "main"}
    (paper / "manuscript_project.json").write_text(json.dumps(spec))
    folder = manuscript / "src"
    (folder / "chapters").mkdir(parents=True)
    old = (manuscript / "main.tex").read_bytes()
    (folder / "paper.tex").write_bytes(
        b"\xef\xbb\xbf% \\input{ignored}\r\n\\input chapters/report\r\n\\include{extra.tex}\r\n"
    )
    (folder / "chapters" / "report.tex").write_text(r"\subfile{methods}")
    part = folder / "chapters" / "methods.tex"
    part.write_bytes("\ufeff% 注释\r\nMeasured output\r\nLast line.".encode())
    (folder / "extra.tex").write_text(r"\input{chapters/report}")
    (folder / "ignored.tex").write_text("Not part of this draft")
    (manuscript / "extra.tex").write_text("A different working directory")
    packet = prepare(state, mode="developmental")
    files = packet["files"]
    prefix = "paper/manuscript/src/"
    assert packet["entry"] == prefix + "paper.tex"
    assert list(files) == [
        prefix + name
        for name in ("paper.tex", "chapters/report.tex", "chapters/methods.tex", "extra.tex")
    ]
    for name, text in files.items():
        assert text.encode() == (state.project_worktree / name).read_bytes()
    original = part.read_bytes()
    permissions = part.stat().st_mode
    key = prefix + "chapters/methods.tex"
    gen = generation(state)
    apply_files(state, files, {key: files[key].replace("Measured", "Observed")})
    assert part.read_bytes() == original.replace(b"Measured", b"Observed")
    assert part.stat().st_mode == permissions
    assert (manuscript / "main.tex").read_bytes() == old
    assert files[key].encode() == original
    assert generation(state) > gen and not check_materials(state, packet)


@pytest.mark.parametrize(
    "bad",
    [
        r"\input{missing}",
        r"\input{\variable}",
        r"\input{}",
        r"\include{main}",
        r"\includeonly{methods}",
        r"\import{chapters}{methods}",
        r"\input{../escape}",
        r"\input{.env.tex}",
        r"\input{attachment.dat}",
        "a" * 120_001,
        "\x00",
    ],
    ids=[
        "missing",
        "dynamic",
        "empty",
        "cycle",
        "partial",
        "import",
        "escape",
        "sensitive",
        "non-tex",
        "too-large",
        "binary",
    ],
)
def test_unavailable_full_sources_are_never_silently_omitted(project, bad):
    state, paper, manuscript = project
    (paper / "escape.tex").write_text("Outside chosen manuscript")
    (manuscript / ".env.tex").write_text("Secret")
    (manuscript / "attachment.dat").write_text("Attachment")
    (manuscript / "main.tex").write_text(bad)
    with pytest.raises(ValueError):
        prepare(state, mode="copyedit")


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "readonly", "secret"])
def test_every_included_file_must_be_safe_and_editable(project, monkeypatch, kind):
    state, _, manuscript = project
    (manuscript / "main.tex").write_text(r"\input{methods}")
    path = manuscript / "methods.tex"
    target = manuscript / "other.tex"
    secret = "ExampleTokenValueForManuscript"
    target.write_text("Other paper")
    if kind == "symlink":
        path.symlink_to(target)
    elif kind == "hardlink":
        path.hardlink_to(target)
    elif kind == "readonly":
        path.write_text("User reference")
        path.chmod(0o444)
    else:
        monkeypatch.setenv("EXAMPLE_TOKEN", secret)
        path.write_text("Study\n% " + secret)
    with pytest.raises(ValueError) as error:
        prepare(state, mode="substantive")
    assert secret not in str(error.value)


@pytest.mark.parametrize(
    "restriction", ["focused_edit", "standalone_document", "read_only", "host", "resume"]
)
def test_no_expansion_of_scope_when_preparing_or_applying(project, restriction):
    state, _, manuscript = project
    packet = prepare(state, mode="copyedit")
    old = (manuscript / "main.tex").read_bytes()
    inputs = state.hook_state["node_inputs"]
    if restriction == "host":
        declare_read_only(state)
    elif restriction == "resume":
        inputs["writing_revision_delta"] = {"writing_work": {"scope": "focused_edit"}}
    else:
        inputs["writing_work"]["scope"] = restriction
    assert not check_materials(state, packet)
    with pytest.raises(ValueError):
        prepare(state, mode="copyedit")
    with pytest.raises(ValueError):
        apply_files(state, packet["files"], {packet["entry"]: "Another draft"})
    assert (manuscript / "main.tex").read_bytes() == old


def test_evidence_and_style_are_disjoint_authorized_and_byte_bound(project, tmp_path, monkeypatch):
    state, paper, _ = project
    root = state.project_worktree
    sources = root / "sources"
    outside = tmp_path / "outside.txt"
    outside.write_text("Outside")
    other = root / "unrelated.txt"
    other.write_text("Unassigned")
    (sources / "redirect.txt").symlink_to(other)
    (sources / ".env.txt").write_text("Hidden")
    (sources / "binary.md").write_bytes(b"%PDF-1.4\n")
    secret = "ExampleCredentialForMaterial"
    monkeypatch.setenv("EXAMPLE_TOKEN", secret)
    (sources / "secret.md").write_text("x" * 9000 + secret)
    (sources / "README.md").write_text("Group A was measured before B.")
    (sources / "example.txt").write_text("A style example, not a measurement.")
    (sources / "duplicate.txt").write_bytes((sources / "example.txt").read_bytes())
    (sources / "unread").mkdir()
    (sources / "unread" / "other.csv").write_text("No broad directory walk.")
    data = root / "observed.tsv"
    data.write_text("A\t7")
    state.files_read.update(
        map(str, [outside, data, paper / "argument.md", paper / "analysis" / "result.txt"])
    )
    state.hook_state["writing_evidence_paths"] = ["sources/example.txt"]
    (paper / "analysis" / "recheck.py").write_text("print(7 / 11)")
    state.hook_state["writing_calculation_paths"] = ["paper/analysis/recheck.py"]
    state.hook_state["node_inputs"]["writing_work"].update(
        material_paths=["sources", str(outside), "."],
        style_samples=["sources/example.txt", str(other), str(outside), "sources/binary.md"],
    )
    packet = prepare(state, mode="substantive")
    assert packet["samples"] == {"sources/example.txt": "A style example, not a measurement."}
    assert set(packet["evidence"]) == {
        "sources/records.csv",
        "sources/README.md",
        "observed.tsv",
        "paper/analysis/recheck.py",
        "paper/analysis/result.txt",
    }
    for key, text in packet["evidence"].items():
        assert text == (root / key).read_text()
    assert secret not in json.dumps(packet)
    assert check_materials(state, packet)
    other.write_text("Other file changed")
    state.files_read.add(str(other))
    assert check_materials(state, packet)
    (sources / "example.txt").write_text("Different voice")
    assert not check_materials(state, packet)
    packet = prepare(state, mode="copyedit")
    state.hook_state["node_inputs"]["writing_work"]["material_paths"] = []
    assert not check_materials(state, packet)


@pytest.mark.parametrize("route", ["read", "assigned", "directory", "style"])
def test_independent_edit_excludes_reviews_notes_and_memory(project, route):
    state, _, _ = project
    root = state.project_worktree
    private = [
        "reviews/opinion.md",
        "reviews/review_critique__draft.json",
        "notes/author.md",
        "MEMORY.md",
        "runs/author/messages.json",
        "sessions/turn.json",
    ]
    for name in private:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Earlier deliberations")
    source = "sources/records.csv"
    plan = state.hook_state["node_inputs"]["writing_work"]
    plan["material_paths"] = [source]
    if route == "read":
        state.files_read.update(str(root / name) for name in private)
    elif route == "directory":
        plan["material_paths"].extend(["reviews", "notes", "runs/author", "sessions"])
    else:
        plan["material_paths"].extend(private)
        if route == "style":
            plan["style_samples"] = private
    packet = prepare(state, mode="copyedit")
    assert packet["samples"] == {}
    assert packet["evidence"] == {source: (root / source).read_text()}
    assert set(packet["material_sha256"]) == {source}
    assert check_materials(state, packet)
    if route == "read":
        # A pre-existing packet containing an earlier review must expire on resume.
        packet["evidence"][private[0]] = "Earlier deliberations"
        packet["material_sha256"][private[0]] = hashlib.sha256(b"Earlier deliberations").hexdigest()
        assert not check_materials(state, packet)


def test_limits_and_changes_after_the_visible_excerpt(project):
    state, _, _ = project
    sources = state.project_worktree / "sources"
    for i in range(6):
        (sources / f"data{i}.csv").write_text("A,12\n" * 4000)
        (sources / f"example{i}.md").write_text("A paragraph.\n" * 2000)
    state.hook_state["node_inputs"]["writing_work"].update(
        material_paths=["sources"], style_samples=[f"sources/example{i}.md" for i in range(6)]
    )
    packet = prepare(state, mode="substantive")
    assert 0 < sum(map(len, packet["evidence"].values())) <= 25_000
    assert 0 < sum(map(len, packet["samples"].values())) <= 10_000
    assert not set(packet["evidence"]) & set(packet["samples"])
    assert check_materials(state, packet)
    key = next(iter(packet["evidence"]))
    assert key in packet["truncated_materials"]
    with (state.project_worktree / key).open("a") as stream:
        stream.write("B,23\n")
    assert not check_materials(state, packet)


@pytest.mark.parametrize(
    "target", ["paper/manuscript/unused.tex", "paper/analysis/result.txt", "../other.tex"]
)
def test_a_candidate_cannot_add_its_own_write_authority(project, target):
    state, _, manuscript = project
    unused = manuscript / "unused.tex"
    unused.write_text("Unrelated paper")
    packet = prepare(state, mode="copyedit")
    entry, files = packet["entry"], packet["files"]
    for original in [files, {**files, target: unused.read_text()}]:
        with pytest.raises(ValueError):
            apply_files(state, original, {entry: "A change", target: "Replacement"})
    with pytest.raises(ValueError):
        apply_files(state, files, {entry: files[entry] + r"\input{unused}"})
    assert unused.read_text() == "Unrelated paper"
    assert (manuscript / "main.tex").read_bytes() == files[entry].encode()


def test_conflict_in_an_unchanged_chapter_prevents_all_changes(project):
    state, _, manuscript = project
    entry = manuscript / "main.tex"
    entry.write_text(r"Old text.\input{methods}")
    chapter = manuscript / "methods.tex"
    chapter.write_text("Original methods.")
    packet = prepare(state, mode="substantive")
    chapter.write_text("Later edits by the author.")
    assert not check_materials(state, packet)
    with pytest.raises(ValueError, match="changed"):
        apply_files(state, packet["files"], {packet["entry"]: r"New text.\input{methods}"})
    assert entry.read_text() == r"Old text.\input{methods}"
    assert chapter.read_text() == "Later edits by the author."


@pytest.mark.parametrize("concurrent", [False, True])
def test_rollback_after_partial_publish_preserves_concurrent_edits(
    project, monkeypatch, concurrent
):
    state, _, manuscript = project
    entry, part = manuscript / "main.tex", manuscript / "part.tex"
    entry.write_bytes(b"Old text.\r\n\\input{part}\r\n")
    part.write_text("Old methods.")
    packet = prepare(state, mode="copyedit")
    files = packet["files"]
    changes = {k: v.replace("Old", "New") for k, v in files.items()}
    replace = Path.replace

    def fail_second_publish(path, target):
        if target == part:
            assert entry.read_text().startswith("New text.")
            if concurrent:
                entry.write_text("A later author edit.")
            raise OSError("Disk failure")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_second_publish)
    with pytest.raises(ValueError, match="rollback incomplete" if concurrent else "safely apply"):
        apply_files(state, files, changes)
    assert part.read_text() == "Old methods."
    expected = b"A later author edit." if concurrent else files[packet["entry"]].encode()
    assert entry.read_bytes() == expected
    assert not list(manuscript.glob(".editor-*"))


def test_replacement_preserves_the_shared_workspace_version_witness(project):
    state, _, manuscript = project
    state.hook_state["_conversation_workspace"] = True
    entry = manuscript / "main.tex"
    packet = prepare(state, mode="copyedit")
    versions = state.hook_state["_research_file_versions"] = {str(entry): "stale"}
    updated = packet["files"][packet["entry"]].replace("seven", "7")
    with pytest.raises(ValueError, match="version conflict"):
        apply_files(state, packet["files"], {packet["entry"]: updated})
    versions[str(entry)] = hashlib.sha256(entry.read_bytes()).hexdigest()
    apply_files(state, packet["files"], {packet["entry"]: updated})
    assert versions[str(entry)] == hashlib.sha256(updated.encode()).hexdigest()


@pytest.mark.asyncio
async def test_real_format_must_have_an_authored_body(project):
    from nodes.writing.tools.w_format import _prepare_manuscript_format

    state, _, _ = project
    configured = await _prepare_manuscript_format(
        state,
        format_id="generic",
        title="Pilot",
        section_ids=["abstract", "results"],
        conversion=True,
    )
    with pytest.raises(ValueError, match="No authored manuscript"):
        prepare(state, mode="developmental")
    part = Path(configured["section_paths"]["results"])
    part.write_text("The second batch produced a higher yield.")
    packet = prepare(state, mode="developmental")
    assert packet["files"][part.relative_to(state.project_worktree).as_posix()] == part.read_text()
    assert "paper/manuscript/main.tex" not in packet["files"]


def test_honor_a_narrower_editing_mode_or_withdrawn_permission(project):
    state, _, _ = project
    inputs = state.hook_state["node_inputs"]
    inputs["writing_work"]["editing_mode"] = "copyedit"
    with pytest.raises(ValueError, match="mode"):
        prepare(state, mode="developmental")
    packet = prepare(state, mode="copyedit")
    inputs["writing_revision_delta"] = {"writing_work": {"editing_mode": "off"}}
    assert not check_materials(state, packet)
    with pytest.raises(ValueError, match="mode"):
        apply_files(state, packet["files"], {packet["entry"]: "Revision"})


def test_commands_quoted_as_text_or_beyond_the_body_cannot_add_edit_targets(project):
    state, _, manuscript = project
    text = r"\begin{document}Line break\\input{unused}\end{document}\input{unused}"
    (manuscript / "main.tex").write_text(text)
    (manuscript / "unused.tex").write_text("Do not send this older draft.")
    packet = prepare(state, mode="copyedit")
    assert packet["files"] == {packet["entry"]: text}


def test_scaffold_cannot_be_redirected_to_another_editable_directory(project):
    state, paper, manuscript = project
    moved = manuscript.rename(paper / "other-manuscript")
    manuscript.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ValueError, match="selected working copy"):
        prepare(state, mode="copyedit")
