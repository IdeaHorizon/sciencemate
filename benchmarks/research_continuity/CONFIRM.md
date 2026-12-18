# New station confirmation

2026-12-18. Frozen before opening new station outcomes. The first 24 USGS sources
demonstrated a lower loss relative to an uninformed agent but trailed a simple
Beta(1,1) smoothed rate. Use all 24 as the archive now. Keep the original
definitions, units, thresholds, seasons and flashiness strata. New eligible
stations follow fresh/real/protocol.json. This is a spatial holdout. Some dates
overlap the second half of the archive. No station independence assumption.

**Probes and calibration.** One identical early contrast per station in all arms.
Use all five possible probes in the historical sample only. For each event,
baseline=(number positive+1)/(independent groups+2), with a group defined by
connected project, lineage or sample. A missing pilot reverts to that baseline.
For each binary pilot branch use two pseudo-observations at that baseline
within the stratum. Choose the largest positive leave-one-group-out Brier
improvement over baseline, requiring at least six groups, two per branch and
equal costs. Tie order follows the original probe menu. If none qualify,
use pulse and baseline. No tuning or refitting on new stations.

**Arms.** Block by station, rotate order. Use the configured DeepSeek with
temperature zero. One call for updated probabilities, a limitation and a
next test. Allow one structural retry with more output budget. Report any
station with invalid response after retry, never use its score to choose a
response. Stop before scoring unless all three arms are complete. Each arm
receives exactly the same pilot even when uninformative.
1. Blind to archive contents.
2. Stratum counts and ranges for each outcome.
3. The same summary plus numeric baseline, pilot branch estimate, branch size,
   and the selector's historical leave-one-out gain. The investigator can
   disagree. Do not show historical project identifiers, reasoning or scores.

Primary: paired mean Brier difference (3 minus 2), averaged over all three
events per station, lower is better. Report harmed projects and reverse flips.
Secondary: 3 minus 1, and all arms versus baseline and the deterministic branch
rule alone. Report null/mixed findings. The blind arm indirectly benefits from
the same probe selection. Treat the diagnosis as out-of-sample only for
stations, not independent replication across time, labs or scientific domains.
Keep all responses, lock all decisions before reading target outcomes.
