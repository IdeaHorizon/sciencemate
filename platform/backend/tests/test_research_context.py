"""Study identity, direction and authorization must survive different consumers."""

import json

import pytest

from app.services import research_context as context
from app.services.project_repository import get_project_repository
from app.services.research_permissions import ScopeError, check_permissions
from app.services.research_routing import Choice
from tests.test_research_routing import project_chat as project_chat
from tests.test_research_routing import runtime_client as runtime_client
from tests.test_research_submission import command, scripted

FILE = "notes/protocol.md"
STUDIES = [{"id": "primary", "title": "Q17 experiment"}, {"id": "alternate", "title": "Q71"}]
GROUP = {"order": ["alternate", "primary"], "last": None}


@pytest.mark.parametrize(
    "question,expected",
    [
        ("第二个的种子呢？", ("primary", False)),
        ("第一项研究呢？", ("alternate", False)),
        ("the latter", ("primary", False)),
        ("the first study", ("alternate", False)),
        ("新建第二项研究", (None, False)),
        ("第三项呢？", (None, True)),
        ("刚才那项研究呢？", (None, True)),
    ],
)
def test_display_order_is_not_catalogue_order(question, expected):
    assert context.resolve_mention(question, GROUP, STUDIES) == expected
    assert context.resolve_mention("前者", GROUP, STUDIES[:1])[1]
    assert context.resolve_mention("第二项呢", GROUP, STUDIES[:1]) == ("primary", False)


@pytest.mark.parametrize(
    "text",
    [
        "切换到 Q71，保持本研究原设定。仅在该研究写入。",
        "Q71 的计划，看看它的进度。",
        "Switch to Q71. Write in that study.",
        "新建研究 Q38，在该研究写入。",
    ],
)
def test_local_subject_takes_priority_over_an_old_lookup(text):
    previous = dict(GROUP, last="primary")
    assert context.resolve_mention(text, previous, STUDIES) == (None, False)
    assert context.resolve_mention("刚才那项的种子呢？", previous, STUDIES) == ("primary", False)
    brief = dict(candidates=STUDIES, current="alternate")
    rows = [dict(workspace_id="primary", name=FILE, sha256="hidden", content="713")]
    choice = Choice(action="use", workspace_id="alternate")
    assert "discussion" not in context.build(brief, choice, rows, previous)


def test_followup_is_not_a_general_grant():
    brief = dict(
        candidates=STUDIES, current=None, resolved_mention="primary", resolved_files=[FILE]
    )
    choice = Choice(action="read", references=[dict(workspace_id="primary", name=FILE)])
    check_permissions(choice, "第二个的种子呢？", brief)
    for question in ("不要读第二个。", "不要再查了，第二个的种子呢？", "第二个真好"):
        with pytest.raises(ScopeError):
            check_permissions(choice, question, brief)
    choice.references[0].name = "notes/other.md"
    with pytest.raises(ScopeError):
        check_permissions(choice, "第二个的种子呢？", brief)


def test_visible_source_grouping_and_literal_data():
    brief = dict(candidates=STUDIES, current=None)
    rows = [
        dict(workspace_id=w, name=f"{n}.md", sha256="hidden", content="sample S1")
        for n, w in enumerate(["primary", "primary", "alternate"])
    ]
    ctx = context.build(brief, Choice(action="read", evidence_task="quote"), rows, {})
    reply = context.attribution(ctx, "sample S1，来源：S1", "zh", "标注来源")
    assert "sample S1，来源：Q17" in reply
    assert "2. Q71" in reply and "3. " not in reply
    assert context.literal_line(ctx, "原样摘录唯一一行", rows) is None
    assert context.literal_line(ctx, "原样摘录唯一一行并核实结论", rows[:1]) is None
    assert context.literal_line(ctx, "原样摘录唯一一行", rows[:1]) == "sample S1"
    assert context.attribution(ctx, "sample S1", "zh", "原样摘录唯一一行") == "sample S1"


def test_rendered_locations_are_derived_from_verified_offsets():
    brief = dict(candidates=STUDIES, current=None)
    rows = [dict(workspace_id="primary", name=FILE, sha256="hidden", content="intro\n713\n173\n")]
    ctx = context.build(brief, Choice(action="read"), rows, {})
    ctx["citations"] = [dict(source="S1", start=6, end=14)]
    answer = context.reference_text("values", ctx["citations"], rows, False)
    assert "notes/protocol.md L2–L3" in context.attribution(ctx, answer, "zh", "标注来源")


def test_worker_receives_verified_text_instead_of_model_proposals():
    rows = [dict(content="Q71:713"), dict(content="Q17:173")]
    spans = [dict(source=f"S{i}", start=4, end=7) for i in (1, 2)]
    assert (
        context.reference_text("link to uncreated file", spans, rows, True) == "S1 · 713\nS2 · 173"
    )
    for invalid in (spans[:1], [*spans, dict(source="S1", start=-1, end=3)]):
        with pytest.raises(ScopeError):
            context.reference_text("fake", invalid, rows, True)


async def test_short_question_resolves_fresh_evidence_and_never_binds(
    project_chat, runtime_client, monkeypatch
):
    _, _, _, pid, new, send = project_chat
    repo = get_project_repository()
    sid = (await new())["id"]
    a, b = (await new())["id"], (await new())["id"]

    def read_pair(brief):
        ids = {r["title"]: r["id"] for r in brief["candidates"]}
        return dict(
            action="read", references=[dict(workspace_id=ids[k], name=FILE) for k in ("Q71", "Q17")]
        )

    def follow(brief):
        assert brief["resolved_mention"] == brief["previous_studies"][1]
        assert brief["resolved_files"] == [FILE]
        return dict(
            action="read", references=[dict(workspace_id=brief["resolved_mention"], name=FILE)]
        )

    seen = scripted(
        monkeypatch,
        dict(action="create", title="Q71"),
        dict(action="create", title="Q17"),
        read_pair,
        dict(action="reply", text="Q17 173, Q71 713"),
        follow,
        dict(action="reply", text="714"),
    )
    for who, code, seed in ((a, "Q71", "713"), (b, "Q17", "173")):
        await send(who, "独立新建 " + code, code)
        (repo.session_path(pid, who) / FILE).write_text(seed)
    await send(sid, "查阅 Q17 和 Q71 的 notes/protocol.md，按顺序比较种子", "pair")
    (repo.session_path(pid, a) / FILE).write_text("714")
    response = await send(sid, "第二个的种子呢？", "follow")
    assert "714" in response.text
    request = seen[-1]
    assert request["reference_resolution"] == {"phrase": "第二个", "sources": ["S1"]}
    assert "第二个" not in request["question"]
    assert request["excerpts"] == [{"source": "S1", "content": "714"}]
    assert "sha256" not in json.dumps(request) and "workspace_id" not in json.dumps(request)
    receipt = (await command(runtime_client, sid, "follow")).payload["researchContext"]
    assert receipt["destination"] is None and receipt["instruction_message_id"]
    assert receipt["sources"][0]["study_code"] == "Q71"
    assert (
        receipt["discussion"]["order"]
        == (await command(runtime_client, sid, "pair")).payload["researchContext"]["discussion"][
            "order"
        ]
    )
    await send(sid, "第三项的种子呢？", "bad")
    assert (await command(runtime_client, sid, "bad")).payload["researchDecision"][
        "action"
    ] == "clarify"
    assert len(seen) == 6


def test_direction_is_a_verbatim_human_amendment():
    choice = Choice(action="use", workspace_id="primary", direction_change="改用 RMSE")
    assert context.direction_update(choice, "从现在起改用 RMSE。") == "改用 RMSE"
    for text in ("假设改用 RMSE。", "临时改用 RMSE。", "是否改用 RMSE？"):
        assert not context.direction_update(choice, text)
    with pytest.raises(ScopeError):
        context.direction_update(choice, "保留 MAE。")


async def test_direction_survives_another_session_and_reversal(
    project_chat, runtime_client, monkeypatch
):
    *_, pid, new, send = project_chat
    sid, other = (await new())["id"], (await new())["id"]

    def use(change=""):
        return lambda req: dict(
            action="use", workspace_id=req["candidates"][0]["id"], direction_change=change
        )

    seen = scripted(
        monkeypatch,
        dict(action="create", title="Q71 MAE"),
        use("改为 RMSE"),
        use(),
        use("恢复 MAE"),
    )
    await send(sid, "新建 Q71 MAE", "new")
    await send(sid, "从今起改为 RMSE", "redirect")
    await send(other, "继续 Q71，临时对照 MAE", "temporary")
    await send(other, "Q71 恢复 MAE", "restore")
    assert seen[-2]["candidates"][0]["direction_changes"] == ["改为 RMSE"]
    ctx = (await command(runtime_client, other, "restore")).payload["researchContext"]
    assert ctx["direction_changes"] == ["改为 RMSE", "恢复 MAE"]
    studies = get_project_repository().workspace_catalogue(pid).read()["workspaces"]
    assert studies[ctx["destination"]]["direction_changes"] == ctx["direction_changes"]
