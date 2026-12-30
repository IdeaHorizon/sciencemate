"""Exercise the HTTP boundary, including real routing validation and receipt ownership."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.execution import Command
from app.services import research_routing as routing
from app.services.project_repository import get_project_repository
from tests.test_research_routing import project_chat as project_chat
from tests.test_research_routing import runtime_client as runtime_client
from tests.test_upload_admission import materials, upload

ASK = {"action": "clarify", "text": "是哪一项？"}
MORE = {"action": "clarify", "text": "时距呢？", "answers_clarification": True}
NEW = {"action": "create", "title": "Q71", "answers_clarification": True}
NAME = "station.csv"


def scripted(monkeypatch, *steps):
    """Stub only the inference boundary. Keep the alias, permission and source checks."""
    replies = iter(steps)
    seen = []
    choose = routing.choose

    async def non_demo(_, brief):
        return await choose(SimpleNamespace(provider="offline"), brief)

    async def infer(_, brief):
        seen.append(brief)
        step = next(replies)
        result = step(brief) if callable(step) else step
        return routing.Choice.model_validate(result), 7

    monkeypatch.setattr(routing, "choose", non_demo)
    monkeypatch.setattr(routing, "_infer", infer)
    return seen


async def command(runtime_client, sid, key):
    async with runtime_client[1]() as db:
        return (
            await db.scalars(
                select(Command).where(
                    Command.session_id == sid, Command.idempotency_key == f"input:{sid}:{key}"
                )
            )
        ).one()


def offline(_):
    raise ConnectionResetError("private transport failure")


@pytest.fixture
def exhausted(monkeypatch):
    """Exercise terminal recovery after all deferred attempts are spent."""
    monkeypatch.setattr(routing.recovery, "DELAYS", ())


async def test_retry_selection_keeps_attachments_and_creates_once(
    project_chat, runtime_client, monkeypatch
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    seen = scripted(monkeypatch, offline, {"action": "create", "title": "Q72"})
    uid = await upload(project_chat, sid, b"new")
    for _ in range(2):
        await send(sid, "独立新建 Q72，只使用新附件", "create", upload_ids=[uid])
    first, repeat = seen
    assert first == repeat and repeat["attachments"] == [NAME]
    payload = (await command(runtime_client, sid, "create")).payload
    assert payload["routeRetries"] == ["selection"]
    assert payload["researchSelection"]["uploads"] == [uid]
    repo = get_project_repository()
    assert (repo.session_path(pid, sid) / "sources" / NAME).read_bytes() == b"new"
    assert len(repo.workspace_catalogue(pid).read()["workspaces"]) == 1


async def test_evidence_retry_uses_same_bytes_and_never_reselects(
    project_chat, runtime_client, monkeypatch
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    repo = get_project_repository()
    primary = (await new(researchWorkspaceId="primary"))["id"]
    file = repo.session_path(pid, primary) / "notes/protocol.md"
    file.write_text("seed=173")

    def lost(_):
        file.write_text("newer version")
        raise TimeoutError()

    def read(brief):
        return {
            "action": "read",
            "references": [
                {"workspace_id": brief["candidates"][0]["id"], "name": "notes/protocol.md"}
            ],
        }

    seen = scripted(monkeypatch, read, lost, {"action": "reply", "text": "seed=173"})
    await send(sid, "只查 notes/protocol.md，告诉我种子，不要切换", "read")
    request, first, retry = seen
    assert request["current"] is None
    assert first == retry and retry["excerpts"][0]["content"] == "seed=173"
    cmd = await command(runtime_client, sid, "read")
    assert cmd.payload["routeRetries"] == ["evidence"]
    assert cmd.payload["routeTokens"] == 14
    assert cmd.kind == "turn.closed" and cmd.result["status"] == "completed"
    assert sid not in repo.workspace_catalogue(pid).read()["sessions"]


async def test_outage_is_not_a_clarification_and_never_consumes_new_files(
    project_chat, runtime_client, monkeypatch, exhausted
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    uid = await upload(project_chat, sid)
    seen = scripted(monkeypatch, offline, offline, {"action": "reply", "text": "hi"})
    result = await send(sid, "带附件另建 Q72", "outage", upload_ids=[uid])
    assert "private transport" not in result.text
    cmd = await command(runtime_client, sid, "outage")
    assert cmd.kind == "turn.closed" and cmd.result["status"] == "incomplete"
    assert cmd.payload["routeFailureStage"] == "selection"
    assert cmd.payload["routeRetries"] == ["selection"]
    assert "researchDecision" not in cmd.payload and "researchSelection" not in cmd.payload
    assert (await materials(project_chat, sid))[0]["retryOf"] == "outage"
    await send(sid, "其他话题", "next")
    assert len(seen) == 3 and seen[-1]["pending_request"] is None
    assert not seen[-1]["attachments"]
    assert sid not in get_project_repository().workspace_catalogue(pid).read()["sessions"]


@pytest.mark.parametrize("followup", ["重试", "继续"])
async def test_failed_switch_never_runs_a_short_followup_in_the_old_study(
    project_chat, runtime_client, monkeypatch, followup, exhausted
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    repo = get_project_repository()

    def choose_q71(brief):
        target = next(row for row in brief["candidates"] if row["title"] == "Q71")
        return {"action": "use", "workspace_id": target["id"]}

    seen = scripted(
        monkeypatch,
        {"action": "create", "title": "Q71"},
        {"action": "create", "title": "Q72"},
        offline,
        offline,
        choose_q71,
    )
    await send(sid, "新建 Q71", "first")
    first = repo.session_path(pid, sid)
    await send(sid, "另建 Q72", "second")
    second = repo.session_path(pid, sid)
    text = "回到 Q71，仅增加 RMSE 对照，不要修改 Q72"
    await send(sid, text, "switch")
    assert first != second == repo.session_path(pid, sid)
    await send(sid, followup, "again")
    cmd = await command(runtime_client, sid, "again")
    if followup == "重试":
        assert len(seen) == 5 and seen[-1]["message"] == text
        assert cmd.kind == "run.start" and cmd.payload["message"] == text
        assert repo.session_path(pid, sid) == first
    else:
        assert len(seen) == 4 and cmd.kind == "turn.closed"
        assert repo.session_path(pid, sid) == second


@pytest.mark.parametrize("select_again", [False, True])
async def test_retry_requires_the_same_upload_receipts(
    project_chat, runtime_client, monkeypatch, select_again, exhausted
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    uid = await upload(project_chat, sid, b"original")
    seen = scripted(monkeypatch, offline, offline, {"action": "create", "title": "Q73"})
    original = "只用这次上传的文件独立新建 Q73"
    await send(sid, original, "first", upload_ids=[uid])
    await send(sid, "重试", "retry", upload_ids=[], retry_of="first" if select_again else None)
    repo = get_project_repository()
    cmd = await command(runtime_client, sid, "retry")
    if select_again:
        assert seen[-1]["message"] == original and seen[-1]["attachments"] == [NAME]
        assert cmd.payload["researchSelection"]["uploads"] == [uid]
        assert (repo.session_path(pid, sid) / "sources" / NAME).read_bytes() == b"original"
    else:
        assert len(seen) == 2 and cmd.kind == "turn.closed"
        assert sid not in repo.workspace_catalogue(pid).read()["sessions"]


async def test_no_extra_attempt_when_claim_budget_is_spent(
    project_chat, runtime_client, monkeypatch, exhausted
):
    *_, new, send = project_chat
    sid = (await new())["id"]
    monkeypatch.setattr(routing, "_CLAIM_SECONDS", routing._COMMIT_SECONDS + 0.8)
    seen = scripted(monkeypatch, offline)
    await send(sid, "新建独立研究", "budget")
    cmd = await command(runtime_client, sid, "budget")
    assert len(seen) == 1 and "routeRetries" not in cmd.payload
    assert cmd.kind == "turn.closed" and cmd.result["status"] == "incomplete"


async def test_automatic_retry_stops_on_withdrawal(project_chat, runtime_client, monkeypatch):
    import asyncio

    client, headers, url, pid, new, send = project_chat
    sid = (await new())["id"]
    entered = asyncio.Event()

    def lost(request):
        entered.set()
        offline(request)

    seen = scripted(monkeypatch, lost, {"action": "create", "title": "wrong"})
    pending = asyncio.create_task(send(sid, "独立新建", "withdraw"))
    await asyncio.wait_for(entered.wait(), 10)
    cmd = await command(runtime_client, sid, "withdraw")
    result = await client.delete(f"{url}/{sid}/queued-inputs/{cmd.id}", headers=headers)
    assert result.is_success
    await asyncio.wait_for(pending, 10)
    assert len(seen) == 1
    assert sid not in get_project_repository().workspace_catalogue(pid).read()["sessions"]


async def test_three_clarifications_preserve_first_turn_and_each_receipt(
    project_chat, runtime_client, monkeypatch
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    seen = scripted(monkeypatch, ASK, MORE, dict(MORE, text="使用什么主指标？"), NEW)
    first = await upload(project_chat, sid)
    original = "新建独立研究，只用随附数据，绝不沿用旧结果。"
    await send(sid, original, "one", upload_ids=[first])
    extra = await upload(project_chat, sid, b"seed=713", "protocol.txt")
    await send(sid, "北岸一站，补充协议。", "two", upload_ids=[extra])
    await send(sid, "24 小时。", "three", upload_ids=[])
    repo = get_project_repository()
    assert sid not in repo.workspace_catalogue(pid).read()["sessions"]
    await send(sid, "主指标 MAE。", "four", upload_ids=[])
    assert seen[1]["attachments"] == ["protocol.txt"]
    assert seen[1]["pending_attachments"] == [NAME]
    assert seen[3]["attachments"] == []
    assert seen[3]["pending_attachments"] == [NAME, "protocol.txt"]
    assert seen[3]["pending_request"] == original + "\n\n北岸一站，补充协议。\n\n24 小时。"
    final = await command(runtime_client, sid, "four")
    assert final.payload["message"] == seen[3]["pending_request"] + "\n\n主指标 MAE。"
    assert final.payload["researchSelection"]["uploads"] == [first, extra]
    folder = repo.session_path(pid, sid) / "sources"
    assert (folder / NAME).read_bytes() == b"one"
    assert (folder / "protocol.txt").read_bytes() == b"seed=713"
    assert await materials(project_chat, sid) == []


async def test_unrelated_turn_owns_only_its_new_namesake(project_chat, runtime_client, monkeypatch):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    seen = scripted(
        monkeypatch,
        ASK,
        MORE,
        {"action": "create", "title": "Q27", "answers_clarification": False},
        {"action": "reply", "text": "收到"},
    )
    old = await upload(project_chat, sid)
    await send(sid, "继续原来的研究", "one", upload_ids=[old])
    await send(sid, "北岸一站", "two")
    fresh = await upload(project_chat, sid, b"new-station")
    text = "取消前一项。新开 Q27，只用这次的 station.csv。"
    await send(sid, text, "three", upload_ids=[fresh])
    assert seen[2]["attachments"] == seen[2]["pending_attachments"] == [NAME]
    current = await command(runtime_client, sid, "three")
    assert current.payload["message"] == text
    assert current.payload["researchSelection"]["uploads"] == [fresh]
    repo = get_project_repository()
    assert (repo.session_path(pid, sid) / "sources" / NAME).read_bytes() == b"new-station"
    await send(sid, "说说天气", "four")
    assert seen[3]["pending_request"] is None and not seen[3]["attachments"]
    assert (await send(sid, "抢占附件", "five", upload_ids=[old])).status_code == 409


@pytest.mark.parametrize(
    "answer,followup,version",
    [
        ("只用本次新上传的版本。", None, b"v2"),
        ("只用旧版本。", None, b"v1"),
        ("24 小时。", "只用新的。", b"v2"),
        ("不要替换，先保留两个版本。", "只用旧的。", b"v1"),
    ],
)
async def test_clarification_replacing_a_receipt_requires_positive_instruction(
    project_chat, runtime_client, monkeypatch, answer, followup, version
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    scripted(monkeypatch, ASK, NEW, NEW)
    old = await upload(project_chat, sid, b"v1")
    await send(sid, "新开一项研究，附上原始数据", "first", upload_ids=[old])
    fresh = await upload(project_chat, sid, b"v2")
    await send(sid, answer, "second", upload_ids=[fresh])
    cmd = await command(runtime_client, sid, "second")
    repo = get_project_repository()
    if followup:
        assert cmd.result["status"] == "completed"
        assert cmd.payload["researchDecision"]["action"] == "clarify"
        assert not cmd.payload.get("routeFailure")
        assert set(cmd.payload["clarificationUploads"]) == {old, fresh}
        assert sid not in repo.workspace_catalogue(pid).read()["sessions"]
        assert len(await materials(project_chat, sid)) == 2
        await send(sid, followup, "third", upload_ids=[])
        cmd = await command(runtime_client, sid, "third")
    selected = old if version == b"v1" else fresh
    assert cmd.payload["researchSelection"]["uploads"] == [selected]
    assert (repo.session_path(pid, sid) / "sources" / NAME).read_bytes() == version
    (unused,) = await materials(project_chat, sid)
    assert unused.get("uploadId") == (fresh if selected == old else old)
    assert "retryOf" not in unused


async def test_failed_clarification_answer_retries_whole_batch_without_old_text(
    project_chat, runtime_client, monkeypatch
):
    *_, pid, new, send = project_chat
    sid = (await new())["id"]
    seen = scripted(
        monkeypatch,
        ASK,
        dict(NEW, attachment_names={"absent.csv": "x.csv"}),
        {"action": "create", "title": "Q27"},
    )
    old = await upload(project_chat, sid)
    await send(sid, "新建旧任务", "one", upload_ids=[old])
    extra = await upload(project_chat, sid, b"note", "note.md")
    await send(sid, "北岸一站", "two", upload_ids=[extra])
    failed = await command(runtime_client, sid, "two")
    assert failed.payload["routeFailure"] == "UNKNOWN_ATTACHMENT"
    assert [row["retryOf"] for row in await materials(project_chat, sid)] == ["two", "two"]
    assert (await send(sid, "无效重试", "bad", retry_of="one")).status_code == 409
    text = "用暂存原件，独立建立 Q27"
    await send(sid, text, "three", retry_of="two", upload_ids=[])
    cmd = await command(runtime_client, sid, "three")
    assert cmd.payload["message"] == text and not seen[2]["pending_request"]
    assert set(cmd.payload["researchSelection"]["uploads"]) == {old, extra}
    folder = get_project_repository().session_path(pid, sid) / "sources"
    assert (folder / NAME).read_bytes() == b"one"
    assert (folder / "note.md").read_bytes() == b"note"


async def test_read_other_study_then_copy_exact_input_under_alias(
    project_chat, runtime_client, monkeypatch
):
    *_, pid, new, send = project_chat
    a, b = [(await new())["id"] for _ in range(2)]

    def source(brief):
        return next(row["id"] for row in brief["candidates"] if row["title"] == "Q71")

    def read(brief):
        return {
            "action": "read",
            "references": [
                {"workspace_id": source(brief), "name": "notes/protocol.md"},
            ],
        }

    def transfer(brief):
        return {
            "action": "use",
            "workspace_id": brief["current"],
            "materials": [
                {"workspace_id": source(brief), "name": NAME, "as_name": "from-q71.csv"},
            ],
        }

    seen = scripted(
        monkeypatch,
        {"action": "create", "title": "Q71"},
        {"action": "create", "title": "Q27"},
        read,
        {"action": "reply", "text": "seed=713"},
        transfer,
        transfer,
    )
    one = await upload(project_chat, a, b"station one")
    two = await upload(project_chat, a, b"unused data", "unused.csv")
    await send(a, "独立研究 Q71", "a", upload_ids=[one, two])
    second = await upload(project_chat, b, b"station two")
    await send(b, "独立研究 Q27", "b", upload_ids=[second])
    repo = get_project_repository()
    src, dst = (repo.session_path(pid, sid) for sid in (a, b))
    assert src != dst
    note = src / "notes/protocol.md"
    note.write_text("seed=713")
    before = repo.workspace_catalogue(pid).read()["sessions"][b]["workspace_id"]
    answer = await send(b, "只读 Q71 的 notes/protocol.md，核对种子", "read")
    assert "seed=713" in answer.text
    assert len(seen[3]["excerpts"]) == 1 and seen[3]["excerpts"][0]["content"] == "seed=713"
    assert repo.session_path(pid, b) == dst and not (dst / "notes/protocol.md").exists()
    denied = await send(b, "禁止复制 Q71 的 station.csv 到 from-q71.csv", "denied")
    assert '"incomplete"' in denied.text
    assert not (dst / "sources/from-q71.csv").exists()
    await send(b, "把 Q71 的 station.csv 复制到当前研究，另存为 from-q71.csv", "copy")
    copied = await command(runtime_client, b, "copy")
    assert copied.payload["researchDecision"]["workspace_id"] == before
    assert repo.session_path(pid, b) == dst and repo.session_path(pid, a) == src
    assert (dst / "sources/from-q71.csv").read_bytes() == b"station one"
    assert (dst / "sources" / NAME).read_bytes() == b"station two"
    assert (src / "sources" / NAME).read_bytes() == b"station one"
    assert not (dst / "sources/unused.csv").exists()
    assert not (dst / "notes/protocol.md").exists()
    assert note.read_text() == "seed=713"


async def test_pending_source_name_does_not_authorize_import_into_unrelated_turn(
    project_chat, runtime_client, monkeypatch
):
    *_, pid, new, send = project_chat
    a, b = [(await new())["id"] for _ in range(2)]

    def stale_import(brief):
        source = next(row["id"] for row in brief["candidates"] if row["title"] == "Q71")
        return {
            "action": "create",
            "title": "Q27",
            "answers_clarification": False,
            "materials": [{"workspace_id": source, "name": NAME}],
        }

    scripted(
        monkeypatch,
        {"action": "create", "title": "Q71"},
        ASK,
        stale_import,
        {"action": "create", "title": "Q27"},
    )
    source = await upload(project_chat, a, b"old station")
    await send(a, "独立研究 Q71", "source", upload_ids=[source])
    await send(b, "复用 Q71 的 station.csv 再做一项研究", "pending", upload_ids=[])
    fresh = await upload(project_chat, b, b"rain", "rain.csv")
    await send(
        b, "取消前一个研究。另开 Q27，仅用这次的 rain.csv。", "unrelated", upload_ids=[fresh]
    )
    blocked = await command(runtime_client, b, "unrelated")
    assert blocked.result["status"] == "incomplete"
    assert blocked.payload["routeFailure"] == "SOURCE_NOT_OFFERED"
    repo = get_project_repository()
    assert b not in repo.workspace_catalogue(pid).read()["sessions"]
    await send(b, "独立开展 Q27", "retry", retry_of="unrelated")
    dest = repo.session_path(pid, b)
    assert not (dest / "sources" / NAME).exists()
    assert (dest / "sources/rain.csv").read_bytes() == b"rain"
