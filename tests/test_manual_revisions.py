"""Manual statements, source versions, and revocation share a single atomic lifecycle."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from core import memory as M
from core import memory_forget as maintenance
from core import project_file_evidence as evidence
from core.bootstrap import bootstrap
from core.memory_delivery import manual_selection, tool_briefing
from core.state import State
from core.tool_registry import execute


@pytest.fixture
def state(tmp_path, mem_worktree):
    bootstrap()
    st = State.new(
        "analysis", tmp_path / "runs", project_id="manual", project_worktree=mem_worktree
    )
    M.ensure_skeleton(st)
    return st


def add(state, text, *files, node="analysis", tool="read_file"):
    return M.append_manual(
        state,
        section=M.SECTION_PITFALL,
        run_id=state.run_id,
        text=text,
        nodes=[node],
        tools=[tool],
        source_files=list(files) or None,
    )


def correct(state, old, text, *, files=None, run_id="run_new"):
    return M.revise_manual(
        state,
        action="correct",
        entry_id=old["id"],
        expected_revision=old["revision"],
        run_id=run_id,
        reason="Verified corrected source",
        text=text,
        source_files=files,
    )


@pytest.mark.asyncio
async def test_file_version_controls_all_views_and_repins_only_after_correction(state):
    ledger = state.project_worktree / "账 本.csv"
    ledger.write_text("Private source 50")
    args = dict(text="Original 772.06", source_files=["project/账 本.csv"], tools=["read_file"])
    row = (await execute("memory_note", state, **args))["entry"]
    assert row["source_files"] == ["project/账 本.csv"]
    assert "Private source" not in M.read_document(state)
    cached = manual_selection(state, "analysis")
    assert cached.entries == (row["id"],)
    for lead in (cached.body, tool_briefing(state, "read_file")):
        assert "project/账 本.csv" in lead and row["id"] in lead
        assert "772.06" in lead and "Private source" not in lead
    assert (await execute("memory_recall", state, query=row["id"]))["manual"][0]["text"] == args[
        "text"
    ]

    for query in ("", "Original"):
        [preview] = (await execute("memory_recall", state, query=query))["manual"]
        assert preview["id"] == row["id"] and preview["text"] == args["text"]
        assert preview["source_files"] == row["source_files"]

    [short] = (await execute("memory_recall", state, limit=5))["manual"]
    assert short["truncated"] and short["next_offset"] == 5
    [rest] = (
        await execute(
            "memory_recall", state, query=row["id"], expected_revision=1, offset=short["next_offset"]
        )
    )["manual"]
    assert short["text"] + rest["text"] == args["text"]

    stamp = ledger.stat()
    replacement = ledger.with_suffix(".new")
    replacement.write_text("Private source 80")
    os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    replacement.replace(ledger)
    assert not manual_selection(state, "analysis").body
    assert not tool_briefing(state, "read_file")
    assert not (await execute("memory_recall", state))["manual"]
    stale = await execute("memory_recall", state, query=row["id"], expected_revision=1)
    assert stale["code"] == "manual_revision_unavailable" and stale["reason"] == "source_changed"
    assert args["text"] not in str(stale)
    assert (await execute("memory_note", state, **args))["code"] == "manual_source_conflict"
    assert (await execute("memory_note", state, text=args["text"]))[
        "code"
    ] == "manual_source_conflict"
    edit = dict(
        action="correct",
        entry_id=row["id"],
        expected_revision=1,
        text="Use 47.89",
        reason="50 counts checkpoints | recounted 806 in <ledger>.",
    )
    assert (await execute("memory_note", state, **edit))["code"] == "manual_source_conflict"
    done = await execute("memory_note", state, **edit, source_files=[ledger.name])
    assert done["id"] == row["id"] and done["revision"] == 2
    [current] = M.manual_entries(state)
    assert current.change_run == state.run_id and current.change_reason == edit["reason"]
    assert current.tools == ("read_file",) and current.nodes == ("analysis",)
    lead = manual_selection(state, "analysis").body
    assert current.text in lead and "project/账 本.csv" in lead and "rev=2" in lead
    assert (await execute("memory_recall", state, query=row["id"]))["manual"][0][
        "text"
    ] == current.text
    assert args["text"] not in M.read_document(state)
    assert (await execute("memory_note", state, **args))["code"] == "superseded_manual"
    assert (await execute("memory_note", state, **edit))["code"] == "manual_revision_unavailable"
    ledger.unlink()
    assert not manual_selection(state, "analysis").body
    [inactive] = M.manual_entries(state, include_inactive=True)
    assert inactive.inactive_reason == "source_unavailable"
    assert maintenance.scan_for_forgetting(state)["decayed"][0]["revision"] == 2


@pytest.mark.asyncio
async def test_retraction_tombstone_blocks_legacy_writes_and_stale_edit(state):
    path = M.memory_path(state)
    path.write_text(
        "<!-- section:manual_pitfall -->\n- Old figure range\n"
        "  <!-- @ nodes=analysis | run=run_legacy -->\n<!-- /section:manual_pitfall -->\n"
    )
    [old] = M.manual_entries(state)
    assert not old.source_files
    response = await execute(
        "memory_note",
        state,
        action="retract",
        entry_id=old.entry_id,
        expected_revision=1,
        reason="Checked the revised script",
    )
    assert response["revision"] == 2 and response["entry"]["status"] == "stale"
    assert old.text not in M.read_document(state)
    assert not M.manual_entries(state)
    [tombstone] = M.manual_entries(state, include_inactive=True)
    assert tombstone.inactive_reason == "retracted" and tombstone.change_run == state.run_id
    before = path.read_bytes()
    assert add(state, "Old   figure range")["code"] == "superseded_manual"
    assert correct(state, response, "Reintroduce old evidence")["status"] == "error"
    assert (await execute("memory_note", state, text=old.text, category="method"))[
        "status"
    ] == "error"
    assert path.read_bytes() == before


def reference(entry):
    return f"{entry['id']}@{entry['revision']}"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["merge", "retire"])
async def test_maintenance_checks_the_entire_batch_against_the_scanned_revision(state, action):
    old = add(state, "Check denominator v1", tool="obsolete_tool")["entry"]
    first = add(state, "Control data")["entry"]
    second = add(state, "Validation data")["entry"]
    scan = await execute("memory_maintain", state, action="scan")
    [scanned] = scan["dangling_reference"]
    assert reference(scanned) == reference(old)
    current = correct(state, old, "Check denominator v2")["entry"]
    before = M.read_document(state)
    malformed = await execute("memory_maintain", state, action=action, entries=reference(current))
    assert malformed["status"] == "error" and M.read_document(state) == before

    async def maintain(last):
        return await execute(
            "memory_maintain",
            state,
            action=action,
            entries=[reference(first), reference(second), last],
            **({"text": "Checked together"} if action == "merge" else {}),
        )

    for stale in (
        reference(scanned),
        old["id"],
        "Check denominator",
        current["id"] + "@",
        current["id"] + "@02",
        "mem_0000000000000000@1",
    ):
        result = await maintain(stale)
        assert result["code"] == "manual_revision_unavailable"
        assert M.read_document(state) == before
    [updated] = (await execute("memory_maintain", state, action="scan"))["dangling_reference"]
    assert reference(updated) == reference(current)
    done = await maintain(reference(updated))
    assert done["status"] == "success"
    if action == "merge":
        assert done["merged_count"] == 3 and done["entry"]["revision"] == 3
    else:
        assert len(done["retired"]) == 3 and not M.manual_entries(state)


def test_contradiction_scan_returns_both_revisions(state):
    first = add(state, "低温段应当使用更长的弛豫时间来平衡系统")["entry"]
    old = add(state, "Temporary")["entry"]
    second = correct(state, old, "低温段不要使用更长的弛豫时间来平衡系统")["entry"]
    [pair] = maintenance.scan_for_forgetting(state)["contradictions"]
    assert (pair["a_id"], pair["a_revision"]) == (first["id"], 1)
    assert (pair["b_id"], pair["b_revision"]) == (second["id"], 2)


def test_maintenance_cannot_resurrect_or_weaken_bound_lessons(state):
    first, second = state.project_worktree / "first", state.project_worktree / "second"
    first.write_text("A")
    second.write_text("B")
    old = add(state, "Original denominator", first.name)["entry"]
    new = correct(state, old, "Correct denominator")["entry"]
    other = add(state, "Additional condition", second.name)["entry"]
    ids = [reference(new), reference(other)]
    assert maintenance.merge_entries(state, ids, old["text"])["code"] == "superseded_manual"
    merged = maintenance.merge_entries(state, ids, "Both conditions")["entry"]
    assert set(merged["source_files"]) == {"project/first", "project/second"}
    for displaced in (new, other, old):
        assert add(state, displaced["text"])["code"] == "superseded_manual"
    another = add(state, "Independent")["entry"]
    second.unlink()
    assert M.manual_entries(state)[0].text == "Independent"
    ids = [reference(merged), reference(another)]
    assert maintenance.merge_entries(state, ids, "Combined")["code"] == "scoped_failure"
    assert maintenance.retire_entries(state, [reference(merged)])["status"] == "success"
    for displaced in (merged, new, other, old):
        assert add(state, displaced["text"])["code"] == "superseded_manual"


def test_cas_has_one_winner_and_never_mutates_cached_entries_on_failure(state, monkeypatch):
    row = add(state, "Budget checkpoint")["entry"]
    start = Barrier(2)

    def writer(i):
        start.wait(5)
        return correct(state, row, f"Corrected {i}", run_id=f"r{i}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(writer, range(2)))
    assert sorted(r["status"] for r in outcomes) == ["error", "success"]
    [winner] = M.manual_entries(state)
    assert winner.revision == 2 and winner.text == "Corrected " + winner.change_run[1:]
    before = M.read_document(state)

    def fail(*args):
        raise OSError("Cannot replace")

    monkeypatch.setattr(M.os, "replace", fail)
    with pytest.raises(OSError):
        correct(state, winner.as_dict(), "Uncommitted change")
    assert M.read_document(state) == before and M.manual_entries(state) == [winner]


def test_scoped_generation_reads_each_revision_once_and_rechecks_permission(state, monkeypatch):
    a, b = state.project_worktree / "a.csv", state.project_worktree / "b.csv"
    a.write_text("alpha")
    b.write_text("beta")
    opened = []
    original = evidence.open_regular_input

    def logged(path: Path):
        opened.append(path.name)
        return original(path)

    monkeypatch.setattr(evidence, "open_regular_input", logged)
    first = add(state, "First", a.name)["entry"]
    add(state, "Second", a.name)
    add(state, "Other", b.name, node="writing", tool="run_bash")
    assert opened == [a.name, b.name]
    evidence._cached_digest.cache_clear()
    opened.clear()
    for filters in [
        dict(entry_ids=[first["id"]]),
        dict(node_type="analysis"),
        dict(tool="read_file"),
    ]:
        assert M.manual_generation(state, **filters)
        assert M.manual_entries(state, **filters)
    assert M.manual_entries(state, query="First")
    assert opened == [a.name]
    add(state, "Unbound")
    assert opened == [a.name]
    assert manual_selection(state, "analysis").body.count("project/a.csv") == 2
    from core import review_dialogue

    monkeypatch.setattr(review_dialogue, "withheld_files", lambda state: {a.resolve()})
    assert "project/a.csv" not in manual_selection(state, "analysis").body
    assert not M.manual_entries(state, entry_ids=[first["id"]])
    with pytest.raises(M.MemoryError_):
        add(state, "Forbidden", a.name)
    assert opened == [a.name]


def test_denied_or_redirected_files_never_open_or_escape_in_errors(state, tmp_path, monkeypatch):
    root = state.project_worktree
    outside = tmp_path / "outside.csv"
    outside.write_text("DO-NOT-LEAK")
    (root / "envlink").symlink_to(outside)
    (root / "parent").symlink_to(tmp_path, target_is_directory=True)
    (root / "hardlink").hardlink_to(outside)
    (root / ".env").write_text("DO-NOT-LEAK")
    (root / "empty").touch()
    (root / ".git" / "private").write_text("DO-NOT-LEAK")
    with (root / "large").open("wb") as f:
        f.truncate(evidence.MAX_BYTES + 1)

    def deny(path):
        pytest.fail("A denied source was opened")

    monkeypatch.setattr(evidence, "open_regular_input", deny)
    before = M.read_document(state)
    for source in (
        "envlink",
        "project/parent/outside.csv",
        "hardlink",
        "empty",
        ".env",
        "project/../outside.csv",
        "project/.git/private",
        "large",
        "project/MEMORY.md",
        str(outside),
        "E:\\private",
        "project/missing",
        "project/",
    ):
        with pytest.raises(M.MemoryError_) as raised:
            add(state, "Denied", source)
        assert "DO-NOT-LEAK" not in str(raised.value) and str(tmp_path) not in str(raised.value)
    assert M.read_document(state) == before


def test_observed_revision_cannot_be_silently_replaced_before_binding(state):
    import hashlib

    source = state.project_worktree / "results.csv"
    source.write_bytes(b"replacement")
    versions = state.hook_state["_research_file_versions"] = {
        str(source): hashlib.sha256(b"old").hexdigest()
    }
    with pytest.raises(M.MemoryError_):
        add(state, "Use the source version I read", source.name)
    versions[str(source)] = hashlib.sha256(source.read_bytes()).hexdigest()
    assert add(state, "Use the source version I read", source.name)["created"]


def test_invalid_binding_is_never_accepted_as_unconditional(state):
    source = state.project_worktree / "data.csv"
    source.write_text("abc")
    add(state, "Bound", source.name)
    path = M.memory_path(state)
    path.write_text(path.read_text().replace("record=[", "record=_"))
    assert not M.manual_entries(state)
    [row] = M.manual_entries(state, include_inactive=True)
    assert row.inactive_reason == "invalid_record"
    assert add(state, "Bound")["status"] == "error"


@pytest.mark.asyncio
async def test_tool_rejects_ambiguous_edits_and_control_markers(state):
    row = add(state, "Original")["entry"]
    change = dict(action="correct", entry_id=row["id"], expected_revision=1, reason="Cross-check")
    invalid = [
        dict(text=""),
        dict(text="bad", nodes=["analysis | revision=100"]),
        dict(text="bad", tools=["read_file\n-->"]),
        dict(text="bad", reason="oops"),
        dict(change, text=""),
        dict(change, text="No reason", reason=""),
        dict(change, text="Bad id", entry_id="Original"),
        dict(change, text="Wrong category", category="method"),
        dict(change, text="Bad revision", expected_revision=0),
        dict(change, text="bad <!-- /section:manual_pitfall -->"),
        dict(change, text="bad", action="retract"),
    ]
    before = M.read_document(state)
    for kwargs in invalid:
        assert (await execute("memory_note", state, **kwargs))["status"] == "error"
    assert M.read_document(state) == before


def test_read_only_assignment_cannot_change_the_manual(state):
    from core.side_effect_contract import declare_read_only

    row = add(state, "Original")["entry"]
    declare_read_only(state, quote="inspect only")
    before = M.read_document(state)
    assert add(state, "Changed")["status"] == "error"
    assert correct(state, row, "Changed")["status"] == "error"
    assert maintenance.retire_entries(state, [row["id"]])["status"] == "error"
    assert M.read_document(state) == before


def test_reverified_reversal_requires_latest_cas_and_rebound_sources_on_same_item(state):
    ledger = state.project_worktree / "ledger.csv"
    ledger.write_text("first version")
    initial = add(state, "A: original measurement", ledger.name)["entry"]
    ledger.write_text("second version")
    changed = correct(state, initial, "B: adjusted measurement", files=[ledger.name])["entry"]
    ledger.write_text("third version, reproduces A")
    stale = correct(state, initial, initial["text"], files=[ledger.name])
    assert stale["code"] == "manual_revision_unavailable"
    assert add(state, initial["text"], ledger.name)["code"] == "superseded_manual"
    assert correct(state, changed, initial["text"])["code"] == "superseded_manual"
    unrelated = add(state, "Unrelated condition")["entry"]
    assert (
        correct(state, unrelated, initial["text"], files=[ledger.name])["code"]
        == "superseded_manual"
    )
    current = correct(state, changed, initial["text"], files=[ledger.name])["entry"]
    assert current["id"] == initial["id"] and current["revision"] == 3
    assert current["text"] == initial["text"] and current["change_run"] == "run_new"
    assert add(state, changed["text"], ledger.name)["code"] == "superseded_manual"
    assert len(M.manual_entries(state)) == 2


@pytest.mark.parametrize("action", ["correct", "retract"])
def test_displaced_body_cannot_survive_at_a_different_address(state, action):
    text = "Old figure limit 2.35"
    old = add(state, text)["entry"]
    other = M.append_manual(
        state,
        text="Old   figure limit 2.35",
        section=M.SECTION_METHOD,
        nodes=["experiment"],
        tools=["list_files"],
        run_id=state.run_id,
    )["entry"]
    assert old["id"] != other["id"]
    assert manual_selection(state, "experiment").entries == (other["id"],)
    nearby = add(state, "New figure limit 2.350", node="experiment")["entry"]
    result = M.revise_manual(
        state,
        action=action,
        entry_id=old["id"],
        expected_revision=1,
        reason="New plot",
        text="New figure limit 2.6" if action == "correct" else "",
        run_id="run_review",
    )
    assert result["status"] == "success"
    assert manual_selection(state, "experiment").entries == (nearby["id"],)
    assert not M.manual_entries(state, entry_ids=[other["id"]])
    assert not tool_briefing(state, "list_files")
    [hidden] = M.manual_entries(state, section=M.SECTION_METHOD, include_inactive=True)
    assert hidden.inactive_reason == "superseded_manual"


def test_revising_universal_failure_to_conditional_advice_survives_success(state):
    failure = M.append_manual(
        state,
        text="Backend unavailable",
        section=M.SECTION_PITFALL,
        tools=["read_file"],
        nodes=["analysis"],
        tool_failure=True,
        run_id=state.run_id,
    )["entry"]
    assert failure["failure_tool"] == "read_file"
    edit = correct(state, failure, "Use paging for large inputs")
    assert not edit["entry"]["failure_tool"] and not edit["entry"]["runtime_digest"]
    rows = M.manual_entries(state, tool="read_file")
    assert not M.record_tool_recovery(state, "read_file", {"status": "success"}, rows)
    assert M.manual_entries(state)[0].text == "Use paging for large inputs"


@pytest.mark.parametrize("before,after", [("record=", "record "), (" -->", "")])
def test_damaged_record_envelope_does_not_restore_an_unbound_claim(state, before, after):
    source = state.project_worktree / "data.csv"
    source.write_text("a")
    add(state, "Needs a source", source.name)
    source.unlink()
    path = M.memory_path(state)
    lines = path.read_text().splitlines(True)
    path.write_text(
        "".join(line.replace(before, after) if "record=" in line else line for line in lines)
    )
    assert not M.manual_entries(state)
    assert M.manual_entries(state, include_inactive=True)[0].inactive_reason == "invalid_record"
    add(state, "Independent advice")
    assert [r.text for r in M.manual_entries(state)] == ["Independent advice"]


@pytest.mark.asyncio
async def test_review_keep_checks_version_and_preserves_the_entire_observation(state):
    source = state.project_worktree / "table.csv"
    source.write_text("score\n1\n")
    row = add(state, "Read the primary table", source.name)["entry"]
    path = M.memory_path(state)
    version = path.stat().st_mtime_ns
    data = path.read_bytes()
    ref = dict(entry_id=row["id"], expected_revision=1)
    for args in [
        dict(action="keep"),
        dict(action="correct", reason="Same evidence", text="  Read  the primary table "),
        dict(action="correct", reason="Re-read", text=row["text"], source_files=[source.name]),
    ]:
        reply = await execute("memory_review", state, **ref, **args)
        assert reply["status"] == "success" and reply["action"] == "keep"
        assert reply["revision"] == reply["seen"] == 1
        assert "entry" not in reply and "text" not in reply
        assert path.read_bytes() == data and path.stat().st_mtime_ns == version
    source.write_text("score\n2\n")
    assert (await execute("memory_review", state, **ref, action="keep"))["status"] == "error"
    assert not M.manual_entries(state)
    repin = await execute(
        "memory_review",
        state,
        **ref,
        action="correct",
        reason="New table",
        text=row["text"],
        source_files=[source.name],
    )
    assert repin["revision"] == 2 and repin["action"] == "correct"
    assert (await execute("memory_review", state, **ref, action="keep"))["status"] == "error"


@pytest.mark.asyncio
async def test_revision_surface_cannot_create_or_readdress(state):
    from core.tool_registry import get_tool

    schema = get_tool("memory_review").parameters_schema
    assert set(schema["required"]) == {"entry_id", "action", "expected_revision"}
    assert "append" not in schema["properties"]["action"]["enum"]
    assert not {"nodes", "tools", "category"}.intersection(schema["properties"])
    row = add(state, "An observation specific to the old revision")["entry"]
    version = M.read_document(state)
    ref = dict(entry_id=row["id"], expected_revision=1)
    for req in [
        dict(action="append", text="An additional note"),
        dict(action="keep", text="Accidental replacement"),
        dict(action="correct", reason="Re-read source", text="New condition", nodes=["writing"]),
        dict(action="retract"),
    ]:
        assert (await execute("memory_review", state, **ref, **req))["status"] == "error"
        assert M.read_document(state) == version
    edit = await execute(
        "memory_review",
        state,
        **ref,
        action="correct",
        text="Use the measured value",
        reason="New observation",
    )
    assert edit["id"] == row["id"] and edit["revision"] == 2
    assert (await execute("memory_review", state, **ref, action="retract", reason="Late request"))[
        "status"
    ] == "error"
    assert len(M.manual_entries(state)) == 1
    retired = await execute(
        "memory_review",
        state,
        entry_id=row["id"],
        expected_revision=2,
        action="retract",
        reason="No longer in use",
    )
    assert retired["revision"] == 3
    assert not M.manual_entries(state)


@pytest.mark.asyncio
async def test_recovered_failure_cannot_be_confirmed_by_a_matching_edit(state):
    note = M.append_manual(
        state,
        text="Backend unavailable",
        section=M.SECTION_PITFALL,
        tools=["read_file"],
        nodes=["analysis"],
        tool_failure=True,
        run_id=state.run_id,
    )["entry"]
    rows = M.manual_entries(state)
    assert M.record_tool_recovery(state, "read_file", {"status": "success"}, rows)
    [inactive] = M.manual_entries(state, include_inactive=True)
    assert inactive.inactive_reason == "tool_succeeded"
    for kwargs in [dict(action="keep"), dict(action="correct", reason="Same", text=note["text"])]:
        result = await execute(
            "memory_review",
            state,
            entry_id=inactive.entry_id,
            expected_revision=inactive.revision,
            **kwargs,
        )
        assert result["code"] == "manual_revision_unavailable"
    assert not M.manual_entries(state)


def test_manual_authors_can_inspect_and_review_by_id():
    from core.loader import list_harnesses, load_harness
    from core.tool_registry import list_tools_for_node

    bootstrap()
    for node in list_harnesses():
        harness = load_harness(node)
        available = {tool.name for tool in list_tools_for_node(node, harness.tools)}
        if "memory_note" in available:
            assert {"memory_review", "memory_recall"} <= available, node
        if "memory_review" in available:
            assert "memory_note" in available, node


@pytest.mark.asyncio
async def test_withdrawal_can_record_evidence_without_creating_a_live_dependency(state, monkeypatch):
    from core import manual_sources

    row = add(state, "An obsolete observation")["entry"]
    ref = dict(entry_id=row["id"], expected_revision=1, source_files=["project/plot.py"])
    change = dict(action="retract", reason="The revised plot covers the full range")
    before = M.read_document(state)
    assert (await execute("memory_review", state, **ref, **change))["status"] == "error"
    assert M.read_document(state) == before
    path = state.project_worktree / "plot.py"
    path.write_text("revised limits")
    assert (await execute("memory_review", state, **ref, action="keep"))["status"] == "error"
    answer = await execute("memory_review", state, **ref, **change)
    assert answer["status"] == "success" and answer["revision"] == 2
    assert answer["entry"]["source_files"] == ref["source_files"]
    path.unlink()
    monkeypatch.setattr(manual_sources, "_observe", lambda *a: pytest.fail("reopened evidence"))
    [record] = M.manual_entries(state, include_inactive=True)
    assert record.source_files == ("project/plot.py",) and record.inactive_reason == "retracted"
    assert not manual_selection(state, "analysis").body
    assert tool_briefing(state, "read_file") is None
    assert add(state, row["text"])["code"] == "superseded_manual"
