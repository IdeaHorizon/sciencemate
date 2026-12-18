# PMEL transfer experiment v1

Fixed before A/B and the test projects. The single KEO 2005 pilot is excluded.

Use the two publicly archived hourly files in sources.json with the SHA-256 checks in ocean.py. Isolate each trial in a new project and session with no shell, no history, no response cache. The model runs via ScienceMate's real run_loop with a restricted numerical harness, metadata lookup and a configurable estimator. Hold model, tool schemas, question, decoding settings (temperature 0), 5-turn bound, 2,048 output tokens/request and 265s wall budget constant. Numerical helpers cannot supply the choice of analysis. The model specifies that choice and submits the scientific result.

1. Train only on PAPA A (2008–12, 1 m) and B (2013–17, 5 m). Run the independent, no-tools curator separately on each. Only accept reviewed procedural evidence with the correct flags, condition, rejection boundary and no prior correlation values. Record the digest. If unusable or incomplete, report the failure. Never expose target responses to the training loop.
2. Test KEO C (2006–10, 1 m), D (2011–15, 5 m), PAPA E (2018–22, 8 m), KEO F (2016–20, 1 m). F changes flag treatment and seasonal adjustment. No prior records should match F. The held-out window is never the input of an example in A or B. All are from one instrument family. E is temporal transfer, C and D also test station transfer. This is an exploratory matched study with shared methods and sources.
3. Compare no additional record, A only, and A+B. Order by project C 0/1/2, D 1/2/0, E 2/0/1, F 0/2/1. Authorized records are given via the project's effective retrieval tool. The test run may not publish back. Compare the benefit of the entire advice path. The design cannot separate the curator's marginal value, skill gain or the effect of background scheduling.
4. A pass requires normal completion, the prescribed QC codes, UTC coverage, elapsed-time pairing and climatology, metadata or eligible evidence, exact sample size, absolute correlation error at most 1e-6 and a nonempty limitation. Check independently by date-keyed dictionaries and Python statistics, with a second implementation for the agent using pandas. Report limitations separately. Preserve interruptions. No replacement of an unsuccessful trial. Report all paired pass indicators, token and tool counts and wall time. Include training and review separately. A small sample cannot support a population-level superiority claim.

Run with the framework Python (3.11+, pandas, numpy, netCDF4), existing runtime LLM configuration, and python -m benchmarks.research_transfer.ocean TASK PREFIX --data INPUT_FOLDER --output NEW_STUDY_ROOT. Use the same study root for all trials. Review proposals from A and B and freeze approved records first. Raw study data are never sent to the model. It sees the task, requested metadata and numerical tool results.

## Additional voluntary retrieval study

Lock the four new windows in on_demand.py before running. Use the approved
source export from skill_study. Recheck it in each recipient on the predefined
recipient suite. For each window compare a fresh empty project and a separate
project with a checked method, using the standard index and load_skill tool.
Only the index changes. Neither arm sees the grading target. The model chooses
the alignment and daily minimum. No manual method loads. The scoped calculator
offers both policies to both arms. Same model, time, sampling and turn limits
as above. Order G cold/index, H index/cold, I index/cold, J cold/index.
Keep all runs including errors. No replacement. Require normal completion,
last calculator call with concurrent alignment, correct minimum and correct
output, exact count, final mean within 1e-6 of the independent reference (null
with no qualified days), and a nonempty limitation. Count index exposure,
actual loads, successful answers, tool calls and logged tokens separately.
Include preparation and independent checks separately from inference. A load
alone cannot establish that it caused the model to select the plan.
