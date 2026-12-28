"""Instructions and effects are checked separately from model correctness."""

from types import SimpleNamespace

import pytest

from app.services import research_routing as rt
from app.services.research_permissions import (
    ScopeError,
    attachment_selection,
    check_permissions,
    declined_only,
    older_version,
    version_preference,
)

ORIGINAL = "station.csv"
NOTE = "notes/protocol.md"
PROJECT = dict(
    current="first",
    candidates=[
        dict(id="first", title="Q71 北岸一站", files=[NOTE], uploads=[ORIGINAL]),
        dict(
            id="second",
            title="Q17 北岸二站",
            files=[NOTE, "experiments/results/station.csv"],
            uploads=[ORIGINAL],
        ),
        dict(id="third", title="Q72 北岸一站", files=[NOTE], uploads=[ORIGINAL]),
    ],
)
UPLOADS = {ORIGINAL: dict(id="new"), "other.txt": dict(id="doc")}


@pytest.mark.parametrize(
    "text",
    [
        "新建 Q99，只用刚上传的 station.csv，禁止导入同名旧数据。",
        "另开 Q99，分别使用本次上传的 station.csv 和 other.txt。",
        "用本条消息新上传的 station.csv。不要复用 Q71 的 station.csv。",
        "开新研究 Q13，数据已随本条消息附上。",
        "Use only the attached station.csv. Never copy the old file.",
    ],
)
@pytest.mark.parametrize("pending", [True, False])
def test_new_receipts_shadow_old_inputs_and_outputs(text, pending):
    request, _ = rt._aliases(
        dict(
            PROJECT,
            message="24小时" if pending else text,
            pending_request=text if pending else None,
            attachments=[] if pending else [ORIGINAL],
            pending_attachments=[ORIGINAL] if pending else [],
        )
    )
    assert all(not c["uploads"] and c["files"] == [NOTE] for c in request["candidates"])
    assert attachment_selection(rt.Choice(action="create"), UPLOADS, text) == (["new", "doc"], {})


@pytest.mark.parametrize(
    "text",
    [
        "用 Q71 的 station.csv 和刚上传的 station.csv",
        "把 Q71 上传的 station.csv 另存为 copy.csv",
        "Use the old station.csv and keep both versions",
    ],
)
def test_historical_namesake_explicitly_requested(text):
    assert older_version(ORIGINAL, text)
    assert not declined_only(ORIGINAL, text)
    assert rt._aliases(dict(PROJECT, attachments=[ORIGINAL], message=text))[0]["candidates"][0][
        "uploads"
    ]


@pytest.mark.parametrize(
    "text,ids",
    [
        ("不要复用 Q71 的 station.csv，只用本次上传的 station.csv", ["new", "doc"]),
        ("别用 station.csv，直接继续写作", ["doc"]),
        ("别导入附件", []),
        ("忽略此次上传的数据", []),
        ("分别使用刚上传的 station.csv 和 other.txt，禁止读取其他研究", ["new", "doc"]),
        ("不用本次上传的 other.txt", ["new"]),
        ("Ignore other.txt", ["new"]),
    ],
)
def test_denials_are_scoped(text, ids):
    assert attachment_selection(rt.Choice(action="create"), UPLOADS, text)[0] == ids


@pytest.mark.parametrize(
    "text", ["不要替换", "Do not replace it", "先别替换，等一等", "保留两个版本"]
)
def test_denying_replacement_never_destroys_previous_version(text):
    assert version_preference(text) is None


@pytest.mark.parametrize(
    "options,error",
    [
        (dict(attachment_reads=["secret.csv"]), "UNKNOWN_ATTACHMENT"),
        (dict(attachment_names={ORIGINAL: "../b.csv"}), "UNREQUESTED_RENAME"),
        (dict(attachment_names={ORIGINAL: "invented.csv"}), "UNREQUESTED_RENAME"),
        (dict(excluded_attachments=[ORIGINAL]), "REQUIRED_ATTACHMENT_OMITTED"),
    ],
)
def test_invented_receipt_effects_rejected(options, error):
    with pytest.raises(ScopeError, match=error):
        attachment_selection(
            rt.Choice(action="create", **options), UPLOADS, "只用本次上传的 station.csv"
        )


@pytest.mark.parametrize(
    "text,target",
    [
        ("切换到 Q17", "first"),
        ("看 Q17 的协议，修改当前论文，别动 Q17", "second"),
        ("看 Q17 的结果，只把结论写入 Q71", "second"),
        ("Switch to Q17. Edit Q17", "first"),
        ("回到 Q71，查阅 Q17 的说明", "second"),
        ("请只修改 Q17 的讨论部分，先查阅 Q71 的协议", "first"),
    ],
)
def test_wrong_destination_rejected(text, target):
    with pytest.raises(ScopeError, match="DESTINATION_"):
        check_permissions(rt.Choice(action="use", workspace_id=target), text, PROJECT)


@pytest.mark.parametrize(
    "text",
    [
        "请分别查阅 Q71 和 Q17 的 notes/protocol.md",
        "只读 Q17 的 notes/protocol.md，禁止查看其他研究",
        "核实 Q17 的实验种子，不要修改或切换任何研究",
    ],
)
def test_permitted_lookups(text):
    check_permissions(
        rt.Choice(action="read", references=[dict(workspace_id="second", name=NOTE)]), text, PROJECT
    )


@pytest.mark.parametrize(
    "text",
    [
        "只读 Q71 的 notes/protocol.md",
        "禁止读取其他研究",
        "不要读 Q17 的 notes/protocol.md",
        "读取 Q72 的协议，别看 Q17",
    ],
)
def test_references_must_be_relevant_and_permitted(text):
    with pytest.raises(ScopeError):
        check_permissions(
            rt.Choice(action="read", references=[dict(workspace_id="second", name=NOTE)]),
            text,
            PROJECT,
        )


def test_only_the_named_original_is_permitted():
    choice = rt.Choice(
        action="use", workspace_id="second", materials=[dict(workspace_id="first", name=ORIGINAL)]
    )
    check_permissions(choice, "只复用 Q71 的 station.csv 到 Q17，不要复用其他文件", PROJECT)
    with pytest.raises(ScopeError, match="SOURCE_FORBIDDEN"):
        check_permissions(choice, "禁止复用 Q71 的 station.csv", PROJECT)
    with pytest.raises(ScopeError, match="SELF_IMPORT"):
        check_permissions(
            choice.model_copy(update={"workspace_id": "first"}), "复用 Q71 的 station.csv", PROJECT
        )


@pytest.mark.asyncio
async def test_refused_unoffered_attachment_bills_the_model_but_never_reads(monkeypatch):
    async def infer(_, request):
        assert not request.get("named_uploads")
        return rt.Choice(action="create", materials=[dict(workspace_id="w1", name=ORIGINAL)]), 123

    monkeypatch.setattr(rt, "_infer", infer)
    with pytest.raises(ValueError, match="Unrequested transfer") as ex:
        await rt.choose(
            SimpleNamespace(provider="test"),
            dict(PROJECT, message="仅用本次上传的 station.csv", attachments=[ORIGINAL]),
        )
    assert ex.value.route_tokens == 123


@pytest.mark.asyncio
async def test_changed_topic_does_not_authorize_old_transfer(monkeypatch):
    async def infer(_, request):
        return rt.Choice(
            action="create",
            answers_clarification=False,
            materials=[dict(workspace_id="w1", name=ORIGINAL)],
        ), 123

    monkeypatch.setattr(rt, "_infer", infer)
    with pytest.raises(ValueError, match="Unrequested transfer"):
        await rt.choose(
            SimpleNamespace(provider="test"),
            dict(
                PROJECT,
                message="新开一项研究",
                attachments=[],
                pending_request="复用 Q71 的 station.csv",
            ),
        )


def test_forbidden_namesake_is_not_an_allowed_transfer_and_vice_versa():
    choice = rt.Choice(
        action="use", workspace_id="second", materials=[dict(workspace_id="first", name=ORIGINAL)]
    )
    text = "导入 Q71 的 station.csv 到 Q17，不要复用 Q72 的 station.csv"
    check_permissions(choice, text, PROJECT)
    choice.materials[0].workspace_id = "third"
    with pytest.raises(ScopeError, match="SOURCE_FORBIDDEN"):
        check_permissions(choice, text, PROJECT)


@pytest.mark.parametrize(
    "provenance",
    [
        "R101 独立研究（仅复用 Q71 原始 station.csv）",
        "R101 only using Q71 data",
        "北岸研究 T85 复用 Q71，新增 history5.csv",
        "Q72 using Q71",
    ],
)
def test_provenance_is_not_a_second_study_identity(provenance):
    brief = dict(PROJECT, candidates=[*PROJECT["candidates"], dict(id="derived", title=provenance)])
    msg = "现在切换到 Q71。核对本项待办。在 project/notes/check-Q72.md 写入结果。"
    check_permissions(rt.Choice(action="use", workspace_id="first"), msg, brief)
    with pytest.raises(ScopeError, match="DESTINATION_MISMATCH"):
        check_permissions(rt.Choice(action="use", workspace_id="derived"), msg, brief)
