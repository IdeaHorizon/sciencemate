"""Editor and Writing compare the same source dictionaries without compiling them."""

import json

import pytest

from shared.lib.editor_checks import compare


def _compare(before, after, mode="substantive"):
    return compare({"main.tex": before}, {"main.tex": after}, mode=mode)


def test_existing_text_areas_only_and_normal_english_restructuring():
    source = r"""\documentclass[11pt]{article}
\usepackage{booktabs}
\title{A long report on a pilot}
\author{Y. Tan}
\begin{document}
\begin{abstract}
Only 3 probes responded. We tested 20 probes.
\end{abstract}
\input{body.tex}
\begin{table}[t]
\begin{tabular}{lr}
Low & 3\\
High & 17\\
\end{tabular}
\caption{Responses by group.}
\label{tab:r}
\end{table}
\end{document}
"""
    original = {"main.tex": source, "body.tex": r"\section{Study} We studied 20 probes."}
    revised = {
        "main.tex": source.replace("A long report on a pilot", "A pilot study")
        .replace("Only 3 probes responded. We tested 20 probes.", "Of 20 probes, only 3 responded.")
        .replace("Responses by group.", "Responses in each group."),
        "body.tex": r"\section{Study design} We recorded responses.",
    }
    report = compare(original, revised, mode="developmental")
    assert not report["blocked"], report
    assert {row["path"] for row in report["changes"]} == set(original)
    assert any("omitted number" in item for item in report["concerns"])
    assert compare(original, revised, mode="copyedit")["blocked"]


@pytest.mark.parametrize(("old", "new"), [
    ("-3.90", "+3.90"), ("3.2e-4", "3.2e4"), ("1,200", "1,300"), ("−.72", ".72"),
    (r"21.4\%", "21.4"), ("下降12％", "下降13％"), ("甲组3次乙组1次", "甲组1次乙组1次"),
    (r"$R=2.3$", r"$R=-2.3$"), (r"\(r \le 0\)", r"\(r \ge 0\)"),
    (r"$$\bar{x}$$", r"$$\bar{y}$$"), (r"\[A=B\]", r"\[B=A\]"),
    (r"\begin{align*}x &= a \end{align*}", r"\begin{align*}x &= b \end{align*}"),
    (r"\begin{equation}y=x\end{equation}", ""),
    (r"\begin{tabular}{ll}Case & Yes\\\end{tabular}", r"\begin{tabular}{ll}Case & No\\\end{tabular}"),
    (r"Case & Yes\\", r"Case & No\\"),
    (r"\label{tab:r}", r"\label{tab:new}"), (r"\eqref{x}", r"\eqref{y}"),
    (r"\citep[see][p.~2]{one,two}", r"\citep[see][p.~2]{one}"), (r"\autocite{a}", ""),
    (r"\input{chapters/one}", r"\input{chapters/two}"), (r"\input chapter", r"\input other"),
    (r"\includegraphics[width={.9\textwidth}]{figure}", r"\includegraphics[width={.9\textwidth}]{new}"),
    (r"\href{https://paper.org/a}{source}", r"\href{https://paper.org/b}{source}"),
    (r"\author{X}", r"\author{Y}"), (r"\label a", r"\label b"),
    (r"\begin{figure}[h]Plot.\end{figure}", r"\begin{figure}[t]Plot.\end{figure}"),
    (r"\newcommand{\sample}{X}", r"\newcommand{\sample}{Y}"),
])
def test_reject_new_or_substituted_literals(old, new):
    assert _compare(f"Result {old}.", f"Result {new}.")["blocked"]


@pytest.mark.parametrize("payload", [
    r"\input{any}", r"\include{new}", r"\usepackage{extra}", r"\newcommand{\ok}{new}",
    r"\immediate\write18{run}", r"\directlua{run()}", r"\csname input\endcsname",
    r"^^5cinput{extra}", r"\special{extra}", r"\begin{verbatim}new\end{verbatim}",
    r"\textbf{new}", "https://example.org/path", "files/run.py", "../other", "/absolute/path",
    "\x00", "\u202e", "\ud800", "% hidden", "{unbalanced", "$unclosed",
])
def test_candidate_must_not_expand_the_technical_scope(payload):
    assert _compare("Observation.", f"Observation. {payload}")["blocked"]


def test_comments_remain_inert_and_absent_from_review():
    before = "Observed 5\\%. % internal 999 \\input{private}\r\nNo control.\r\n"
    after = before.replace("Observed", "We observed")
    report = _compare(before, after, "copyedit")
    assert not report["blocked"]
    assert "private" not in json.dumps(report)
    assert _compare(before, before.replace("5", "999"))["blocked"]
    assert _compare(before, before.replace("% internal 999 ", ""))["blocked"]
    assert _compare(before, before.replace("5\\%", "5%"))["blocked"]


def test_keep_the_numeric_context_when_moving_and_cutting_lists_across_files():
    original = {
        "main.tex": r"\input{methods}\input{results}",
        "methods.tex": r"Three seeds (0, 1 and 2) were tested. $R=2.26$ nats. See \cite{a}.",
        "results.tex": r"Results show $R=2.26$ nats. No gain was detected.",
    }
    candidate = dict(original)
    candidate["methods.tex"] = "We tested three seeds."
    candidate["results.tex"] += r" Compare \cite{a}."
    report = compare(original, candidate, mode="developmental")
    assert not report["blocked"], report
    assert any("omitted" in item for item in report["concerns"])
    assert _compare("The term is $R=2.26$. End.", "End.")["blocked"]


@pytest.mark.parametrize(("before", "after"), [
    ("The result may apply only under cooling.", "The result applies universally."),
    ("仅在低温下观察到差异，尚不能推断因果。", "结果证明存在因果关系。"),
    ("No controls were available.", ""),
])
def test_qualifier_edits_are_reviewed_in_context_without_a_verdict(before, after):
    prefix = "\\section{Results}\n\n"
    report = _compare(prefix + before, prefix + after)
    assert not report["blocked"] and report["concerns"]
    row, = report["changes"]
    assert "qualification" in row["review"]
    assert row["before"] == before and row["after"] == after
    assert row["before_line"] == 3


def test_same_value_inventory_can_conceal_a_group_swap():
    left = r"A gained 3.2\% and B gained 9.5\%."
    right = r"A gained 9.5\% and B gained 3.2\%."
    report = _compare(left, right)
    assert report["concerns"]
    row, = report["changes"]
    assert "quantity or formula" in row["review"]
    assert (row["before"], row["after"]) == (left, right)


def test_reflow_hyphens_percent_spacing_and_reordering_are_not_new_values():
    left = r"Among 1,200 cases, F1 rose 20\%. Trial dates 2019 to 2022."
    right = "Trial dates 2019--2022.\nF-1 rose 20~\\% among 1200 cases."
    assert not _compare(left, right)["blocked"]


def test_source_identity_and_bounds():
    original = {"main.tex": "Text."}
    for candidate in ({}, {**original, "x.tex": ""}, {"main.tex": None}, {"main.tex": "x" * 240_001}):
        assert compare(original, candidate, mode="copyedit")["blocked"]
    for path in ("../bad.tex", "photo.png", "/absolute.tex", "dir\\file.tex"):
        assert compare({path: "A"}, {path: "B"}, mode="copyedit")["blocked"]
    assert compare(original, original, mode="unknown")["blocked"]
    same = compare(original, original, mode="copyedit")
    assert same == dict(blocked=[], concerns=[], changes=[], change_count=0, truncated=False)


def test_bounded_deterministic_excerpts_and_late_protected_changes():
    left = ("仅在这个范围内可以观察到阳性结果。" * 2500)
    right = ("在各种范围都可以观察到阳性结果。" * 2500)
    report = _compare(left + "观测值为1。", right + "观测值为2。")
    assert report["blocked"] and report["truncated"]
    assert len(json.dumps(report)) <= 10_000
    assert report == _compare(left + "观测值为1。", right + "观测值为2。")
    assert report["changes"] and report["change_count"] == 2501


def test_protected_includes_are_not_mistaken_for_ordinary_prose():
    original = {
        "paper/main.tex": r"\begin{document}\input{body}\end{document}",
        "paper/body.tex": r"Report.\begin{tabular}{l}\input{rows}\end{tabular}",
        "paper/rows.tex": r"Present\\Absent\\",
    }
    candidate = dict(original)
    candidate["paper/body.tex"] = candidate["paper/body.tex"].replace("Report.", "Tests.")
    assert not compare(original, candidate, mode="substantive")["blocked"]
    candidate["paper/rows.tex"] = r"Absent\\Present\\"
    assert compare(original, candidate, mode="substantive")["blocked"]


def test_protection_reaches_across_nested_formula_inputs():
    original = {
        "main.tex": r"See $a=\input{terms}$. Explanation.",
        "terms.tex": r"\input{factor}x",
        "factor.tex": "positive",
    }
    candidate = {**original, "factor.tex": "negative"}
    assert compare(original, candidate, mode="developmental")["blocked"]


def test_json_size_includes_escaped_filenames_and_error_messages():
    original = {"🌐" * 99 + f"{n}.tex": "Paper." for n in range(30)}
    candidate = dict.fromkeys(original, r"\input{unsafe}")
    report = compare(original, candidate, mode="substantive")
    assert report["blocked"] and report["truncated"]
    assert len(json.dumps(report)) <= 10_000


def test_verbatim_and_nested_macro_definitions_are_immutable_without_blocking_prose_edits():
    before = r"\def\trial#1{A {test} #1} Median. \verb|% and \input{file}| Cost \$5. End."
    after = before.replace("Median.", "The median.")
    assert not _compare(before, after)["blocked"]
    for change in (after.replace("test", "new"), after.replace("file", "other"), after.replace("5", "6")):
        assert _compare(before, change)["blocked"]


def test_omissions_of_repeated_inline_results_can_leave_the_evidence_in_an_unchanged_file():
    original = {"main.tex": r"Estimate $R=2.26$. \input{results}", "results.tex": "$R=2.26$."}
    revised = {**original, "main.tex": r"See the full estimate. \input{results}"}
    report = compare(original, revised, mode="substantive")
    assert not report["blocked"] and report["concerns"]


def test_chinese_manuscript_fixture_copy_preserves_the_data_table_and_citations(tmp_path):
    from nodes.writing.tests.test_w_rebuild import _brief, _state
    from nodes.writing.tools.w_common import load_genre
    from nodes.writing.tools.w_render import _assemble

    state = _state(tmp_path)
    brief = _brief(state)
    entry = _assemble(state, brief, load_genre(brief["genre"]))
    original = {
        p.relative_to(entry.parent).as_posix(): p.read_text()
        for p in entry.parent.rglob("*.tex")
    }
    path = "sections/results.tex"
    candidate = dict(original)
    candidate[path] = original[path].replace("从低到高依次为", "从低到高为", 1)
    report = compare(original, candidate, mode="copyedit")
    assert not report["blocked"], report
    row, = report["changes"]
    assert row["path"] == path and "0.606" in row["before"]
    candidate[path] = candidate[path].replace("0.606", "0.609", 1)
    assert compare(original, candidate, mode="copyedit")["blocked"]
    assert (entry.parent / path).read_text() == original[path]
