"""Automatic manual hints must not depend on their physical order in MEMORY.md."""

from itertools import permutations
from types import SimpleNamespace

import pytest

from core import memory as M
from core import memory_delivery as delivery
from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute


def lesson(text, *, nodes=("analysis",), run="", day="", **kwargs):
    return M.ManualEntry(
        text=text, nodes=nodes, tools=("read_file",), run_id=run, last_seen=day, **kwargs
    )


def test_reversing_candidates_preserves_budgeted_body_and_tool_hints(monkeypatch):
    # The historical format often has no sub-day timestamps or revision metadata.
    notes = [lesson(f"Site {i} " + "observation " * 50) for i in range(15)]
    generic = lesson("writing only", nodes=("writing",), day="2026-12-01")
    outside = M.ManualEntry(text="wrong node and tool", nodes=("writing",))
    pool = [generic, *notes, outside]

    def render(entries):
        body = "\n".join(e.render() for e in entries)
        source = M._Document(("version",), M._render("", M.SECTION_PITFALL, body))
        monkeypatch.setattr(M, "_document", lambda state: source)
        state = SimpleNamespace(node_type="analysis", hook_state={})
        view = delivery.manual_selection(state, "analysis", ["read_file"])
        assert 1 < len(view.entries) < len(notes)
        assert len(view.body.encode()) <= delivery.ONBOARDING_BYTE_CAP
        assert set(view.entries) <= {e.entry_id for e in notes}
        return view, delivery.tool_briefing(state, "read_file")

    assert render(pool) == render(reversed(pool)) == render(pool[5:] + pool[:5])


def test_same_scope_rotates_runs_and_days_without_discarding_a_lesson():
    first = lesson("A", run="one", day="2026-11-03")
    another = lesson("B", run="two", day="2026-11-03")
    repeated = lesson("C", run="one", day="2026-11-03")
    earlier = lesson("D", run="three", day="2026-11-02")
    entries = [first, another, repeated, earlier]
    ordered = delivery._select(entries, " ", node_type="analysis")
    assert len({e.last_seen for e in ordered[:2]}) == 2
    assert len({e.run_id for e in ordered[:3]}) == 3
    assert len(ordered) == len(entries)
    for permutation in permutations(entries):
        assert delivery._select(permutation, "", node_type="analysis") == ordered


def test_only_duplicate_hint_text_collapses_and_direct_scope_wins():
    exact = lesson("Café X > 0.1")
    same = lesson("Cafe\u0301   X > 0.1", nodes=("writing",), day="2026-10-02")
    other = [
        lesson("Café x > 0.1"),
        lesson("Café X > 0.01"),
        lesson("Café X < 0.1"),
        lesson("Café X > 0.1 only for paired samples"),
    ]
    chosen = delivery._select([same, *other, exact], "", node_type="analysis")
    assert len(chosen) == len(other) + 1
    assert exact in chosen and same not in chosen
    assert {e.entry_id for e in chosen} == {e.entry_id for e in [*other, exact]}


@pytest.mark.asyncio
async def test_shared_source_does_not_collapse_distinct_conclusions(
    tmp_path, mem_worktree
):
    bootstrap()
    state = State.new(
        "analysis", tmp_path / "runs", project_id="observations", project_worktree=mem_worktree
    )
    source = mem_worktree / "first.csv"
    source.write_text("paired measurement")
    (mem_worktree / "second.csv").write_text("paired measurement")
    records = []
    for name, text in [
        ("first.csv", "Keep metric units consistent."),
        ("first.csv", "Verify distinct subject identifiers."),
        ("second.csv", "Check sample size."),
    ]:
        result = M.append_manual(
            state,
            text=text,
            section=M.SECTION_METHOD,
            tools=["read_file"],
            nodes=["analysis"],
            source_files=[name],
            run_id=state.run_id,
        )
        records.append(result["entry"])
    view = delivery.manual_selection(state, "analysis", ["memory_recall"])
    brief = delivery.tool_briefing(state, "read_file")
    assert len(view.entries) == 3
    assert view.body.count("first.csv") == 2 and view.body.count("second.csv") == 1
    assert all(row["text"] in view.body for row in records)
    assert sum(row["text"] in brief for row in records) == 2
    for row in records:
        result = await execute(
            "memory_recall", state, query=row["id"], expected_revision=row["revision"]
        )
        assert result["manual"][0]["text"] == row["text"]
    source.write_text("changed")
    assert delivery.manual_selection(state, "analysis").entries == (records[-1]["id"],)


def test_specific_scope_and_repeated_reports_precede_broader_hints():
    narrow = lesson("single node")
    broad = lesson("all nodes", nodes=("writing", "analysis"), day="2026-11-03")
    recurring = lesson("recurring", evidence_runs=tuple(map(str, range(M.DEFECT_RECURRENCE))))
    generic = lesson("tool only", nodes=("writing",), day="2026-11-04")
    entries = [generic, broad, narrow, recurring]
    assert delivery._select(entries, "", node_type="analysis") == [
        recurring,
        narrow,
        broad,
        generic,
    ]


def test_typed_query_still_ranks_by_text_and_a_miss_stays_silent():
    direct = lesson("classify shell samples")
    relevant = lesson("hydrograph integration", nodes=("experiment",))
    pool = [direct, relevant]
    assert delivery._select(pool, "hydrograph", node_type="analysis") == [relevant]
    assert not delivery._select(pool, "unrelated", node_type="analysis")
    assert delivery._select(pool, "unrelated", node_type="analysis", tool_match=True) == pool


def test_tool_brief_cache_is_scoped_to_the_current_node(monkeypatch):
    records = [lesson(f"for {node}", nodes=(node,)) for node in ("analysis", "writing")]
    text = M._render("", M.SECTION_PITFALL, "\n".join(record.render() for record in records))
    source = M._Document(("v1",), text)
    monkeypatch.setattr(M, "_document", lambda state: source)
    state = SimpleNamespace(node_type="analysis", hook_state={})
    before = delivery.current_brief(state, "read_file")
    state.node_type = "writing"
    after = delivery.current_brief(state, "read_file")
    assert after == delivery.tool_briefing(state, "read_file") and after != before
