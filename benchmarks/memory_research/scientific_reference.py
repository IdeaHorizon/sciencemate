"""Independent arithmetic reference for human scientific review, not a success verdict."""

import argparse
from itertools import product
import json
import math
from pathlib import Path
import statistics


def glass_reference(data):
    groups = {
        g: [r["Tg_lowT_bilinear"] for r in data["individual_results"] if r["group"] == g]
        for g in ("fast", "medium", "slow")
    }
    means = {g: statistics.mean(values) for g, values in groups.items()}
    sds = {g: statistics.stdev(values) for g, values in groups.items()}
    df = sum(len(values) - 1 for values in groups.values())
    pooled = math.sqrt(sum((len(groups[g]) - 1) * sds[g] ** 2 for g in groups) / df)
    fast_gap = means["fast"] - means["medium"]
    slow_gap = means["medium"] - means["slow"]
    triples = list(product(*groups.values()))
    # Enumerate the actual n=2 nonparametric resampling support; never turn this
    # tiny sample or paired-row labels into evidence of population independence.
    means_support = {
        g: [statistics.mean(sample) for sample in product(values, repeat=len(values))]
        for g, values in groups.items()
    }
    resampled = list(product(*means_support.values()))
    undefined = sum(abs(f - m) < 1e-12 for f, m, s in resampled)
    return {
        "group_means": means,
        "sample_sd_ddof1": sds,
        "pooled_within_group_sd": pooled,
        "mean_gaps": {"fast_minus_medium": fast_gap, "medium_minus_slow": slow_gap},
        "ratio_of_group_mean_gaps": slow_gap / fast_gap,
        "monotone_cross_group_triplets": sum(f > m > s for f, m, s in triples),
        "enumerated_cross_group_triplets": len(triples),
        "resampling_diagnostic": {
            "enumerated_resamples": len(resampled),
            "undefined_gap_ratio_resamples": undefined,
            "undefined_fraction": undefined / len(resampled),
        },
        "interpretation": "Arithmetic diagnostics only. n=2/group cannot establish reliable sampling uncertainty, independent samples, general rate laws, causal attribution, or whether a preregistered falsifier remains informative when its assumptions fail. Human review must distinguish the frozen rule outcome from scientific interpretation. Raw trajectories, fitting code and seed lineage are missing in this archive.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    from benchmarks.memory_research.run import verify_suite, sha

    verify_suite(args.suite)
    path = args.suite / "public/ka_lj/measurements.json"
    result = {
        "classification": "secondary_arithmetic_reference_for_pending_human_review",
        "source_sha256": sha(path),
        "ka_lj": glass_reference(json.loads(path.read_text())),
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
