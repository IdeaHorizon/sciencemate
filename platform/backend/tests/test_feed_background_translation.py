from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.user import User
from app.schemas.feed import FeedCard, FeedItemOut, FeedTodayOut
from app.services.feed import translation


def test_translation_readiness_requires_existing_source_fields():
    item = FeedItemOut(id="one", kind="paper", title="Particle settling", summary="Fluid simulation.")
    assert not translation.translation_ready(item)
    item.title_zh = "颗粒沉降"
    assert not translation.translation_ready(item)
    item.abstract_zh = "流体模拟。"
    assert translation.translation_ready(item)
    item.summary = None
    item.abstract_zh = None
    assert translation.translation_ready(item)


@pytest.mark.asyncio
async def test_worker_translates_beyond_first_page_and_cooldown_does_not_block_others(db_session, monkeypatch):
    from app.api.v1 import feed, literature
    user = User(email="background-translation@test.local", display_name="Test", hashed_password="x", is_active=True)
    db_session.add(user)
    await db_session.commit()
    class Session:
        async def __aenter__(self): return db_session
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(translation, "get_session_factory", lambda: Session)
    monkeypatch.setattr(translation, "select_effective_backend", AsyncMock(return_value=object()))
    monkeypatch.setattr(translation, "resolved_api_key", lambda backend: "test-credential")
    cards = [FeedCard(item=FeedItemOut(id=str(i), kind="paper", title=f"Study {i}",
                                      title_zh="已缓存" if i < 21 else None),
                      recommendation_sources=["domain"]) for i in range(30)]
    view = AsyncMock(return_value=FeedTodayOut(feed=cards))
    monkeypatch.setattr(feed, "preparing_translation_pool", AsyncMock(return_value=FeedTodayOut()))
    monkeypatch.setattr(feed, "feed_today", view)
    translate = AsyncMock(return_value=SimpleNamespace(status="failed", diagnostics={}))
    monkeypatch.setattr(literature, "translate_literature_page", translate)
    monkeypatch.setattr(translation.settings, "feed_translation_concurrency", 1)
    worker = translation.FeedTranslationWorker()
    assert await worker.run_once() == 3
    assert translate.call_args.kwargs["background"] is True
    assert [p.key for p in translate.call_args.args[0].papers] == ["21", "22", "23"]
    assert view.call_args.kwargs["limit"] > 30
    assert await worker.run_once() == 3
    assert [p.key for p in translate.call_args.args[0].papers] == ["24", "25", "26"]


@pytest.mark.asyncio
async def test_worker_translates_with_a_self_hosted_endpoint_that_needs_no_key(db_session, monkeypatch):
    """自建端点（填了 base_url）不鉴权：以前 worker 见没有 key 就跳过这个人，推荐池永远等不到译文。"""
    from app.api.v1 import feed, literature
    user = User(email="keyless-translation@test.local", display_name="Test", hashed_password="x", is_active=True)
    db_session.add(user)
    await db_session.commit()
    class Session:
        async def __aenter__(self): return db_session
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(translation, "get_session_factory", lambda: Session)
    keyless = SimpleNamespace(base_url="http://127.0.0.1:18495/v1")
    monkeypatch.setattr(translation, "select_effective_backend", AsyncMock(return_value=keyless))
    monkeypatch.setattr(translation, "resolved_api_key", lambda backend: None)
    cards = [FeedCard(item=FeedItemOut(id="keyless-1", kind="paper", title="Particle settling"),
                      recommendation_sources=["domain"])]
    monkeypatch.setattr(feed, "preparing_translation_pool", AsyncMock(return_value=FeedTodayOut()))
    monkeypatch.setattr(feed, "feed_today", AsyncMock(return_value=FeedTodayOut(feed=cards)))
    translate = AsyncMock(return_value=SimpleNamespace(status="ok", diagnostics={}))
    monkeypatch.setattr(literature, "translate_literature_page", translate)
    assert await translation.FeedTranslationWorker().run_once() == 1
    assert [p.key for p in translate.call_args.args[0].papers] == ["keyless-1"]


@pytest.mark.asyncio
async def test_opt_out_excludes_project_only_cards_from_both_translation_pools(db_session, monkeypatch):
    from app.api.v1 import feed, literature

    user = User(email="scope@test.local", display_name="Test", hashed_password="x", is_active=True,
                preferences={"feed": {"auto_curation": False}})
    db_session.add(user)
    await db_session.commit()
    cards = [FeedCard(item=FeedItemOut(id=str(i), kind="paper", title=f"Study {i}"),
                      recommendation_sources=sources)
             for i, sources in enumerate((["project"], ["project", "journal"], ["project"]))]
    monkeypatch.setattr(translation, "select_effective_backend", AsyncMock(return_value=object()))
    monkeypatch.setattr(translation, "resolved_api_key", lambda _: "test")
    monkeypatch.setattr(feed, "feed_today", AsyncMock(return_value=FeedTodayOut(feed=cards[:2])))
    monkeypatch.setattr(feed, "preparing_translation_pool",
                        AsyncMock(return_value=FeedTodayOut(feed=cards[2:])))
    translate = AsyncMock(return_value=SimpleNamespace(status="ok", diagnostics={}))
    monkeypatch.setattr(literature, "translate_literature_page", translate)
    assert await translation.FeedTranslationWorker().run_once() == 1
    assert [p.key for p in translate.call_args.args[0].papers] == ["1"]


@pytest.fixture
def translation_views(monkeypatch):
    from app.api.v1 import feed, literature

    backend = AsyncMock(return_value=object())
    monkeypatch.setattr(translation, "select_effective_backend", backend)
    monkeypatch.setattr(translation, "resolved_api_key", lambda _: "test")
    view = AsyncMock(return_value=FeedTodayOut())
    preparing = AsyncMock(return_value=FeedTodayOut())
    monkeypatch.setattr(feed, "feed_today", view)
    monkeypatch.setattr(feed, "preparing_translation_pool", preparing)
    submit = AsyncMock(return_value=SimpleNamespace(status="failed", diagnostics={}))
    monkeypatch.setattr(literature, "translate_literature_page", submit)
    # Do not advance the asyncio loop's monotonic clock.
    clock = SimpleNamespace(now=10.0, monotonic=lambda: clock.now)
    monkeypatch.setattr(translation, "time", clock)
    return SimpleNamespace(
        view=view, preparing=preparing, submit=submit, clock=clock, backend=backend
    )


@pytest.mark.asyncio
async def test_exhausted_queues_ignore_expired_view_cache_but_notice_edits_and_sweep(
    db_session, translation_views
):
    from app.models.feed import FeedItem

    v = translation_views
    user = User(email="quiet@test.local", display_name="Test", hashed_password="x", is_active=True)
    item = FeedItem(
        canonical_key="test:one", title="Study", kind="paper", extra={}, domains=[], authors=[]
    )
    db_session.add_all([user, item])
    await db_session.commit()
    worker = translation.FeedTranslationWorker()
    assert await worker.run_once() == 0
    for _ in range(5):
        v.clock.now += 40
        assert await worker.run_once() == 0
    assert v.view.await_count == v.preparing.await_count == v.backend.await_count == 1
    item.summary = "not committed"
    await db_session.flush()
    await db_session.rollback()
    assert await worker.run_once() == 0
    assert v.view.await_count == 1
    await db_session.refresh(item)
    item.summary = "new abstract"
    await db_session.commit()
    assert await worker.run_once() == 0
    assert v.view.await_count == 2
    item.summary = "new abstract"
    await db_session.commit()
    assert await worker.run_once() == 0
    assert v.view.await_count == 2
    v.clock.now += worker.RECONCILE_SECONDS
    assert await worker.run_once() == 0
    assert v.view.await_count == v.preparing.await_count == 3
    v.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_item_in_both_pools_retries_once_after_cooldown(
    db_session, monkeypatch, translation_views
):
    v = translation_views
    monkeypatch.setattr(translation.settings, "feed_translation_concurrency", 4)
    db_session.add(
        User(email="retry@test.local", display_name="Test", hashed_password="x", is_active=True)
    )
    await db_session.commit()
    card = FeedCard(
        item=FeedItemOut(id="ab", kind="paper", title="Study"), recommendation_sources=["domain"]
    )
    v.view.return_value = v.preparing.return_value = FeedTodayOut(feed=[card])
    worker = translation.FeedTranslationWorker()
    assert await worker.run_once() == 1
    assert await worker.run_once() == 0
    v.clock.now += worker.RETRY_SECONDS - 1
    assert await worker.run_once() == 0
    assert v.view.await_count == 2
    v.clock.now += 1
    assert await worker.run_once() == 1
    assert v.submit.await_count == 2


@pytest.mark.asyncio
async def test_change_during_build_and_external_profile_edits_do_not_get_lost(
    db_session, monkeypatch, translation_views
):
    from app.services.feed import pool_cache, project_context

    v = translation_views
    db_session.add(
        User(email="race@test.local", display_name="Test", hashed_password="x", is_active=True)
    )
    await db_session.commit()
    worker = translation.FeedTranslationWorker()
    monkeypatch.setattr(project_context, "remote_revision", lambda _: "v1")

    async def during_build(*args, **kwargs):
        pool_cache.clear()
        return FeedTodayOut()

    v.view.side_effect = during_build
    assert await worker.run_once() == 0
    v.view.side_effect = None
    assert await worker.run_once() == 0
    assert await worker.run_once() == 0
    assert v.view.await_count == 2
    monkeypatch.setattr(project_context, "remote_revision", lambda _: "v2")
    assert await worker.run_once() == 0
    assert v.view.await_count == 3


@pytest.mark.asyncio
async def test_unconfigured_backend_cannot_consume_a_revision(db_session, translation_views):
    v = translation_views
    db_session.add(
        User(email="config@test.local", display_name="Test", hashed_password="x", is_active=True)
    )
    await db_session.commit()
    worker = translation.FeedTranslationWorker()
    v.backend.return_value = None
    assert await worker.run_once() == 0
    v.view.assert_not_awaited()
    v.backend.return_value = object()
    v.view.side_effect = RuntimeError("transient error")
    with pytest.raises(RuntimeError, match="transient error"):
        await worker.run_once()
    v.view.side_effect = None
    assert await worker.run_once() == 0
    assert v.view.await_count == 2
