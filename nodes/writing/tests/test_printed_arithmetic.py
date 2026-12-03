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
