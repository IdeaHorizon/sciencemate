"""A paired excerpt identifies what to verify. It never adjudicates the inference."""

from nodes.writing.argument_comparisons import argument_comparisons


def test_reworded_quantitative_series_and_nonnumerical_conclusion():
    pairs = argument_comparisons(
        [
            (
                "main.tex",
                r"""\begin{abstract}
We measured how persistent summer drought altered ground temperatures on shaded hillsides.
A stream receded by $+3.40$ metres, compared with $−1.24$ in the other catchment.
\end{abstract}""",
            ),
            (
                "opening.tex",
                r"""\section{Question}
Can losses in runoff be inferred from shifts in the channel?

The two observed changes, 3.4 and -1.24, support this reading.""",
            ),
            ("conclusion.tex", "On shaded hillsides, summer drought altered ground temperatures."),
        ]
    )["shared_results"]
    pair = next(p for p in pairs if p["shared_values"])
    assert pair["shared_values"] == ["-1.24", "3.4"]
    a, b = pair["passages"]
    assert (a["role"], b["role"], b["line"]) == ("abstract", "opening", 4)
    assert "+3.40" in a["excerpt"] and "-1.24" in b["excerpt"]
    repeated = next(p for p in pairs if not p["shared_values"])
    assert [p["role"] for p in repeated["passages"]] == ["abstract", "closing"]


def test_check_claims_against_design_and_component_changes_without_a_verdict():
    source = r"""\section{Introduction}
The only positive contrast was +8.3 points. It was entirely due to one group (+6.2 points).

\section{Methods}
No student appears in more than one school.

\section{Results}
Annual revenue rose by 20.3 units.

The first group gained 2.1 and the other lost 6.2, a difference of 8.3 points.

Tutoring caused identical improvements at both schools (means 57.3 and 57.4).

\section{Limitations}
No measurements before tutoring were available for either group.
"""
    questions = {
        r["question"]: r["passages"]
        for r in argument_comparisons([("frozen", source)])["inference_checks"]
    }
    claim, context = questions["effect_or_equivalence"]
    assert "Tutoring caused" in claim["excerpt"]
    assert "before tutoring" in context["excerpt"]
    for name in ("part_and_whole", "extent_and_exceptions", "estimate_and_uncertainty"):
        claim, context = questions[name]
        assert claim["line"] == 2 and "only positive" in claim["excerpt"]
        assert "2.1" in context["excerpt"] and "6.2" in context["excerpt"]


def test_chinese_claims_have_their_own_locations_in_the_selected_prose():
    source = r"""\begin{abstract}
我们的结果显示，阳坡年蒸发量上升了12.3毫米，阴坡下降了2.1毫米。
\end{abstract}
\section{引言}
年蒸发量的两个变化值分别为12.30毫米和2.10毫米。
\section{结果}
两个地区的雪线海拔接近，因此取样干预造成了相同程度的影响。
\section{限制}
干预之前的雪线海拔没有测量记录。
"""
    notes = argument_comparisons([("稿件.tex", source)])
    assert notes["shared_results"][0]["shared_values"] == ["12.3", "2.1"]
    claim, limit = notes["inference_checks"][0]["passages"]
    assert claim["line"] == 7 and limit["line"] == 9


def test_large_method_grid_and_one_shared_parameter_do_not_make_a_result_series():
    source = "\\begin{abstract}We used 2.5 grams in this trial.\\end{abstract}\n"
    source += "\\section{Introduction}The amount was 2.5 grams in each sample.\n"
    source += "\\section{Methods}" + "The matrix was prepared at 2.5 and 5.0 grams.\n\n" * 2000
    assert argument_comparisons([("main.tex", source)])["shared_results"] == []
