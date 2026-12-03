"""Frozen research inputs are available as context without requiring a new revision each round."""

import types

import pytest

from nodes.analysis import hooks


class _Harness:
    def __init__(self, max_turns=40):
        self.max_turns = max_turns


class _State:
    def __init__(self, baseline=0):
        self.hook_state = {"_research_state_baseline_version": baseline}


def _ctx(turn=1, max_turns=40, baseline=0):
    return types.SimpleNamespace(state=_State(baseline), harness=_Harness(max_turns), turn=turn)


def _patch(monkeypatch, *, frozen_ids, version):
    import nodes.analysis.tools.research_state as rs
    monkeypatch.setattr(rs, "frozen_prereg_hypothesis_ids", lambda s: set(frozen_ids))
    monkeypatch.setattr(rs, "current_state", lambda s: {"metadata": {"version": version}})
    monkeypatch.setattr(rs, "_meta", lambda a: (a or {}).get("metadata") or {})


@pytest.mark.parametrize(("turn", "version", "frozen"), [(2, 0, set()), (5, 0, {"H1"}), (38, 0, {"H1"}), (38, 1, {"H1"})])
def test_frozen_inputs_do_not_require_a_new_state_revision(monkeypatch, turn, version, frozen):
    _patch(monkeypatch, frozen_ids=frozen, version=version)
    monkeypatch.setattr(hooks, "_analysis_round_briefing", lambda ctx: None)
    assert hooks._analysis_round_on_turn_start(_ctx(turn=turn)) is None
