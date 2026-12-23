---
name: scheduler-longrun
description: |
  Submit, monitor, recover, and deliver managed scheduler or long-running
  Experiment work. Use before scheduler submission, for known long work, or
  immediately after a synchronous timeout.
applies_when:
  - Work needs scheduler resources, outlives a synchronous call, or has timed out
  - An external job must be observed, cancelled, recovered, or handed off
tools_used:
  - discover_resources
  - recommend_resources
  - submit_job
  - check_external_job_health
  - wait_for_external_job
  - finish
  - cancel_job
expected_outcome: A managed job with declared resources, health checks, terminal evidence, and closure
status: validated
---

# Managed Scheduler and Long Run

1. Use current resource discovery/recommendation when choosing how to submit;
   refresh relevant facts when the environment or requirements change. Keep cwd
   and outputs within the actual authorized boundaries, following the existing
   tool path coordinates. Reuse framework-assigned paths; this skill neither
   requires declaring internal path roles nor expands write permissions.
   For managed work, record stage, estimated duration and its basis, resource request,
   output paths, and a shell-free health check: progress paths, completion paths,
   error patterns, polling interval, and stall limit.
   For multi-rank MPI, reuse matching communication evidence. If missing or
   multiple processes report rank 0 of 1, use the two-rank check in `hpc-build`
   on the same target. Verify the real application's rank count and outputs.
2. Submit only through `submit_job`. Do not use `nohup`, `setsid`, shell `&`,
   `disown`, bare scheduler commands, manual `ps` loops, or bare `kill` for a
   managed job. A synchronous timeout is an observation, not an instruction to
   submit again: distinguish long work from blocked input/I/O or a failed step.
   Inspect the existing execution and termination facts first; if effects are
   still open or termination is uncertain, use the supported observation,
   cancellation or handoff path instead of starting a duplicate. Independent
   read-only diagnosis remains available. When a retry is safe, choose bounded
   synchronous execution or managed work according to
   the actual need and supported limits, not merely a larger timeout. If the
   needed managed entry is unavailable, report the capability gap; do not
   bypass it with bare shell submission.
3. After submission, verify job identity and output location. An estimate is not
   an authorized walltime or cancellation deadline. While work is progressing
   within actual limits, continue `wait_for_external_job`, even when it takes
   longer than estimated; revise the estimate from observed work and costs.
   Quiet logs alone do not prove a stall. Use `check_external_job_health` and
   available scheduler, stage, progress and error evidence to distinguish quiet
   computation, queueing, I/O wait and failure; missing observations remain unknown.
   A health warning calls for diagnosis, not automatic cancellation or duplication.
4. User stop, an applicable authorized limit, a real failure or confirmed stall
   can justify managed cancellation; elapsed time
   exceeding a guess alone cannot. For a justified replacement, cancel the original
   through `cancel_job` and verify termination before resubmitting; preserve its
   outputs and reason. If the session must end, follow the actual supported handoff
   or cancellation path. A saved job ID does not prove ownership transferred or
   guarantee background monitoring. Report unavailable handoff and unknown
   termination honestly with the actual lifecycle owner and next action; do not
   claim success or invent a transfer. At termination, inspect exit evidence and
   outputs; the framework records the scheduler's terminal facts.
5. Read the scheduler's terminal-state facts before interpreting `State` /
   `ExitCode` (Slurm) or `job_state` / `Exit_status` (PBS Pro, Torque). They are
   assets of this skill, each fact with its official source and the cases in
   which it lies: `references/slurm-terminal-facts.md` and
   `references/pbs-torque-terminal-facts.md` (fetch with
   `load_skill(name='scheduler-longrun', asset='<path>')`). The runtime points
   at the right file once per job when a managed job reaches `terminal`. A zero
   low byte in the exit code never proves success on its own; the tool's
   `terminal_evidence` describes job termination; task results still need their
   applicable output checks.

This skill governs execution supervision only. It does not change the task,
scientific requirements, authorized limits or physical lifecycle ownership.
Deliver available results and remaining work honestly; `finish` is optional for
structured verification and reports, not permission to end a session.
