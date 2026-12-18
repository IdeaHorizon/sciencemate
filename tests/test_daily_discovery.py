"""Domain filtering stays explicit and finality requires a real answer."""

import json

import pytest

from benchmarks.open_science.daily import final_answer
from core import inquiry_runtime
from tests.test_inquiry_integration import SPEC, science
from tests.test_inquiry_integration import lab as lab
from tests.test_inquiry_runtime import BASE


@pytest.mark.asyncio
async def test_filtered_lookup_never_unmasks_other_fields(lab):
    state = lab("view")
    inquiry_runtime.bind(state, **BASE)
    await science(state, "discover", spec=SPEC)
    from tests.test_inquiry_integration import PLAN

    await science(state, "confirm", plan=PLAN)
    filtered = await science(state, "lessons", domain="other")
    assert not filtered["cases"] and "Omit domain" in filtered["scope_hint"]
    assert "geology" not in filtered["scope_hint"]
    all_fields = await science(state, "lessons")
    assert len(all_fields["cases"]) == 1
    assert "scope_hint" not in all_fields


@pytest.mark.asyncio
async def test_instrument_explains_unknown_key_without_changing_test(lab):
    st = lab("directions")
    design = dict(schema=dict(properties=dict(pair={}, test={}), additionalProperties=False))
    inquiry_runtime.bind(st, **dict(BASE, design=design))
    err = await science(st, "discover", spec=dict(SPEC, protocol="PRIVATE"), denied=True)
    assert "pair, test" in err["reason"] and "PRIVATE" not in err["reason"]
    assert (await science(st, "instrument"))["remaining"] == 1


@pytest.mark.parametrize(
    ("finish", "content", "tool", "expected"),
    [
        ("tool_calls", None, [{}], False),
        ("stop", " ", [], False),
        ("length", "test", [], False),
        ("stop", "answer", [], True),
        ("stop", "notes", [{}], False),
    ],
)
def test_author_not_host_notice(tmp_path, finish, content, tool, expected):
    record = dict(report="non-empty fallback")
    assert not final_answer(tmp_path, record)
    (tmp_path / "responses.jsonl").write_text(
        json.dumps(dict(usage=dict(finish=finish), content=content, tool_calls=tool))
    )
    assert final_answer(tmp_path, record) is expected
