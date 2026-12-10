"""Literal arithmetic is bounded and diagnostic; it neither invents data nor grants approval."""
from nodes.writing.tools.w_arithmetic import printed_arithmetic_observations


def test_counts_are_not_silently_changed_into_a_percentage_denominator():
    observed = printed_arithmetic_observations(["153/153 = 50.0%", "153/(153+153) = 50.0%"])
    assert len(observed["findings"]) == 1
    assert observed["findings"][0]["page"] == 1
    assert observed["findings"][0]["left_value"] == "1"
    assert observed["findings"][0]["right_value"] == "0.5"
    assert "passed" not in observed


def test_printed_rounding_and_actual_arithmetic_are_distinguished():
    observed = printed_arithmetic_observations([
        "204/306 = 66.7%; 113/178 = 0.6348; 1/3 = 0.3",
        "51/306 = 50%; 2*3 = 5; (2+3)/5 = 1"])
    assert len(observed["findings"]) == 2
    assert all(row["page"] == 2 for row in observed["findings"])


def test_percentages_followed_by_prose_punctuation_are_not_misread_as_raw_numbers():
    observed = printed_arithmetic_observations([
        "204/306 = 66.7%. Within the family, 52/102 = 50.98%.",
        "1/3 = 33%, a whole-percent rounded value.",
        "200        153 / 153 = 50.0%"])
    assert len(observed["findings"]) == 1
    assert observed["findings"][0]["page"] == 3


def test_symbols_count_splits_and_untrusted_code_are_never_executed():
    observed = printed_arithmetic_observations([
        "support:oppose 113:65 = 0.6348; −3/2 = -1.5; x/2 = 1; 1/0 = 5",
        "__import__('os').system('exit') = 0; 2**999999 = 0"])
    assert not observed["findings"]
    assert observed["skipped_candidates"] >= 1

def test_printed_products_keep_every_factor_and_symbolic_tails_remain_unverified():
    findings = printed_arithmetic_observations([
        "Weights: 7 · 2 + 6 = 20 or 6 + 7 ⋅ 2 = 20. Also 5 × 4 = 20 and 8 ÷ 2 = 4.",
        "Evidence for the error: 7 · 2 + 6 = 21.",
        "Unresolved symbolic forms: k · 2 + 6 = 20; 4 + 5 = 1 + x; 2^3 + 1 = 9."])
    assert [(row["page"], row["expression"]) for row in findings["findings"]] == [
        (2, "7 · 2 + 6 = 21.")]


def test_count_pair_share_is_a_question_about_the_denominator_not_a_failed_equation():
    observed = printed_arithmetic_observations([
        "Counts 3:1 = 0.75; the table separately lists 3:1 and 75%.",
        "Ratio 3∶4 = 0.75. Counts 2：3 = 40%.",
        "At 12:30:00; ratio 3:1 = 6:2; symbolic 3:1 = 0.75 * k.",
        "A whole-number quotient 3:1 = 3; odds 7:3 = 2.33."])
    assert not observed["findings"]
    questions = observed["denominator_questions"]
    assert [(q["page"], q["expression"]) for q in questions] == [(1, "3:1 = 0.75"), (2, "2：3 = 40%")]
    assert questions[0]["ratio_first_to_second"] == "3" and questions[0]["share_of_total"] == "0.75"


def test_differing_outcome_counts_reach_the_reader_with_both_locations_and_scope():
    from nodes.writing.tools.w_arithmetic import printed_outcome_count_questions
    pages = [
        "In the held-out cohort, the rule failed\nin 7 of 28 samples.",
        "Seven measures were recorded. In controls, 9 of 28 samples passed.",
        "In the held-out cohort, 5/28 samples failed. The rule also failed in 2 of 8 samples.",
        "For exploratory cells, it does not fail in 25 of 28 samples.",
    ]
    question, = printed_outcome_count_questions(pages)
    assert (question["outcome"], question["total"], question["unit"]) == ("fail", 28, "samples")
    assert [(v["page"], v["count"]) for v in question["passages"]] == [(1, 7), (3, 5)]
    assert "held-out cohort" in question["passages"][0]["text"]
    assert not printed_outcome_count_questions([pages[0], pages[0], pages[1]])


def test_literal_numeric_order_binds_both_operands_units_and_the_printed_page():
    pages = ["Temperatures −3 K ≥ −2 K. A response of 8 ms was lower than 6 ms.",
             "A shift of 0.012 is larger than the whole deviation of 0.014, so the conclusion changes.",
             "Here 6 kg >= 5 kg and 1.5% < 1.9%. The baseline of 4 is greater than 3.",
             "A count of 3 is at least 4. 数值 5 小于 4。"]
    result = printed_arithmetic_observations(pages)
    assert [(r["page"], r["left_value"], r["operator"], r["right_value"], r["left_unit"]) for r in result["order_findings"]] == [
        (1, "-3", ">=", "-2", "K"), (1, "8", "<", "6", "ms"), (2, "0.012", ">", "0.014", ""),
        (4, "3", ">=", "4", ""), (4, "5", "<", "4", "")]
    assert "A shift" in result["order_findings"][2]["context"]
    assert not result["order_questions"] and not result["findings"]


def test_uncommon_scales_rounding_and_nonliteral_expressions_cannot_certify_an_inequality():
    pages = ["0.4 m > 2 cm; 2% > 4; 2q < 1q; 1.2 is greater than 1.24.",
             "A correct conditional: if 2 > 3, stop. Ranges 1–4 < 0 and 9 > 2 * x are not scalar statements.",
             "Thousands: 5 < 1,000. The inverted baseline: 2 is greater than the reciprocal of 6.",
             "The value 2 is not greater than 3; 1 + 7 < 4; 2 kg/m² < 1 kg/m²; 2     >     1."]
    result = printed_arithmetic_observations(pages)
    assert not result["order_findings"]
    assert [(r["page"], r["expression"]) for r in result["order_questions"]] == [
        (1, "0.4 m > 2 cm"), (1, "2% > 4"), (1, "2q < 1q"), (1, "1.2 is greater than 1.24")]


def test_reviewer_receives_current_page_comparison_even_when_the_render_predates_order_checks(tmp_path, monkeypatch):
    import asyncio
    from nodes.writing.tests.test_project_native_review import _bound_author
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tools import w_deliver, w_referee
    from nodes.writing.tools.w_common import paper_dir, write_json
    author = _bound_author(tmp_path)
    render = _rendered(author)
    paper = paper_dir(author)
    (paper / "pages.txt").write_text("First page.\fResponse 4 ms was lower than 3 ms.")
    render.update(w_deliver.capture_render_binding(author, paper / "manuscript.pdf"))
    write_json(author, paper / "render_report.json", render)

    async def observe(state, attempt):
        return state.read_artifact(attempt["subject_artifact_id"])["metadata"], attempt["node_inputs"]["rubric_hint"]
    monkeypatch.setattr(w_referee, "_dispatch_review_attempt", observe)
    metadata, hint = asyncio.run(w_referee._referee_review(author))
    observation, = metadata["render_binding"]["printed_arithmetic"]["order_findings"]
    assert (observation["page"], observation["expression"]) == (2, "4 ms was lower than 3 ms")
    assert "physical PDF pages [2]" in hint
    assert metadata["render_binding"]["pages_sha256"] == render["pages_sha256"]
