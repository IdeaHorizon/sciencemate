"""Compiled table labels and literal rows retain their research conditions and values."""
import pytest

from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tools.w_result_tables import result_table_observations

TEX = r"""
\begin{table}\begin{tabular}{lrr}
site & $t$ & rate \\
\midrule
east & 1 & 0.43 \\
west & 2 & 0.32 \\
east & 3 & 0.84 \\
\end{tabular}
\caption{Sample rate ($t$ = \texttt{time\_point}).}
\label{tab:rates}
\end{table}
"""


@pytest.mark.parametrize("symbol", ["t", r"\kappa"])
def test_compiled_numeric_table_compared_by_full_row_key(tmp_path, symbol):
    manuscript = TEX.replace("$t$", "$" + symbol + "$")
    state = _bound_author(tmp_path)
    results = state.project_worktree / "observation/results"
    results.mkdir(parents=True)
    raw = 'site,time_point,rate\neast,1,0.432\nwest,2,0.98\neast,2,0.84\n'
    (results / "rates.csv").write_text(raw)
    tex = [("paper/appendix.tex", manuscript)]
    observation, = result_table_observations(state, tex)
    assert observation["label"] == "tab:rates" and observation["rows_with_differences"] == 2
    assert observation["examples"] == [
        {"row_key": {"site": "west", "time_point": "2"}, "absent": False,
         "differences": {"rate": {"written": "0.32", "available": ["0.98"]}}},
        {"row_key": {"site": "east", "time_point": "3"}, "absent": True, "differences": {}}]
    corrected = manuscript.replace("0.32", "0.98").replace("east & 3", "east & 2")
    assert not result_table_observations(state, [("paper/appendix.tex", corrected)])
    # When another stratum contains the printed observation it may be valid.
    (results / "rates.csv").write_text(raw + "west,2,0.321\n")
    assert result_table_observations(state, tex)[0]["rows_with_differences"] == 1
    (results / "rates.csv").unlink()
    hidden = tmp_path / "other.csv"
    hidden.write_text(raw)
    (results / "rates.csv").symlink_to(hidden)
    assert not result_table_observations(state, tex)


def test_failure_fraction_is_consistent_with_full_observed_range():
    from nodes.writing.tools.w_result_tables import range_count_questions
    source = r"""
    \begin{table}\begin{tabular}{lrr}
    site & latency range & samples failing latency $\le 3.00$ \\
    a & 1.0--2.0 & 7/7 \\
    b & 4.0--6.0 & 0/6 \\
    c & 2.0--4.0 & 3/7 \\
    d & 2.00--3.00 & 1/9 \\
    \end{tabular}\label{tab:time}\end{table}"""
    tables = [("results.tex", source)]
    findings = range_count_questions(tables)
    assert [(r["row"], r["reported"], r["implied"]) for r in findings] == [
        ("a", "7/7", "0/7"), ("b", "0/6", "6/6")]
    assert all(r["tex"] == "results.tex" and r["label"] == "tab:time" for r in findings)
    for equivalent in ("samples passing latency $> 3.00$", "samples satisfying latency $> 3.00$"):
        assert [r["implied"] for r in range_count_questions(
            [("other.tex", source.replace(r"samples failing latency $\le 3.00$", equivalent))])] == ["0/7", "6/6"]
    corrected = source.replace("7/7", "0/7").replace("0/6", "6/6")
    assert not range_count_questions([("results.tex", corrected)])
    for unrelated in ("latency CI", "reference range", "latency interquartile range", "latency interval"):
        assert not range_count_questions([("results.tex", source.replace("latency range", unrelated))])


def test_grouped_predicate_counts_are_checked_against_the_corresponding_detail_rows():
    from nodes.writing.tools.w_result_tables import range_count_questions
    summary = r"""
    \begin{table}\begin{tabular}{lrr}
    window $t$ & latency range & samples failing latency $\le 3.00$ \\
    1 & 1.00--5.00 & 2/3 \\
    2 & 2.00--6.00 & 1/3 \\
    \end{tabular}\label{tab:summary}\end{table}"""
    detail = r"""
    \begin{table}\begin{tabular}{llr}
    site & $t$ & latency \\
    a & 1 & 1.00 \\ b & 1 & 2.00 \\ c & 1 & 5.00 \\
    a & 2 & 2.00 \\ b & 2 & 4.00 \\ c & 2 & 6.00 \\
    \end{tabular}\caption{$t$ = \texttt{time\_point}}\label{tab:rows}\end{table}"""
    def compare(first, second=detail):
        return range_count_questions([("results.tex", first), ("appendix.tex", second)])
    findings = compare(summary)
    assert [(x["row"], x["implied"], x["detail"]["satisfying"], x["detail"]["violating"])
            for x in findings] == [("1", "1/3", 2, 1), ("2", "2/3", 1, 2)]
    assert all(x["detail"]["label"] == "tab:rows" for x in findings)
    assert not compare(summary.replace("failing", "with"))
    assert not compare(summary, detail.replace("time\\_point", "other").replace("$t$", "$s$"))
    assert not compare(summary, detail.replace("c & 2 & 6.00", "c & 2 & 7.00"))
    assert not compare(summary, detail + detail)
    assert [x["row"] for x in compare(summary, detail.replace("b & 1 & 2.00", "b & 1 & 3.00"))] == ["2"]
