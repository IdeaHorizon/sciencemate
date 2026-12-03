"""Author working memory must not spend the writing budget on hidden PDF probes."""
from __future__ import annotations

import asyncio

from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools.w_brief import _write_brief, load_brief
from shared.lib import pdf_toolchain


def test_saving_brief_never_compiles_or_acquires_packages_even_when_toolchain_unknown(tmp_path, monkeypatch):
    state = _state(tmp_path)

    async def unexpected_execution(*args, **kwargs):
        raise AssertionError("A working-memory write attempted a hidden environment execution")

    for name in ("ensure_measured", "measure", "acquire_packages"):
        monkeypatch.setattr(pdf_toolchain, name, unexpected_execution)
    monkeypatch.setattr(pdf_toolchain, "read_record", lambda: None)
    result = asyncio.run(_write_brief(state, genre="sci_article_en", title="A provisional scientific title", language_body="en"))
    assert result["status"] == "success", result
    assert load_brief(state)["language"]["body"] == "en"
    assert load_brief(state)["source_request"] == state.hook_state["node_inputs"]["research_question"]
    assert not pdf_toolchain.record_path().exists()
    assert "Not checked" in result["pdf_toolchain"]
    assert "尚不能生成" not in result["next"], "Absence of a probe does not establish inability to render"
