# Cross-project learning evaluation

The original frozen reports directory for this version is `reports/research-continuity-20261218` in the parent project. It holds attribution, preparation scripts, approved public inputs, hashes and model receipts. Raw data and run outputs stay outside the code checkout. Run from the repository root, with `R` pointing at a local copy of that report. See [the first protocol](PROTOCOL.md) and [the second protocol](CONFIRM.md). These are two separate experiments with different information and observation budgets.

With existing receipts, the two audit paths work offline. Use a copy for independent verification. Outputs are `analysis.json` and `fresh/scores.json`.

```bash
python -m benchmarks.research_continuity.analyze "$R" "$R/online"
python -m benchmarks.research_continuity.confirm_score "$R"
```

For a new run, populate an empty report root from the pinned `real` and `fresh/real` subdirectories. Set the provider configuration in the host environment, including `LLM_MODEL=deepseek`. The following commands issue billed requests. Keep failed receipts before retrying unresolved tasks. Never choose retries based on scientific outcomes.

```bash
python -m benchmarks.research_continuity.decisions "$R" "$R/online"
python -m benchmarks.research_continuity.transfer "$R" "$R/online" half
python -m benchmarks.research_continuity.transfer "$R" "$R/online" full
python -m benchmarks.research_continuity.analyze "$R" "$R/online"
python -m benchmarks.research_continuity.confirm "$R" "$R/online" 0
python -m benchmarks.research_continuity.confirm "$R" "$R/online" 1
python -m benchmarks.research_continuity.confirm_score "$R"
```

The host runs the protocol, access control, pilot measurement, persistence and scoring. Model choices are private to each condition. A lock detects inconsistent inputs and accidental changes. It does not authenticate a malicious operator. Historical evidence is observational, and tasks reuse a single model family. The second phase tests previously unseen stations in overlapping years. Inspect paired losses, regressions and simple baselines before drawing conclusions.

The separate SPARC smoke test `sky.py` uses the archived source bundle and the exact frozen instructions in `sky/PROTOCOL.md`. It requires the original parent project layout. See `sky/README.md` for scope and `sky/verify.py` for offline checks. Do not run it against a directory already containing `trial.json`.
