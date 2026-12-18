"""Public daily series and independently indexed three-day forecasts."""

from __future__ import annotations

import csv
import hashlib
import math
import statistics
from collections import defaultdict
from datetime import date, timedelta

import numpy as np
import pandas as pd

from benchmarks.autonomous_research import science

HASH = dict(
    science.HASH,
    north="d7d1f24e7dbcc98a590b5ecb71f94b72cc33fcee31dc523c0b471ef70550ef9a",
    south="0adb68cba7c4cc4533ae95e8d55022caa5b5cc6d5898b3845134dfc6eb17f120",
    bike="e03de4ee4ef4dc376ac6e04bf829673c6269e8eba5c60fa121640fa2f829504f",
)
TASKS = [
    ("papa", 2015, 1, 4),
    ("keo", 2016, 1, 7),
    ("north", 2017, 0, 3),
    ("bike", 2011, 0, 5),
    ("nyc", 1973, 0, 2),
    ("south", 2019, 0, 6),
    ("papa", 2021, 5, 8),
    ("bike", 2012, 0, 4),
    ("keo", 2022, 5, 3),
    ("north", 2023, 0, 9),
]
LABELS = dict(
    papa="PMEL PAPA water temperature (C)",
    keo="PMEL KEO water temperature (C)",
    nyc="NYC daily ozone (ppb)",
    north="Northern sea ice extent (million km2)",
    south="Southern sea ice extent (million km2)",
    bike="Washington DC total daily bike rentals (rides)",
)
METHODS = ["last", "smooth", "weekly"]


def lineage(site):
    # The poles are not two independent replications of the source product.
    return "NSIDC-SeaIceIndex-v4" if site in ("north", "south") else HASH[site]


def data(folder, i):
    site, year, depth, lag = TASKS[i]
    if site in science.HASH:
        science.CASES["study" + str(i)] = (site, year, 1, 12, depth, lag)
        x = science.daily(folder, "study" + str(i))
        y = science.scalar_data(folder, "study" + str(i))
    else:
        bike = site == "bike"
        path = folder / ("hour.csv" if bike else site[0].upper() + "_seaice_extent_daily_v4.0.csv")
        if hashlib.sha256(path.read_bytes()).hexdigest() != HASH[site]:
            raise ValueError("input digest mismatch")
        if bike:
            df = pd.read_csv(path, parse_dates=["dteday"])
            complete = df.groupby("dteday").filter(
                lambda g: len(g) == 24 and set(g.hr) == set(range(24))
            )
            x = complete.groupby("dteday").cnt.sum()
        else:
            df = pd.read_csv(path, skiprows=[1], skipinitialspace=True, usecols=[0, 1, 2, 3, 4])
            df.index = pd.to_datetime(df[["Year", "Month", "Day"]])
            x = df.Extent[(df.Missing == 0) & (df.Extent >= 0)]
        x = x[x.index.year == year].astype(float)
        y = {}
        with path.open() as stream:
            if bike:
                hours = defaultdict(dict)
                for row in csv.DictReader(stream):
                    d = date.fromisoformat(row["dteday"])
                    if d.year == year:
                        hours[d][int(row["hr"])] = int(row["cnt"])
                y = {k: sum(v.values()) for k, v in hours.items() if len(v) == 24}
            else:
                rows = csv.reader(stream)
                next(rows)
                next(rows)
                for row in rows:
                    if int(row[0]) == year and float(row[4]) == 0 and float(row[3]) >= 0:
                        y[date(*map(int, row[:3]))] = float(row[3])
    if (
        x.empty
        or len(x) != len(y)
        or any(not math.isclose(v, y[d.date()], abs_tol=1e-9) for d, v in x.items())
    ):
        raise ValueError("independent daily reconstruction failed")
    return x, y


def forecast(x):
    # At origin t use the latest sample, mean of t-2..t or same weekday as t+3.
    frame = pd.concat([x.shift(-k, freq="D") for k in [0, -1, -2, -4, 3]], axis=1).dropna()
    a, b, c, d, truth = frame.to_numpy().T
    return dict(
        n=len(frame),
        mae={
            m: float(np.mean(np.abs(truth - v)))
            for m, v in zip(METHODS, [a, (a + b + c) / 3, d], strict=True)
        },
    )


def control(y):
    errors = defaultdict(list)
    for target, value in sorted(y.items()):
        try:
            prev, day4, day5, week = (y[target - timedelta(days=k)] for k in (3, 4, 5, 7))
        except KeyError:
            continue
        errors["last"].append(abs(value - prev))
        errors["weekly"].append(abs(value - week))
        errors["smooth"].append(abs(value - statistics.fmean((prev, day4, day5))))
    return dict(n=len(errors["last"]), mae={k: statistics.fmean(v) for k, v in errors.items()})


def audit(folder):
    for i in range(len(TASKS)):
        x, y = data(folder, i)
        a, b = forecast(x), control(y)
        if (
            a["n"] != b["n"]
            or a["n"] < 10
            or not all(math.isclose(a["mae"][m], b["mae"][m], abs_tol=1e-9) for m in METHODS)
        ):
            raise ValueError(f"forecast adapter mismatch {i}")
        for shift in [False, True]:
            lag = TASKS[i][3]
            choice = dict(
                spacing="elapsed",
                index="destination" if shift else "origin",
                fit="none" if shift else "strata",
                reduce="before_root",
            )
            assert science.numbers_ok(
                science.estimate(x, lag, choice), science.reference(y, lag, shift)
            )
        print(i, "crosscheck OK", len(y), a["n"], flush=True)
