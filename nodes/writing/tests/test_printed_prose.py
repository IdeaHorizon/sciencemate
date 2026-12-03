import shutil
import subprocess

import pytest

from nodes.writing.tests.test_native_project import _state
from nodes.writing.tools.w_project import _configure_manuscript_project
from nodes.writing.tools.w_render import _render_manuscript, omitted_percentage_prose


@pytest.mark.asyncio
async def test_real_render_locates_missing_continuation_after_blank_physical_page(tmp_path):
    if not shutil.which("pdflatex"):
        pytest.skip("TeX required for source/PDF comparison")
    state = _state(tmp_path)
    project = state.project_worktree / "paper/article"
    project.mkdir()
    (project / "main.tex").write_text(r"""\documentclass{article}
\pagestyle{empty}
\begin{document}
First page.\newpage\null\newpage
\input{result}
\end{document}""")
    section = project / "result.tex"
    source = ("The estimated proportion is 42% under the independently measured conditions. "
              "In the second sample we have 12/20 = 60% after excluding the repeated observations.\n")
    section.write_text(source)
    selected = await _configure_manuscript_project(state, source_path=str(project),
                                                   main_tex="main.tex", engine="pdflatex")
    assert selected["status"] == "success", selected
    first = await _render_manuscript(state)
    assert first["status"] == "success" and first["pages"] == 3, first
    finding, = first["source_prose_omissions"]
    assert (finding["path"], finding["line"], finding["page"]) == ("paper/article/result.tex", 1, 3)
    assert finding["numeric_percent_columns_to_inspect"] == [i + 1 for i, c in enumerate(source) if c == "%"]
    assert "independently measured" in finding["source_after_percent"]
    assert section.read_text().startswith("The estimated proportion is 42%")
    section.write_text(source.replace("42%", r"42\%"))
    partial = await _render_manuscript(state)
    remaining, = partial["source_prose_omissions"]
    assert remaining["page"] == 3 and remaining["printed_prefix"].endswith("12/20 = 60")
    assert remaining["numeric_percent_columns_to_inspect"] == [section.read_text().rfind("%") + 1]
    section.write_text(source.replace("%", r"\%"))
    corrected = await _render_manuscript(state)
    assert corrected["status"] == "success" and corrected["pages"] == 3
    assert not corrected.get("source_prose_omissions")
    printed = (state.project_worktree / "paper/pages.txt").read_text().split("\f")
    assert not printed[1].strip() and "repeated observations" in " ".join(printed[2].split())


def test_intentional_comments_escaped_literals_and_visible_continuations():
    sources = [("results.tex", "样本的占比为42%并且仅在留出集上得到验证。\n"
               r"Other estimate 32\% under conditions independently checked." "\n"
               "% Source note 42% trailing comment in the source only.\n"
               r"Verbatim: \verb|Observed value 12% under a controlled intervention|.")]
    pages = ["Other estimate 32% under conditions independently checked.\n"
             "Verbatim: Observed value 12% under a controlled intervention.", "样本的占比为42"]
    result, = omitted_percentage_prose(sources, pages)
    assert result["page"] == 2 and result["line"] == 1


@pytest.mark.asyncio
async def test_printed_error_candidates_point_to_the_compiled_table_and_figure(tmp_path):
    if not shutil.which("pdflatex"):
        pytest.skip("TeX required for compiled figure and table")
    pytest.importorskip("pypdfium2")
    state = _state(tmp_path)
    project = state.project_worktree / "paper/article"
    project.mkdir()
    figure = r"\documentclass{article}\pagestyle{empty}\begin{document}6/6 = 50.0\%\end{document}"
    (project / "art.tex").write_text(figure)
    subprocess.run(["pdflatex", "-halt-on-error", "art.tex"], cwd=project, check=True,
                   stdout=subprocess.DEVNULL, timeout=60)
    (project / "main.tex").write_text(r"""\documentclass{article}
\usepackage{graphicx}
\begin{document}
\includegraphics[width=6cm]{art.pdf}
\input{table}
\end{document}""")
    (project / "table.tex").write_text("Counts 3:2 = 0.6.\n% 6/6 = 50.0\\% is a comment.\n")
    selected = await _configure_manuscript_project(state, source_path=str(project),
                                                   main_tex="main.tex", engine="pdflatex")
    assert selected["status"] == "success", selected
    render = await _render_manuscript(state)
    assert render["status"] == "success", render
    arithmetic = render["printed_arithmetic"]
    assert arithmetic["findings"][0]["matching_compiled_locations"] == [
        {"path": "paper/article/art.pdf", "asset_page": 1}]
    assert arithmetic["denominator_questions"][0]["matching_compiled_locations"] == [
        {"path": "paper/article/table.tex", "line": 1}]
