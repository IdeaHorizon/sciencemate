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
