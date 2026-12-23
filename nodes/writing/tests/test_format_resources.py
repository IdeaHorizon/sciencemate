"""Actual format tooling/build regressions, never manuscript-quality evidence."""
import asyncio
import hashlib
import shutil
from pathlib import Path

import pytest

from core.bootstrap import bootstrap
from core.tool_registry import execute
from nodes.writing.tests.test_author_sources import _state
from nodes.writing.tools.w_common import paper_dir
from nodes.writing.tools.w_format import _asset_rows


@pytest.mark.parametrize("family", ["revtex", "ieee", "acm", "springer_nature", "elsevier", "plos", "tmlr"])
def test_bundled_source_and_derived_assets_match_recorded_upstream_bytes(family):
    root, record, rows = _asset_rows(family)
    assert rows and record["source_url"].startswith("https://")
    assert any(Path(r["path"]).suffix == ".bst" for r in rows)
    assert all((root / r["path"]).is_file() for r in rows)


@pytest.mark.parametrize("request_options,expected", [
    ({"venue": "generic"}, "11pt,a4paper"),
    ({"venue": "Elsevier", "columns": 2}, "final,5p,twocolumn"),
    ({"format_id": "elsevier", "journal_option": "3p", "columns": 2}, "final,3p,twocolumn"),
    ({"format_id": "elsevier", "reference_style": "elsarticle-harv"}, "preprint,12pt,authoryear"),
    ({"format_id": "elsevier", "journal_option": "review"}, "review,12pt"),
    ({"format_id": "revtex", "journal_option": "pra", "columns": 2}, "aps,pra,reprint,twocolumn"),
    ({"format_id": "ieee", "article_type": "conference", "columns": 1}, "conference,onecolumn"),
    ({"format_id": "elsevier", "stage": "accepted", "journal_option": "1p"}, "final,1p"),
])
def test_requested_journal_layout_reaches_the_entry(tmp_path, request_options, expected):
    bootstrap()
    prepared = asyncio.run(execute(
        "prepare_manuscript_format", _state(tmp_path),
        section_ids=["discussion"], **request_options,
    ))
    assert prepared["status"] == "success", prepared
    entry = Path(prepared["main_path"]).read_text()
    assert entry.startswith(r"\documentclass[" + expected + "]")
    assert prepared["format"]["columns"] == request_options.get("columns", 1)
    assert r"\input{sections/discussion.tex}" in entry
    assert r"\begin{abstract}" not in entry and "sections/abstract.tex" not in entry
    assert not (Path(prepared["main_path"]).parent / "sections/abstract.tex").exists()


@pytest.mark.parametrize("options", [
    {"format_id": "elsevier", "journal_option": "preprint", "columns": 2},
    {"format_id": "elsevier", "journal_option": "5p", "columns": 1},
    {"format_id": "elsevier", "journal_option": "1p", "columns": 2},
    {"format_id": "elsevier", "journal_option": "cas-dc"},
    {"format_id": "tmlr", "columns": 2},
    {"format_id": "elsevier", "stage": "accepted"},
    {"format_id": "elsevier", "stage": "accepted", "journal_option": "review"},
    {"format_id": "ieee", "article_type": "journal", "journal_option": "conference"},
    {"venue": "Unknown journal", "stage": "initial"},
    {"venue": "Unknown journal"},
    {"venue": "IEEE", "format_id": "elsevier"},
    {"venue": "https://elsevier.com.invalid/journal", "stage": "revision"},
])
def test_unresolved_layout_never_installs_a_different_template(tmp_path, options):
    bootstrap()
    state = _state(tmp_path)
    result = asyncio.run(execute("prepare_manuscript_format", state, **options))
    assert result["status"] == "needs_selection" and result["error"]
    assert not (paper_dir(state) / "formatted-manuscript").exists()


@pytest.mark.parametrize("family,language,columns", [
    (f, "en", None) for f in
    ["generic", "revtex", "ieee", "acm", "springer_nature", "elsevier", "plos", "tmlr"]
] + [("generic", "zh", None), ("elsevier", "en", 2), ("revtex", "en", 2)])
def test_real_prepared_project_builds_custom_structure_equation_citations_table(
    tmp_path, family, language, columns,
):
    bootstrap()
    state = _state(tmp_path)
    multiple = family in {"elsevier", "revtex", "springer_nature"}
    authors = ["K. Example", "J. Sample"] if multiple else []
    prepared = asyncio.run(execute(
        "prepare_manuscript_format", state, format_id=family, authors=authors,
        title="工程排版验证" if language == "zh" else "Engineering format verification",
        language=language,
        section_ids=["abstract", "definitions", "proof"], stage="initial", columns=columns,
        **({"anonymous": True} if family == "acm" else {}),
    ))
    assert prepared["status"] == "success", prepared
    paths = prepared["section_paths"]
    Path(paths["abstract"]).write_text("This document tests a local formatting implementation. It makes no research claim.")
    Path(paths["definitions"]).write_text(r"""\section{Definitions}
Let $x$ denote a dimensionless variable. Equation~\ref{eq:identity} defines the
identity used in this engineering fixture. Shannon's original article is cited
only to test bibliography transport~\cite{shannon1948}.
\begin{equation}\label{eq:identity} (x+1)^2=x^2+2x+1.\end{equation}
\begin{table}[tb]\centering
\caption{Values used only in a format fixture.}\label{tab:values}
\begin{tabular}{lr}\toprule Variable & Value \\ \midrule $x$ & 1 \\ $x+1$ & 2 \\ \bottomrule\end{tabular}
\end{table}
""")
    Path(paths["proof"]).write_text(r"\section{Verification} Expanding the product gives Eq.~\ref{eq:identity}. Table~\ref{tab:values} exercises a cross-reference. This is a build regression, not a study or manuscript-quality evaluation.")
    if columns == 2:
        with Path(paths["proof"]).open("a") as stream:
            stream.write(r"\par\ifdim\columnwidth<.8\textwidth Two columns\else One column\fi")
    root = Path(prepared["main_path"]).parent
    (root / "refs.bib").write_text("""@article{shannon1948,
 author={Claude E. Shannon},
 title={A Mathematical Theory of Communication},
 journal={The Bell System Technical Journal},
 year={1948}, volume={27}, number={3}, pages={379--423},
 doi={10.1002/j.1538-7305.1948.tb01338.x}
}
""")
    observed = asyncio.run(execute("inspect_manuscript_structure", state))
    assert observed["status"] == "success", observed
    assert observed["findings"] == [], observed
    assert [r["heading"] for r in observed["headings_in_literal_order"]] == ["Definitions", "Verification"]
    if not (shutil.which("latexmk") or shutil.which("tectonic")):
        pytest.skip("Rendering the prepared manuscript requires an installed LaTeX toolchain")
    rendered = asyncio.run(execute("render_manuscript", state))
    if rendered.get("status") != "success":
        print(rendered.get("error"), rendered.get("log_tail"))
    assert rendered["status"] == "success", rendered
    assert Path(rendered["pdf_path"]).read_bytes().startswith(b"%PDF-")
    text = (paper_dir(state) / "pages.txt").read_text()
    assert "Shannon" in text and "??" not in text and "[?]" not in text
    compact = "".join(text.casefold().split())
    assert ("工程排版验证" if language == "zh" else "engineeringformatverification") in compact
    assert "definitions" in compact and "verification" in compact
    if authors:
        assert "example" in compact and "sample" in compact
    if columns == 2:
        assert "twocolumns" in compact
    # Native outline navigation must never fabricate sections/<id> paths.
    before = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*.tex")}
    outline = asyncio.run(execute("write_outline", state, outline={"parts": [
        {"id": "definitions", "path": "sections/definitions.tex"}, {"id": "proof", "path": "sections/proof.tex"}]}))
    assert outline["status"] == "success", outline
    assert set(outline["section_paths"]) == {"definitions", "proof"}
    assert before == {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*.tex")}
    from nodes.writing.tools.w_deliver import manuscript_content
    inline = manuscript_content(state)
    assert "Engineering format verification" in inline or "工程排版验证" in inline
    assert len(inline) < 15000, "Official class/style implementation stays in actual files, not the inline research narrative"
    if family == "tmlr":
        asset = root / "tmlr.sty"
        asset.write_text(asset.read_text() + "\n% actual author change\n")
        assert "actual author change" in manuscript_content(state), "A changed macro file is no longer a byte-verified bundled asset"


def test_existing_project_is_preserved_and_explicit_conversion_uses_new_destination(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    first = asyncio.run(execute("prepare_manuscript_format", state, title="Original", section_ids=["abstract", "theorem"]))
    original = Path(first["main_path"])
    original.write_text(original.read_text() + "% real author customization\n")
    before = original.read_bytes()
    ordinary = asyncio.run(execute("prepare_manuscript_format", state, format_id="tmlr"))
    assert ordinary["status"] == "existing_project" and original.read_bytes() == before
    converted = asyncio.run(execute("prepare_manuscript_format", state, format_id="tmlr", conversion=True, destination="new-target"))
    assert converted["status"] == "success", converted
    assert original.read_bytes() == before
    assert "tmlr.bst" in converted["format"]["resources"]["installed_files"]
    assert "plainnat" not in Path(converted["main_path"]).read_text()
    assert not any(name in Path(converted["main_path"]).read_text() for name in ["Author One", "Your title", "Test abstract"])


@pytest.mark.parametrize("kwargs", [
    {"format_id": "tmlr", "anonymous": False},
    {"format_id": "tmlr", "authors": ["Real Name"]},
    {"format_id": "revtex", "journal_option": "../../other"},
    {"destination": "../outside"},
    {"section_ids": ["../outside"]},
    {"section_ids": ["a", "a"]},
    {"requirements": [{"text": "An invented rule", "kind": "requirement"}]},
])
def test_invalid_selection_does_not_install_or_overwrite_an_author_project(tmp_path, kwargs):
    bootstrap()
    state = _state(tmp_path)
    result = asyncio.run(execute("prepare_manuscript_format", state, **kwargs))
    assert result["status"] == "error", result
    assert not (paper_dir(state) / "manuscript_project.json").exists()
    assert not (paper_dir(state) / "formatted-manuscript/main.tex").exists()


def test_layout_follows_the_selected_entry_not_the_last_template(tmp_path):
    from nodes.writing.tools.w_format import format_context

    bootstrap()
    state = _state(tmp_path)
    initial = asyncio.run(execute("prepare_manuscript_format", state, venue="Elsevier", columns=2))
    root = Path(initial["main_path"]).parent
    for directory, entry in [(root, "letter.tex"), (root.parent / "other", "main.tex")]:
        directory.mkdir(exist_ok=True)
        (directory / entry).write_text(r"\documentclass{article}\begin{document}Text\end{document}")
        changed = asyncio.run(execute(
            "configure_manuscript_project", state, source_path=str(directory), main_tex=entry,
        ))
        assert changed["status"] == "success"
        assert format_context(state) == {}
    asyncio.run(execute(
        "configure_manuscript_project", state, source_path=str(root), main_tex="main.tex",
    ))
    assert format_context(state)["columns"] == 2


def test_structure_reports_real_defects_without_requiring_imrad(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    prepared = asyncio.run(execute("prepare_manuscript_format", state, section_ids=["abstract", "theorem"]))
    Path(prepared["section_paths"]["theorem"]).write_text(r"\section{Main theorem} A derivation cites~\citep[p.~2]{missing} and Eq.~\eqref{absent}.\label{twice}\label{twice}")
    report = asyncio.run(execute("inspect_manuscript_structure", state))
    kinds = {f["kind"] for f in report["findings"]}
    assert {"duplicate_label", "unresolved_literal_reference", "citation_key_not_in_project_bibliography"} <= kinds
    assert not any("methods" in str(f).lower() for f in report["findings"])


def test_front_matter_observation_locates_sample_and_preserves_anonymous_mode(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    result = asyncio.run(execute("prepare_manuscript_format", state))
    path = Path(result["main_path"])
    header = r"\author{Q.~Author}" + "\n" + r"\affil[1]{Research {Institute}}" + "\n" + r"% \author{A.~Author}"
    path.write_text(path.read_text().replace(r"\begin{document}", header + "\n" + r"\begin{document}"))
    report = asyncio.run(execute("inspect_manuscript_structure", state))
    samples = [f for f in report["findings"] if f["kind"] == "possible_front_matter_placeholder"]
    assert [(s["text"], s["source"]) for s in samples] == [("Q.~Author", "main.tex")]
    assert any(row["text"] == "Research {Institute}" for row in report["literal_author_metadata"])
    path.write_text(path.read_text().replace("Q.~Author", "Anonymous"))
    report = asyncio.run(execute("inspect_manuscript_structure", state))
    assert not any(f["kind"] == "possible_front_matter_placeholder" for f in report["findings"])


def test_template_identity_tracks_the_bound_files_even_if_project_notes_claim_original(tmp_path):
    import json
    from nodes.writing.tools.w_format import format_context, is_verified_format_asset
    from nodes.writing.tools.w_project import review_source_manifest
    bootstrap()
    state = _state(tmp_path)
    result = asyncio.run(execute("prepare_manuscript_format", state, format_id="tmlr"))
    assert result["status"] == "success"
    project = Path(result["main_path"]).parent
    style = project / "tmlr.sty"
    old = review_source_manifest(state)
    style.write_text(style.read_text() + "\n% local modification\n")
    # A stale/rewritten local installation receipt must not bless the new bytes.
    profile_path = paper_dir(state) / "manuscript_format.json"
    profile = json.loads(profile_path.read_text())
    profile["resources"]["installed_files"]["tmlr.sty"] = hashlib.sha256(style.read_bytes()).hexdigest()
    profile_path.write_text(json.dumps(profile))
    current = review_source_manifest(state)

    def statuses(manifest):
        observed = format_context(state, manifest)["resource_comparison"]
        assert observed["source_revision"] == manifest["revision"]
        assert observed["observation_mode"] == "review_source_tree"
        assert observed["release_source"].startswith("https://")
        return {Path(row["path"]).name: row["status"] for row in observed["observed_local_assets"]}

    assert statuses(old)["tmlr.sty"] == "matches_release"
    assert statuses(current)["tmlr.sty"] == "differs_from_release"
    assert statuses(current)["tmlr.bst"] == "matches_release"
    assert not is_verified_format_asset(state, style)
    assert "resource_comparison" not in format_context(state)
    assert format_context(state, {**current, "files": []})["resource_comparison"]["observed_local_assets"] == []
    profile_path.unlink()
    imported = format_context(state, current)["resource_comparison"]
    assert imported["reference_basis"] == "observed_asset_names"
    assert statuses(current)["tmlr.sty"] == "differs_from_release"
