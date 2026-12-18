"""端到端：三个知识接口返回的必须是 harness 库里的真实记录。

单元测试锁的是适配器读得对（`test_ui_reads_the_kb_agents_write.py`）；这里锁的是
**接口真的换过去了** —— 否则适配器写完了、端点还在查空表，两边各自绿。

覆盖前端实际调用的全部三个：`/knowledge/search`、`/memory/entries`、`/kb/concepts`。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.project import Project, ProjectStatus
from app.models.user import User

# DB 侧 project_id 是 UUID 列，harness 侧是目录名 —— 两边必须同值，
# 所以统一用一个合法 UUID。
_PROJECT = "11111111-1111-4111-8111-111111111111"


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records),
                    encoding="utf-8")


@pytest_asyncio.fixture
async def kb_client(db_session, tmp_path, monkeypatch):
    """真 harness 布局 + 打过认证桩的 client。"""
    user = User(id="11111111-1111-4111-8111-444444444444", email="kb@example.com", display_name="KB Tester",
                hashed_password="x")
    db_session.add(user)
    await db_session.flush()
    db_session.add_all([
        Project(id=project_id, owner_id=user.id, name="Research")
        for project_id in (_PROJECT, "22222222-2222-4222-8222-222222222222")
    ])
    await db_session.flush()
    state_root = tmp_path / "harness_runtime"
    home = state_root / "users" / user.id
    _write_jsonl(home / "projects" / _PROJECT / "kb_concepts.jsonl", [
        {"id": "concept_ka", "canonical_name": "KA 模型", "concept_type": "method",
         "description": "二元 Lennard-Jones 混合体系", "aliases": ["Kob-Andersen"],
         "sources": ["doi:10.1000/a", "doi:10.1000/b"], "claim_ids": ["claim_tg"]},
    ])
    _write_jsonl(home / "projects" / _PROJECT / "kb_claims.jsonl", [
        {"id": "claim_tg", "claim_text": "冷却速率降低一个量级，Tg 下降约 2%",
         "claim_type": "empirical", "confidence": 0.8, "status": "supported",
         "concept_ids": ["concept_ka"], "created_at": "2026-08-05T00:00:00Z"},
        {"id": "syn_1", "claim_text": "低温段方法学综述\n三份实验共同支持…",
         "claim_type": "synthesis", "confidence": 0.6,
         "created_at": "2026-08-08T00:00:00Z"},
    ])
    _write_jsonl(home / "projects" / _PROJECT / "kb_proposals.jsonl", [
        {"id": "prop_1", "content": "把 KA 模型升到 org 层", "status": "pending",
         "created_at": "2026-08-09T00:00:00Z"},
        {"id": "prop_done", "content": "已处理的", "status": "accepted",
         "created_at": "2026-08-02T00:00:00Z"},
    ])
    _write_jsonl(home / "projects" / _PROJECT / "memory.jsonl", [
        {"id": "m_old", "content": "早一条", "category": "observation",
         "created_at": "2026-08-01T00:00:00Z"},
        {"id": "m_new", "content": "低温段要用更长弛豫", "category": "pitfall",
         "created_at": "2026-08-09T00:00:00Z"},
        {"id": "m_odd", "content": "分类是新词", "category": "brand_new_category",
         "created_at": "2026-07-01T00:00:00Z"},
    ])
    monkeypatch.setattr(settings, "harness_state_root", str(state_root))

    # 桥是子进程，单测里不起它：把 harness_kb.query 打成直接读同一批 fixture 文件。
    # 端到端「桥真的能答」由 tests/test_kb_bridge_query.py 用真进程验。
    from app.services import harness_kb

    async def _fake_query(_user, project_id, entity, *, context, search="", limit=50, offset=0):
        assert context.project_id == project_id and context.actor_id == user.id
        base = home / "projects" / project_id
        name = {"memory": "memory.jsonl", "proposals": "kb_proposals.jsonl"}.get(
            entity, f"kb_{entity}.jsonl")
        records = []
        for path in (base / name, home / "org" / name):
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
        if entity == "memory":
            records.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        if entity == "proposals":
            records = [r for r in records if r.get("status") == "pending"]
        if search:
            needle = search.lower()
            records = [r for r in records
                       if needle in json.dumps(r, ensure_ascii=False).lower()]
        return records[offset:offset + limit]

    monkeypatch.setattr(harness_kb, "query", _fake_query)

    async def override_get_db():
        yield db_session

    async def override_current_user() -> User:
        return user

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                                base_url="http://kb-test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_knowledge_search_returns_harness_records(kb_client):
    """事故本体：以前这里查的是空表，永远返回 []。"""
    resp = await kb_client.post("/api/v1/knowledge/search",
                                 json={"query": "冷却速率", "project_id": _PROJECT})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body, "搜不到 —— 端点还在读那张没人写的表"
    assert any("Tg 下降" in item["chunk"]["text"] for item in body)


@pytest.mark.asyncio
async def test_knowledge_search_misses_are_empty_not_errors(kb_client):
    resp = await kb_client.post("/api/v1/knowledge/search",
                                 json={"query": "完全不相干", "project_id": _PROJECT})
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_memory_entries_return_harness_memory_newest_first(kb_client):
    resp = await kb_client.get(f"/api/v1/memory/entries?project_id={_PROJECT}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [e["id"] for e in body] == ["m_new", "m_old", "m_odd"]
    assert body[0]["content"] == "低温段要用更长弛豫"


@pytest.mark.asyncio
async def test_memory_category_maps_without_losing_the_original(kb_client):
    """两套分类词表是各自演化出来的 —— 映射不能有损。"""
    body = (await kb_client.get(f"/api/v1/memory/entries?project_id={_PROJECT}")).json()
    by_id = {e["id"]: e for e in body}
    assert by_id["m_new"]["type"] == "judgmental"      # pitfall = 从经验得出的结论
    assert by_id["m_old"]["type"] == "factual"         # observation = 观察到的事实
    # 原值原样留在 source 里，UI 上的分类永远查得回 agent 写的是什么
    assert by_id["m_new"]["source"]["harness_category"] == "pitfall"


@pytest.mark.asyncio
async def test_unknown_category_does_not_become_a_judgement(kb_client):
    """认不出的分类落 factual —— 猜成 judgmental 等于替 agent 下判断。"""
    body = (await kb_client.get(f"/api/v1/memory/entries?project_id={_PROJECT}")).json()
    odd = next(e for e in body if e["id"] == "m_odd")
    assert odd["type"] == "factual"
    assert odd["source"]["harness_category"] == "brand_new_category"


@pytest.mark.asyncio
async def test_concepts_come_from_harness_with_real_counts(kb_client):
    resp = await kb_client.get(f"/api/v1/kb/concepts?project_id={_PROJECT}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body) == 1
    concept = body[0]
    assert concept["canonical_name"] == "KA 模型"
    assert concept["aliases"] == ["Kob-Andersen"]
    # 计数来自真实记录，不是那张空表里的 0
    assert concept["source_count"] == 2
    assert concept["claim_count"] == 1


@pytest.mark.asyncio
async def test_concept_query_filters_on_real_fields(kb_client):
    hit = await kb_client.get(f"/api/v1/kb/concepts?project_id={_PROJECT}&query=Kob-Andersen")
    assert [c["id"] for c in hit.json()] == ["concept_ka"], "别名没被搜到"
    miss = await kb_client.get(f"/api/v1/kb/concepts?project_id={_PROJECT}&query=不存在")
    assert miss.json() == []


@pytest.mark.asyncio
async def test_claims_come_from_harness(kb_client):
    body = (await kb_client.get(f"/api/v1/kb/claims?project_id={_PROJECT}")).json()
    assert [c["id"] for c in body] == ["claim_tg"], "synthesis 不该混进 claim 列表"
    assert body[0]["is_verified"] is True          # status=supported
    assert body[0]["confidence"] == "high"         # 0.8 → 分桶，不是 "0.8"


@pytest.mark.asyncio
async def test_syntheses_are_claims_with_that_type(kb_client):
    """harness 把 synthesis 折进 claims 用 claim_type 区分 —— 不是另一个库。"""
    body = (await kb_client.get(f"/api/v1/kb/syntheses?project_id={_PROJECT}")).json()
    assert [s["id"] for s in body] == ["syn_1"]
    assert body[0]["title"] == "低温段方法学综述"   # 正文首行，不编标题


@pytest.mark.asyncio
async def test_proposals_come_from_the_curator_queue(kb_client):
    body = (await kb_client.get(f"/api/v1/kb/proposals?project_id={_PROJECT}")).json()
    assert [p["id"] for p in body] == ["prop_1"], "默认只看 pending"


@pytest.mark.asyncio
async def test_concept_claims_link_through(kb_client):
    body = (await kb_client.get(
        f"/api/v1/kb/concepts/concept_ka/claims?project_id={_PROJECT}")).json()
    assert [c["id"] for c in body] == ["claim_tg"]


@pytest.mark.asyncio
async def test_fake_write_buttons_are_gone(kb_client):
    """写空表的那几个假按钮已下线。

    保留的是 proposal 的批准/驳回 —— 它们现在走桥调 harness 的 resolve_proposal，
    有真实副作用和 reasoning 审计。其余几个当初写的是没人读的表，删掉而不是
    重新指向 harness：claim 状态在那边由机械权威规则管（update_claim_status 要
    research_state 背书），从这里开侧门等于绕过它们。
    """
    for url in (
        "/api/v1/kb/claims/claim_tg/verify",
        "/api/v1/kb/syntheses/syn_1/review",
        "/api/v1/memory/entries",
    ):
        resp = await kb_client.post(url, json={})
        assert resp.status_code in (404, 405), f"{url} 还活着 → {resp.status_code}"


@pytest.mark.asyncio
async def test_proposal_actions_go_through_the_harness(kb_client, monkeypatch):
    """批准/驳回必须落到 harness 的 resolve_proposal，不是本地翻状态。"""
    from app.services import harness_kb

    seen = {}

    async def _fake_resolve(_user, project_id, proposal_id, *, context, decision, reasoning):
        assert context.capability == "review_decision"
        seen.update(project_id=project_id, proposal_id=proposal_id,
                    decision=decision, reasoning=reasoning)
        return {"proposal_id": proposal_id, "decision": decision}

    monkeypatch.setattr(harness_kb, "resolve_proposal", _fake_resolve)
    resp = await kb_client.post(
        f"/api/v1/kb/proposals/prop_1/approve?project_id={_PROJECT}"
        "&reasoning=确认该概念跨项目复用")
    assert resp.status_code == 200, resp.text
    assert seen["decision"] == "accepted"
    assert seen["proposal_id"] == "prop_1"
    assert len(seen["reasoning"]) >= 5


@pytest.mark.asyncio
async def test_reasoning_is_required_for_a_decision(kb_client):
    """理由是队列可审计的凭据 —— 缺了要当场拒，而不是记一条没来由的决定。"""
    resp = await kb_client.post(
        f"/api/v1/kb/proposals/prop_1/approve?project_id={_PROJECT}&reasoning=x")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_project_without_sediment_is_empty_not_500(kb_client):
    """还没沉淀过的项目：空视图，不是报错。"""
    for url in ("/api/v1/kb/concepts?project_id=22222222-2222-4222-8222-222222222222",
                "/api/v1/memory/entries?project_id=22222222-2222-4222-8222-222222222222"):
        resp = await kb_client.get(url)
        assert resp.status_code == 200, f"{url} → {resp.status_code} {resp.text}"
        assert resp.json() == []

@pytest.mark.asyncio
async def test_denies_unbound_or_inaccessible_project(kb_client, db_session):
    foreign = User(email="other@example.com", display_name="Other", hashed_password="x",
                   institution_id="other")
    db_session.add(foreign)
    await db_session.flush()
    other = Project(owner_id=foreign.id, name="Private")
    db_session.add(other)
    await db_session.flush()
    for route in ("kb/concepts", "kb/claims", "memory/entries", "kb/proposals"):
        assert (await kb_client.get(f"/api/v1/{route}?project_id={other.id}")).status_code == 403
        empty = await kb_client.get(f"/api/v1/{route}")
        assert empty.status_code == 200 and empty.json() == []
        assert (await kb_client.get(f"/api/v1/{route}?session_id=x")).status_code == 422
    for data in ({"query": "x"}, {"query": "  ", "project_id": _PROJECT}):
        empty = await kb_client.post("/api/v1/knowledge/search", json=data)
        assert empty.status_code == 200 and empty.json() == []
    denied = await kb_client.post("/api/v1/knowledge/search", json={
        "query": "x", "project_id": other.id,
    })
    assert denied.status_code == 403
    assert (await kb_client.get(
        f"/api/v1/memory/entries?project_id={_PROJECT}&session_id=unknown")).status_code == 404
    assert (await kb_client.get(
        f"/api/v1/memory/entries?project_id={_PROJECT}&workspace_id=unknown")).status_code == 409


@pytest.mark.asyncio
async def test_archived_project_can_read_cannot_review(kb_client, db_session):
    project = await db_session.get(Project, _PROJECT)
    project.status = ProjectStatus.ARCHIVED
    await db_session.flush()
    assert (await kb_client.get(f"/api/v1/kb/proposals?project_id={_PROJECT}")).status_code == 200
    for action in ("approve", "reject"):
        response = await kb_client.post(
            f"/api/v1/kb/proposals/prop_1/{action}?project_id={_PROJECT}&reasoning=long+enough")
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_personal_reviews_use_real_worker_store_and_compare_approval_digest(
    kb_client, db_session, monkeypatch
):
    import sys
    import time
    from types import SimpleNamespace

    from app.config import data_root
    from app.services.harness_imports import harness_module

    curator = harness_module("core.learning_review")
    actor = "11111111-1111-4111-8111-444444444444"
    home = (data_root("state") / "users" / actor).resolve()
    monkeypatch.setattr(settings, "harness_root", str(Path(__file__).resolve().parents[3]))
    monkeypatch.setattr(settings, "harness_python", sys.executable)
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(home))
    monkeypatch.delenv("HARNESS_FRAMEWORK_USER_ID", raising=False)
    state = SimpleNamespace(
        project_id=_PROJECT, run_id="review", project_worktree=None,
        tenant_id=settings.runtime_tenant_id,
    )
    book = curator.Notebook(state, read_only=True)
    url = f"/api/v1/memory/reviews?project_id={_PROJECT}"
    initial = await kb_client.get(url)
    assert initial.status_code == 200, initial.text
    assert initial.json()["pending"] == [] and not book.path.exists()
    book = curator.Notebook(state)
    for n in [1, 2]:
        obs = curator.observation(book, f"source-{n}", {"interval": n})
        curator.queue(book, [obs])
        lease = curator.lease(book, now=time.time(), daily_tokens=20000)
        curator.close_job(
            book, lease, "proposed",
            {"action": "test", "finding": f"interval={n}", "boundary": "hourly", "check": "grid"},
            now=time.time(),
        )
    page = (await kb_client.get(url)).json()
    assert page["can_review"] and len(page["pending"]) == 2
    first, second = page["pending"]
    assert first["sources"][0]["ref"] == "source-2"
    accept = {"action": "accept", "id": first["id"], "approval_digest": first["approval_digest"]}
    assert (await kb_client.post(url, json={**accept, "actor": "other"})).status_code == 422
    assert (await kb_client.post(url, json={**accept, "approval_digest": "0"*64})).status_code == 409
    assert (await kb_client.post(url, json=accept)).json()["status"] == "accepted"
    assert (await kb_client.post(url, json=accept)).status_code == 409
    decline = {"action": "reject", "id": second["id"], "approval_digest": second["approval_digest"]}
    assert (await kb_client.post(url, json=decline)).json()["status"] == "rejected"
    result = (await kb_client.get(url)).json()
    assert not result["pending"]
    assert [r["status"] for r in result["recent"]] == ["rejected", "accepted"]
    assert result["recent"][1]["suggestion"] == first["suggestion"]
    assert {row["body"]["actor"] for row in book.recent("review_decision")} == {actor}
    assert not book.retrieve("test", {})["records"]
    project = await db_session.get(Project, _PROJECT)
    project.status = ProjectStatus.ARCHIVED
    await db_session.flush()
    assert not (await kb_client.get(url)).json()["can_review"]
    assert (await kb_client.post(url, json=accept)).status_code == 403


@pytest.mark.asyncio
async def test_personal_review_uses_frozen_workspace_ledger_and_fails_on_edited_bytes(
    kb_client, monkeypatch, tmp_path, harness_domain_registry
):
    import sys
    import time

    from app.config import data_root
    from app.services.harness_imports import harness_module
    from app.services.project_repository import get_project_repository, run_in_repository_thread

    curator = harness_module("core.learning_review")
    state_type = harness_module("core.state").State
    ledger = harness_module("core.ledger")
    actor = "11111111-1111-4111-8111-444444444444"
    home = (data_root("state") / "users" / actor).resolve()
    monkeypatch.setattr(settings, "harness_python", sys.executable)
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(home))
    monkeypatch.delenv("HARNESS_FRAMEWORK_USER_ID", raising=False)
    monkeypatch.setenv("HARNESS_LEARNING_REVIEW", "1")
    monkeypatch.setenv("HARNESS_LEARNING_TOKENS_PER_DAY", "0")
    repo = get_project_repository()
    await run_in_repository_thread(
        repo.initialize_project, project_id=_PROJECT, name="Frozen study",
        description=None, research_domain=None, owner_id=actor,
    )
    catalogue = repo.workspace_catalogue(_PROJECT)
    await run_in_repository_thread(catalogue.bind, "first")
    branch = await run_in_repository_thread(catalogue.create, source_id="primary", title="trial")
    root = Path(branch["path"]).resolve()
    state = state_type.new(
        node_type="analysis", base_dir=tmp_path / "runs", project_id=_PROJECT,
        tenant_id=settings.runtime_tenant_id, project_worktree=root,
    )
    book = curator.Notebook(state)
    for n in (1, 2):
        record = ledger.write_record(
            root, artifact_type="analysis_report", name=f"sample-{n}", content=f"interval={n}",
            directory="analysis", produced_by_node_type="analysis",
            produced_by_run_id=state.run_id, frozen=True,
        )
        curator.kick(state, object(), {"artifacts": [record]})
        lease = curator.lease(book, now=time.time(), daily_tokens=20000)
        assert lease["payload"] == [curator.artifact(state, record["id"])]
        curator.close_job(
            book, lease, "proposed",
            {"action": "test", "finding": f"interval={n}", "boundary": "hourly", "check": "grid"},
            now=time.time(),
        )
    url = f"/api/v1/memory/reviews?project_id={_PROJECT}"
    assert (await kb_client.get(url)).json()["pending"] == []
    url += "&workspace_id=" + branch["id"]
    response = await kb_client.get(url)
    assert response.status_code == 200, response.text
    edited, intact = response.json()["pending"]
    assert edited["sources"][0]["kind"] == "ledger"

    async def accept(row):
        return await kb_client.post(url, json={
            "action": "accept", "id": row["id"], "approval_digest": row["approval_digest"],
        })

    before = (root / ledger.LEDGER_RELATIVE).read_bytes()
    result = await accept(intact)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "accepted"
    head = ledger.workspace_store(root).head(edited["sources"][0]["ref"])
    (root / head.path).write_text("changed after review")
    assert (await accept(edited)).status_code == 409
    assert (root / ledger.LEDGER_RELATIVE).read_bytes() == before
    assert [r["id"] for r in curator.pending_changes(book)] == [edited["id"]]
    assert [r["id"] for r in book.recent("review_decision")] == [intact["id"]]
