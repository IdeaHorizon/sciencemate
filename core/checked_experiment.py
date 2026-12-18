"""Trusted experiment integration. Bind inside the host, never from a project prompt.

The checker gets isolated data and controls, never the model or the score it is
expected to reproduce. Measurements must be re-runnable by the host. Callers
are responsible for authenticating the project membership and reference data.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from . import autonomous_learning as learning
from .research_learning import Notebook, digest, encode, required


@dataclass(frozen=True)
class Comparison:
    """Paired measurements supplied by the trusted comparison, lower is better."""

    loss: float | None
    baseline_loss: float | None
    metric: str
    baseline: str
    unit: str = ""
    uncertainty: float = 0.0


@dataclass(frozen=True)
class LossPanel:
    """Trusted losses for a fixed, single-parameter menu on identical held-out rows."""

    losses: dict[str, float | None]
    metric: str
    unit: str = ""
    uncertainty: float = 0.0


@dataclass(frozen=True)
class Study:
    cohort: str
    topic: str
    conditions: dict[str, str]
    choices: dict[str, list[str]]
    lineage: str
    checker: str
    nodes: list[str]
    slot: str | None = None

    def enroll(self, state):
        """Host-only registration. Use before first context construction in each project."""
        return learning.register(state, **vars(self))

    async def measure(
        self,
        state,
        *,
        decision_id: str,
        choice: dict[str, str],
        measure: Callable[[dict], Awaitable[Any]],
        reference: Callable[[], Awaitable[Any]],
        compare: Callable[[dict, Any, Any], bool | None | Comparison | LossPanel],
        llm=None,
        daily_tokens=0,
        queue_comparison=False,
        refs=(),
    ):
        """Pin a choice first, check using a separate calculation, and enqueue.

        Optional inline work is for short-lived hosts. Otherwise the common
        post-run worker will drain this job if review is enabled. The underlying
        raw reference and task-specific measurements never become skill text.
        Returning a Comparison records performance without judging validity.
        """
        if not all(callable(fn) for fn in (measure, reference, compare)) or measure is reference:
            raise ValueError("distinct measurement and reference functions required")
        if (
            state.node_type not in self.nodes
            or not isinstance(choice, dict)
            or choice.keys() != self.choices.keys()
            or any(v not in self.choices[k] for k, v in choice.items())
        ):
            raise ValueError("choice or actor outside protocol")
        protocol = self.enroll(state)
        book = Notebook(state)
        actor, node = learning._actor(book), state.node_type

        def recheck():
            book.check_scope()
            if learning._actor(book) != actor or state.node_type != node:
                raise PermissionError("measurement authority changed")
            with book.transaction() as db:
                current, _ = learning._bound(book, db)
                if current["protocol"] != protocol:
                    raise ValueError("protocol changed during measurement")

        frozen = deepcopy(choice)
        selected = encode(frozen)
        key = required(decision_id)
        decision = book.decide(
            key,
            question=self.topic,
            refs=refs,
            choice=selected,
            alternative="alternative registered parameters",
            falsifier="independent check fails under " + encode(self.conditions),
        )
        # A failed computation is an unresolved decision, never a scientific counterexample.
        observed = await measure(deepcopy(frozen))
        recheck()
        actual = deepcopy(observed)
        expected = await reference()
        recheck()
        passed = compare(deepcopy(frozen), deepcopy(actual), deepcopy(expected))
        recheck()
        if self.enroll(state) != protocol:
            raise ValueError("protocol changed during measurement")
        output = digest(dict(observed=actual, reference=expected))
        if isinstance(passed, LossPanel):
            from .method_comparisons import submit_panel

            receipt = submit_panel(
                state,
                decision_id=key,
                choice=frozen,
                output=output,
                panel=passed,
                queue_review=queue_comparison,
            )
            return dict(decision=decision, measurement=actual, passed=None, comparison=receipt)
        if isinstance(passed, Comparison):
            receipt = learning.submit_comparison(
                state,
                decision_id=key,
                choice=frozen,
                output=output,
                queue_review=queue_comparison,
                **vars(passed),
            )
            return dict(decision=decision, measurement=actual, passed=None, comparison=receipt)
        args = dict(decision_id=key, choice=frozen, passed=passed, output=output)
        if llm is not None and daily_tokens > 0:
            receipt = await learning.record(state, llm, daily_tokens=daily_tokens, **args)
        else:
            receipt = learning.submit(state, **args)
        return dict(decision=decision, measurement=actual, passed=passed, review=receipt)
