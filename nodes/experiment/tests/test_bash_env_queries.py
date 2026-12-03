"""Environment inspection has no command operand; split-string can supply one."""
from __future__ import annotations

import pytest

from nodes.experiment.tools.bash_semantics import (
    EXTERNAL_CONTROL_EFFECT,
    analyze_bash,
)


@pytest.mark.parametrize("command", (
    "env", "/usr/bin/env", "env | grep -i cuda",
    "./dev; env | grep -i cuda", "env FOO=bar", "env -i",
    "env --ignore-environment", "env -0", "env --null", "env --",
    "env -u CUDA_VISIBLE_DEVICES", "env --unset CUDA_VISIBLE_DEVICES",
    "env --unset=CUDA_VISIBLE_DEVICES", "env -uCUDA_VISIBLE_DEVICES",
    "env -i -u CUDA_VISIBLE_DEVICES FOO=bar",
))
def test_environment_query_is_not_dynamic_execution(command):
    analysis = analyze_bash(command, initial_cwd="/workspace")
    assert analysis.analyzer_unavailable is None
    assert not analysis.parse_error
    assert not analysis.dynamic_execution
    assert not analysis.path_unverifiable


def test_environment_query_preserves_following_command_cwd(tmp_path):
    analysis = analyze_bash("env; touch result", initial_cwd=str(tmp_path))
    touches = [e for e in analysis.static_path_events if e.head == "touch"]
    assert len(touches) == 1
    assert touches[0].cwd.values == (str(tmp_path),)
    assert not touches[0].cwd.unknown


@pytest.mark.parametrize("command", (
    'env "$CMD"', 'env --split-string="$CMD"',
    'env --split-string="ssh host command"', 'env --split-string "ssh host command"',
    'env -S "$CMD"', 'env -S"ssh host command"',
    'env -iS"ssh host command"', 'env -u FOO -S"ssh host command"',
    'env --split="ssh host command"', 'env --spl "ssh host command"',
))
def test_environment_executable_payload_is_not_mistaken_for_query(command):
    analysis = analyze_bash(command, initial_cwd="/workspace")
    assert analysis.analyzer_unavailable is None
    assert analysis.dynamic_execution
    assert analysis.path_unverifiable


@pytest.mark.parametrize("command", (
    "env ssh host true", "env -i ssh host true",
    "env -u FOO ssh host true", "env FOO=bar ssh host true",
))
def test_environment_wrapped_external_effect_still_observed(command):
    analysis = analyze_bash(command)
    assert analysis.external_control == EXTERNAL_CONTROL_EFFECT


def test_environment_wrapped_static_program_remains_static():
    analysis = analyze_bash("env FOO=bar /opt/bin/solver input", initial_cwd="/workspace")
    assert not analysis.dynamic_execution
    commands = [e for e in analysis.static_path_events if e.head == "solver"]
    assert len(commands) == 1
    assert commands[0].head_path == "/opt/bin/solver"
    assert commands[0].args == ("input",)
