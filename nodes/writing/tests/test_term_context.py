from nodes.writing.term_context import definition_passages


def test_show_both_the_label_and_the_actual_method_instead_of_deciding_the_order():
    summary = "We compare filtration before drying (FD) with drying before filtration (DF)."
    method = (r"\paragraph{FD (filter then dry).} We dried the sample before filtering it."
              "\n\n" r"\paragraph{DF (dry then filter).} We filtered the sample before drying it.")
    terms = definition_passages([("abstract.tex", summary), ("method.tex", method)])
    assert [item["label"] for item in terms] == ["FD", "DF"]
    for item in terms:
        assert set(item) == {"label", "passages"}
        intro, procedure = item["passages"]
        assert summary[intro["offset"]:][:2] == item["label"]
        assert method[procedure["offset"]:][:2] == item["label"]
        assert procedure["source"] == "method.tex"
        assert "before" in procedure["excerpt"]


def test_localized_prose_limited_index_and_single_mentions():
    assert definition_passages([("one", "Only this measurement (XY) is defined.")]) == []
    text = "先冷却后加热（CH）与先加热后冷却（HC）。\n\n" + r"\section{CH（冷却后加热）}样本先加热，随后冷却。"
    pair, = definition_passages([("single.tex", text)])
    assert pair["label"] == "CH"
    assert all("CH" in p["excerpt"] for p in pair["passages"])
    labels = [f"A{i}" for i in range(100)]
    many = [(name, " ".join(f"({s})" for s in labels) + name) for name in ("a", "b")]
    assert len(definition_passages(many)) <= 4
