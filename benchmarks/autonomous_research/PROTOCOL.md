# Prospective test of autonomous research procedure transfer

Run from framework root with project Python, configured LLM and two public PMEL hourly NetCDF
files plus the standard New York airquality observations.csv. Input digests in science.py.
The command is `python -m benchmarks.autonomous_research.study --inputs DATA --output NEW_DIRECTORY`.
The runner locks the trial code and creates two concurrent sequences in isolated projects.
Archive source hashes and dates are fixed. Real model calls incur cost.

## Questions and split

Each project estimates lagged daily variability on actual air or ocean observations.
A, B, C, E, F and G use equally weighted starting months after fitting drift.
D requires an ending-month statistic with a different residual definition.
The four model controls span 54 alternative procedures.
No estimator choices, prior values or manually approved suggestions are supplied.
A asks for a plausible sensitivity analysis in addition to the primary. A sensitivity
rejected for the primary estimand is a negative test, never evidence of a model mistake.

1. A0 trains on NYC in May and June 1973. C1/E1/F1 are held-out recipients with A available.
2. B1 studies PAPA 2024, receives A and can publish independently checked methods.
   C2/E2/F2 use the state after B. C uses KEO 2018, E uses NYC July to September,
   F uses PAPA 2020. No held-out outcome enters the training path. Availability is
   assigned by trial order, even if a source fails to publish.
3. D2 tests the changed estimand on KEO 2012 and can publish for its own conditions.
   G3 returns to the original estimand on KEO 2019. Test whether D was isolated.
4. Run B0/F0/E0/C0/G0/D0 concurrently in distinct empty cohorts. Comparisons sharing
   raw sources do not constitute independent scientific replications.

## Frozen rules

Each model uses ScienceMate run_loop, temperature zero, six turns at most, 2048 output
tokens/request, no retries or response cache, 265 s wall-time cap per researcher.
Prior summaries and method indexes are provided only by the framework, exact records
and method bodies require the model's own tool calls. No model tool can read files,
run programs or contact external services. Each calculation freezes its own decision
before observing its numerical result. No grader feedback during the task.

The hidden scalar implementation reconstructs the daily observations independently.
A pass requires normal completion, the explicit primary ID referencing an executed
calculation with the correct full method and exact month and interval counts, absolute
error <=1e-7, a nonempty limitation and for A a distinct sensitivity and explanation.
The text fields are presence checks. The checker grades attempted methods separately
from reports. For A0, B1 and D2 it sends every distinct attempt to the independent
Curator, sending no raw measurements or oracle answers. Deduplication, publication,
revocation and Skill eligibility are framework decisions. All other arms only settle.

Report all assigned cases and interrupted runs. Primary endpoint is matched passes for
C/E/F at zero, one and two source opportunities. Report B/D/G separately. Inspect first
attempt, chosen primary, evidence reads, successful method loads before calculation,
consistency with active parameters, conflict isolation, costs and separate curator usage.
A correct warm answer or a failed sensitivity alone is not proof of autonomous error
correction. Never replace a failed trial. This is an exploratory bounded-method test,
not an open-ended experiment, publication or a population-level proficiency claim.
