"""A paper detail should carry the source abstract through to translation."""

from sqlalchemy import select

from app.models.feed import FeedItem
from app.services.feed.literature_projection import project_literature_catalog
from nodes.literature.tools.literature_catalog import upsert_paper


async def project(db, tmp_path, monkeypatch, abstract):
    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(tmp_path))
    upsert_paper(tmp_path / "papers", {
        "doi": "10.1234/tracer", "title": "Hydrogen isotopes in sediment tracers",
        "source": "crossref", "venue": "Basin Research", "pub_type": "journal-article",
        "pub_date": "2026-02-07", "subscription_requested": True,
        "feed_acquisition_routes": ["journal"], "abstract": abstract,
        "article_dir": str(tmp_path / "papers" / "tracer"),
    })
    await project_literature_catalog(db, limit=1)
    return (await db.execute(select(FeedItem))).scalar_one()


async def test_paper_abstract_reaches_the_final_sentence_on_refresh(db_session, tmp_path, monkeypatch):
    text = "Sediment transported by water. " * 72 + "The last result matters."
    first = await project(db_session, tmp_path, monkeypatch, text[:1200])
    updated = await project(db_session, tmp_path, monkeypatch, text)
    assert first.id == updated.id
    assert updated.summary == text


async def test_scripts_and_comparisons_survive_journal_markup(db_session, tmp_path, monkeypatch):
    item = await project(db_session, tmp_path, monkeypatch, (
        "<jats:p>The <jats:italic>n</jats:italic>\n C \n<jats:sub>29</jats:sub> "
        "<jats:italic>n‐</jats:italic>\n alkane δ\n<jats:sup>2</jats:sup>\n H and "
        "δ<sup>13</sup>C are measured where $a < b$ and $b > 0$.</jats:p>"
    ))
    assert item.summary == "The nC₂₉ n‐alkane δ²H and δ¹³C are measured where $a < b$ and $b > 0$."


async def test_archived_inline_alternatives_keep_one_formula(db_session, tmp_path, monkeypatch):
    raw = (
        "<jats:title>Abstract</jats:title><jats:p>(Ps\n"
        "<jats:inline-formula><jats:alternatives><jats:tex-math>$$^-$$</jats:tex-math>"
        "<mml:math><mml:mo>-</mml:mo></mml:math></jats:alternatives></jats:inline-formula>"
        "\n) near a C<sub>2</sub> molecule.</jats:p>"
    )
    item = await project(db_session, tmp_path, monkeypatch, raw)
    assert item.summary == "(Ps$$^-$$) near a C₂ molecule."


async def test_resubscribing_can_restore_a_shortened_paper_without_replacing_a_full_one(db_session):
    from app.models.feed import FeedSource
    from app.services.feed.collectors import CollectedItem
    from app.services.feed.ingest import ingest_items

    source = FeedSource(kind="arxiv", name="test", config={}, domains=[])
    db_session.add(source)
    await db_session.flush()

    async def collect(summary):
        await ingest_items(db_session, source=source, items=[CollectedItem(
            canonical_key="arxiv:2601.00001", kind="paper", title="Sediment transport",
            url="https://arxiv.org/abs/2601.00001", summary=summary,
        )])
        return (await db_session.scalars(select(FeedItem))).one()

    text = "A complete description of the experiment. " * 40 + "Last sentence."
    short = text[:1200].rsplit(" ", 1)[0] + "…"
    old = await collect(short)
    restored = await collect(text)
    assert restored.id == old.id
    assert restored.summary == text
    assert (await collect(short)).summary == text
    assert (await collect("A different paper. " * 100)).summary == text


async def test_old_card_uses_the_verified_full_abstract_and_its_own_translation(db_session, tmp_path, monkeypatch):
    from app.api.v1.feed import _prepare_feed_items, _to_out
    from nodes.literature.tools.local_index import LocalPaperIndex

    raw = "<jats:title>Abstract</jats:title><jats:p>" + "Sediment in water. " * 90 + "Final result.</jats:p>"
    item = await project(db_session, tmp_path, monkeypatch, raw)
    full = item.summary
    short = ("Abstract " + full)[:1200]
    item.summary = short
    index = LocalPaperIndex(str(tmp_path / "papers" / "literature_catalog.sqlite3"))
    index.save_abstract_translations({short: "旧的半句"})
    card = _to_out(item)
    await _prepare_feed_items([card])
    assert card.summary == full
    assert not card.abstract_zh
    assert item.summary == short  # GET must never dirty an ORM row
    index.save_abstract_translations({full: "新的完整译文。"})
    await _prepare_feed_items([card])
    assert card.abstract_zh == "新的完整译文。"
    assert index.get_abstract_translations([short])[short] == "旧的半句"


async def test_old_card_repair_requires_same_doi_and_exact_legacy_prefix(db_session, tmp_path, monkeypatch):
    from app.api.v1.feed import _prepare_feed_items, _to_out

    text = "A transport experiment. " * 70 + "Final result."
    item = await project(db_session, tmp_path, monkeypatch, text)
    item.summary = text[:1200]
    cards = [_to_out(item).model_copy(deep=True) for _ in range(5)]
    cards[0].extra["doi"] = "10.1234/other"
    cards[1].summary = "X" + text[1:1200]
    cards[2].kind = "news"
    cards[3].extra = {"doi": "10.1234/tracer"}
    cards[4].summary = text[:1199]
    before = [c.summary for c in cards]
    await _prepare_feed_items(cards)
    assert [c.summary for c in cards] == before


async def test_pagination_restores_once_but_picks_up_new_translations(db_session, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from app.api.v1 import feed
    from app.models.user import User
    from app.schemas.feed import FeedCard, FeedTodayOut
    from app.services.feed import literature_projection, pool_cache
    from nodes.literature.tools.local_index import LocalPaperIndex

    text = "A transport experiment. " * 70 + "Final result."
    item = await project(db_session, tmp_path, monkeypatch, text)
    item.summary = text[:1200]
    user = User(email="preview@test.local", display_name="Reader", hashed_password="x", preferences={})
    db_session.add(user)
    await db_session.commit()
    pool_cache.clear()
    card = FeedCard(item=feed._to_out(item), recommendation_sources=["domain"])
    monkeypatch.setattr(feed, "_build_feed_pool", AsyncMock(return_value=FeedTodayOut(feed=[card])))
    restore = Mock(wraps=literature_projection.restore_catalog_text)
    monkeypatch.setattr(literature_projection, "restore_catalog_text", restore)
    first = await feed.recommendation_pool(user, db_session)
    assert first.feed[0].item.summary == text
    index = LocalPaperIndex(str(tmp_path / "papers" / "literature_catalog.sqlite3"))
    index.save_abstract_translations({text: "完整摘要。"})
    again = await feed.recommendation_pool(user, db_session)
    assert again.feed[0].item.abstract_zh == "完整摘要。"
    assert restore.call_count == 1
    assert item.summary == text[:1200]


async def test_refresh_does_not_replace_a_complete_abstract_with_its_preview(db_session, tmp_path, monkeypatch):
    text = "A transport experiment. " * 70 + "Final result."
    await project(db_session, tmp_path, monkeypatch, text)
    updated = await project(db_session, tmp_path, monkeypatch, text[:1200])
    assert updated.summary == text
    corrected = await project(db_session, tmp_path, monkeypatch, "A revised version.")
    assert corrected.summary == "A revised version."


async def test_refresh_ignores_an_unfinished_equation_or_an_editorial_notice(db_session, tmp_path, monkeypatch):
    text = "A transport study for $$1<v<2$$. Final result."
    await project(db_session, tmp_path, monkeypatch, text)
    for broken in ("A transport study for $$1",
                   "The Research Society (RS) connects scientists. Join us in our mission to improve science."):
        assert (await project(db_session, tmp_path, monkeypatch, broken)).summary == text
    assert (await project(db_session, tmp_path, monkeypatch, "Corrected.")).summary == "Corrected."


async def test_refresh_keeps_intact_units_only_when_the_rest_matches(db_session, tmp_path, monkeypatch):
    text = "The wavelength is 0.485 𝜇m at 20 °C."
    await project(db_session, tmp_path, monkeypatch, text)
    for damaged in ("The wavelength is 0.485 ��m at 20 °C.",
                    "The wavelength is 0.485 �m at 20 �C."):
        assert (await project(db_session, tmp_path, monkeypatch, damaged)).summary == text
    revised = "The wavelength is 0.490 ��m at 20 °C."
    assert (await project(db_session, tmp_path, monkeypatch, revised)).summary == revised
    corrected = "The wavelength is 0.490 𝜇m at 20 °C."
    assert (await project(db_session, tmp_path, monkeypatch, corrected)).summary == corrected


async def test_old_paper_title_uses_only_matching_archived_scripts(tmp_path, monkeypatch):
    from app.api.v1.feed import _prepare_feed_items
    from app.schemas.feed import FeedItemOut

    monkeypatch.setenv("HARNESS_LITERATURE_HOME", str(tmp_path))
    key = "10.1234/oxide"
    upsert_paper(tmp_path / "papers", {"doi": key, "source": "crossref",
                 "title": "Electrosprayed FeS-VS<sub>2</sub>/C composites"})
    item = FeedItemOut(id="a", kind="paper", title="Electrosprayed FeS-VS 2 /C composites",
                       extra={"doi": key, "catalog_key": key, "literature_catalog": True})
    other = item.model_copy(update={"title": "Version 2"})
    await _prepare_feed_items([item, other])
    assert item.title == "Electrosprayed FeS-VS₂/C composites"
    assert other.title == "Version 2"


def test_numeric_script_spacing_handles_charges_isotopes_and_compound_names():
    from app.services.feed.paper_abstract import paper_text

    assert paper_text("Cu\n<sup>+</sup>\n Sites in Cu\n<sub>2</sub>\n O") == "Cu⁺ Sites in Cu₂O"
    assert paper_text("<sup>222</sup>\n Rn-Traced SGD") == "²²²Rn-Traced SGD"
    assert paper_text("MoS\n<sub>2</sub>\n Heterojunctions") == "MoS₂ Heterojunctions"
    assert paper_text("LiNi\n<sub>0.5</sub>\n Mn\n<sub>1.5</sub>\n O<sub>4</sub>") == (
        r"LiNi\(_{0.5}\)Mn\(_{1.5}\)O₄"
    )
    assert paper_text("A CO₂ Isotope Study in 2026") == "A CO₂ Isotope Study in 2026"
    assert paper_text("CO₂ Is It Stable?") == "CO₂ Is It Stable?"


async def test_legacy_doi_url_looks_up_its_original_catalog_key(tmp_path):
    import sqlite3
    import json
    from app.schemas.feed import FeedItemOut
    from app.services.feed.literature_projection import restore_catalog_text

    key = "https://doi.org/10.1234/tracer"
    text = "Sediment in water. " * 90 + "Final result."
    item = FeedItemOut(id="url", kind="paper", title="Tracers", summary=text[:1200],
                       extra={"doi": key, "catalog_key": key, "literature_catalog": True})
    db = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE papers(doi TEXT PRIMARY KEY,metadata_json TEXT)")
        conn.execute("INSERT INTO papers VALUES (?,?)", (key, json.dumps({"abstract": text})))
    restore_catalog_text([item], db)
    assert item.summary == text


def test_paper_text_unwraps_a_language_field_and_recovers_only_unambiguous_encoding():
    from app.services.feed.paper_abstract import paper_abstract

    assert paper_abstract("<jats:p>{'en': 'A basin study.'}</jats:p>") == "A basin study."
    assert paper_abstract('{"en":"A study.","fr":"Une étude."}').startswith('{"en"')
    assert paper_abstract("MÃ¡ni (2011â€“2024), ΔT and 水.") == "Máni (2011–2024), ΔT and 水."
    assert paper_abstract("Unknown symbol ��. C &lt; D.") == "Unknown symbol ��. C < D."
    assert paper_abstract("FeS-VS&lt;sub&gt;2&lt;/sub&gt;/C.") == "FeS-VS₂/C."


def test_paper_without_doi_requires_exact_archived_url_title_and_prefix(tmp_path):
    import hashlib
    from app.schemas.feed import FeedItemOut
    from app.services.feed.literature_projection import restore_catalog_text

    url = "https://arxiv.org/abs/2601.12345"
    key = "url:" + hashlib.sha256(url.encode()).hexdigest()[:32]
    text = "A preprint. " * 120 + "Full conclusion."
    upsert_paper(tmp_path, {"url": url, "title": "Preprint", "abstract": text, "source": "arxiv"})
    item = FeedItemOut(id="a", kind="paper", url=url, title="Preprint", summary=text[:1200],
                       extra={"doi": "", "catalog_key": key, "literature_catalog": True})
    others = [item.model_copy(update=change) for change in (
        {"url": url + "v2"}, {"title": "A different paper"}, {"summary": "B" + text[1:1200]},
    )]
    restore_catalog_text([item, *others], tmp_path / "literature_catalog.sqlite3")
    assert item.summary == text
    assert all(len(other.summary) == 1200 for other in others)


def test_standalone_site_descriptions_and_data_statements_are_not_abstracts():
    from app.services.feed.paper_abstract import paper_abstract

    statement = "Data sharing not applicable to this article as no datasets were generated or analyzed during the current study."
    editorial = "Editor-in-Chief’s Note: Authors were invited to submit extended abstracts for this special issue."
    invite = "The Research Society (RS) connects scientists. Join us in our mission to improve science."
    for text in (statement, editorial, invite):
        assert paper_abstract(text) == ""
        assert paper_abstract(text + " In this study we measure river flow.") == text + " In this study we measure river flow."
    assert paper_abstract("The data that support the findings were analyzed by two researchers.")
