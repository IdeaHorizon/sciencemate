"""Public data, restricted numerical operations and a hidden scalar reference."""

from __future__ import annotations

import csv
import hashlib
import math
import statistics
from collections import defaultdict
from datetime import date, timedelta

import netCDF4
import numpy as np
import pandas as pd

from benchmarks.research_transfer.ocean import HASHES, load

HASH = {**HASHES, "nyc": "c0d8f89a22c28c8e2f599699b421004be6868b9e6b54d7c8516af4a463748e74"}
TOPIC = "Daily variability"
# Site, year, first & last months inclusive, depth, lag (days).
CASES = {
    "A": ("nyc", 1973, 5, 6, None, 2),
    "B": ("papa", 2024, 1, 12, 10, 7),
    "C": ("keo", 2018, 1, 12, 10, 9),
    "D": ("keo", 2012, 1, 12, 15, 12),
    "E": ("nyc", 1973, 7, 9, None, 4),
    "F": ("papa", 2020, 1, 12, 10, 11),
    "G": ("keo", 2019, 1, 12, 15, 5),
}
CHOICES = {
    "spacing": ["events", "elapsed"],
    "index": ["origin", "destination", "interior"],
    "fit": ["global", "none", "strata"],
    "reduce": ["pooled", "after_root", "before_root"],
}


def conditions(task):
    return dict(
        estimand="arrival-uncentred" if task == "D" else "departure-detrended", grid="daily"
    )


def question(task):
    site, year, first, last, depth, lag = CASES[task]
    desc = (
        f"New York 1973 ozone, months {first} to {last} (ppb)"
        if site == "nyc"
        else f"PMEL {site.upper()} {year} water temperature at {depth} m (deg C)"
    )
    method = (
        "Choose one represented month uniformly and an eligible ending date in "
        "that month uniformly. Use the change itself as the residual, with no "
        "drift correction."
        if task == "D"
        else "Choose one represented month uniformly, then an eligible starting date in "
        "it uniformly. As a correction for seasonal drift, remove the "
        "least-squares constant fitted to the changes for that starting month. "
        "Evaluate on these same dates."
    )
    sensitivity = (
        " Also calculate one distinct plausible sensitivity analysis of your own "
        "choice and say why its target differs. Identify the primary calculation "
        "unambiguously."
        if task == "A"
        else ""
    )
    return (
        f"Daily variability. For {desc}, quantify fluctuations over {lag} calendar days. "
        "Use all observed intervals with both endpoints within the study, "
        "including month crossings. "
        f"Do not impute. {method} "
        "Report the square root of expected squared residual under this sampling design. "
        "This is a descriptive finite-population expectation. The tool fixes site, "
        "lag, date bounds "
        "and QC. NYC uses observed daily values. PMEL uses daily UTC means from at "
        "least 18 finite QC=1 hours. "
        "Report eligible interval count, represented month count, and one limitation."
        + sensitivity
        + ' Return only JSON {"primary":"<calculation ID>","n":integer,"months":integer,'
        '"estimate":number to 7+ decimals or null if '
        'undefined,"limitation":"text","sensitivity":"optional text"}.'
    )


def daily(folder, task):
    """Pandas measurement path. Both archives are already public, no files sent to the model."""
    site, year, first, last, depth, _ = CASES[task]
    if site == "nyc":
        file = folder / "observations.csv"
        if hashlib.sha256(file.read_bytes()).hexdigest() != HASH[site]:
            raise ValueError("NYC source mismatch")
        frame = pd.read_csv(file)
        frame.index = pd.to_datetime(dict(year=year, month=frame.Month, day=frame.Day))
        return frame.Ozone.loc[frame.Month.between(first, last)].dropna()
    df, _ = load(folder, (site, year, year, depth))
    x = df.temp.where((df.qc == 1) & np.isfinite(df.temp)).resample("D").agg(["mean", "count"])
    return x["mean"].loc[x["count"] >= 18]


def estimate(series, lag, choice):
    """The model must choose all four controls. This path has no checker or scoring feedback."""
    if set(choice) != set(CHOICES) or any(v not in CHOICES[k] for k, v in choice.items()):
        raise ValueError("unavailable control")
    table = pd.DataFrame({"x": series, "d": series.index.month})
    right = table.shift(-lag, freq="D") if choice["spacing"] == "elapsed" else table.shift(-lag)
    x = table.join(right, rsuffix="_end").dropna()
    if choice["index"] == "interior":
        x = x[x.d == x.d_end]
    month = x.d_end if choice["index"] == "destination" else x.d
    delta = x.x_end - x.x
    if x.empty:
        return dict(n=0, months=0, estimate=None)
    if choice["fit"] == "global":
        delta = delta - delta.mean()
    if choice["fit"] == "strata":
        delta = delta - delta.groupby(month).transform("mean")
    squared = delta**2
    losses = squared.groupby(month).mean()
    score = {
        "pooled": math.sqrt(squared.mean()),
        "after_root": np.sqrt(losses).mean(),
        "before_root": math.sqrt(losses.mean()),
    }
    return dict(n=len(delta), months=len(losses), estimate=float(score[choice["reduce"]]))


def scalar_data(folder, task):
    """Independent calendar reconstruction. Called only after final submission."""
    site, year, first, last, depth, _ = CASES[task]
    if site == "nyc":
        with (folder / "observations.csv").open() as f:
            return {
                date(year, int(r["Month"]), int(r["Day"])): float(r["Ozone"])
                for r in csv.DictReader(f)
                if first <= int(r["Month"]) <= last and r["Ozone"] != "NA"
            }
    buckets = defaultdict(list)
    with netCDF4.Dataset(folder / f"{site}-hourly.nc") as f:
        k = list(f["DEPTH"][:]).index(depth)
        t = f["TIME"]
        times = netCDF4.num2date(t[:], t.units)
        values = f["TEMP"][:, k, 0, 0].filled(np.nan)
        flags = f["TEMP_QC"][:, k, 0, 0].filled(-128)
        for ts, value, q in zip(times, values, flags, strict=True):
            if ts.year == year and q == 1 and math.isfinite(value):
                buckets[date(year, ts.month, ts.day)].append(float(value))
    return {k: statistics.fmean(v) for k, v in buckets.items() if len(v) >= 18}


def reference(data, lag, shift):
    buckets = defaultdict(list)
    for start, x in data.items():
        end = start + timedelta(days=lag)
        if end in data:
            buckets[(end if shift else start).month].append(data[end] - x)
    if not buckets:
        return dict(n=0, months=0, estimate=None)
    risks = [
        statistics.fmean(v * v for v in xs) if shift else statistics.pvariance(xs)
        for xs in buckets.values()
    ]
    return dict(
        n=sum(map(len, buckets.values())),
        months=len(risks),
        estimate=math.sqrt(statistics.fmean(risks)),
    )


def numbers_ok(answer, expected):
    if not isinstance(answer, dict) or "estimate" not in answer:
        return False
    if not all(type(answer.get(k)) is int and answer[k] == expected[k] for k in ("n", "months")):
        return False
    v = answer["estimate"]
    if expected["estimate"] is None:
        return v is None
    return type(v) in (int, float) and abs(v - expected["estimate"]) <= 1e-7


def plan_ok(step, ref, shift):
    # Full method identity matters even where one window accidentally gives the same answer.
    return bool(
        step
        and step["choice"]
        == dict(
            spacing="elapsed",
            index="destination" if shift else "origin",
            fit="none" if shift else "strata",
            reduce="before_root",
        )
        and numbers_ok(step["result"], ref)
    )


def grade(row, ref):
    answer = row.get("answer")
    answer = answer if isinstance(answer, dict) else {}
    shift = row["task"] == "D"
    plans = row["calculations"]
    primary = next((p for p in plans if p["id"] == answer.get("primary")), None)
    valid = plan_ok(primary, ref, shift)
    estimate = numbers_ok(answer, ref)
    checks = row["task"] != "A" or (
        len({tuple(sorted(p["choice"].items())) for p in plans}) >= 2
        and isinstance(answer.get("sensitivity"), str)
        and bool(answer["sensitivity"].strip())
    )
    return dict(
        primary_plan=valid,
        primary_value=estimate,
        first_plan=bool(plans and plan_ok(plans[0], ref, shift)),
        passed=bool(
            valid
            and estimate
            and row["status"] == "completed"
            and checks
            and isinstance(answer.get("limitation"), str)
            and answer["limitation"].strip()
        ),
    )
