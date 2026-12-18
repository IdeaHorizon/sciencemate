"""Four fixed public-data projects for host-bound discovery and blind confirmation.

Read the installed Plotly examples once per load. Neither the projected tables
nor their storage paths are public parts of the instrument. The two confirmation
computations share immutable rows and a decision rule, but no pair counts.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
from bisect import bisect_left, bisect_right, insort
from hashlib import sha256
from importlib.resources import files
from itertools import combinations, groupby
from math import isfinite
from operator import itemgetter

_PINS = {
    "iris": "3b92fa7bbdbf9720fba1c021a6dc0fb7eac0827094bb4045e70c9960582eaab5",
    "tips": "cba42a1384173aafc7b8574f063d48189800f9e4fdc6d9ae0b8f0a2be106fa2a",
    "gapminder": "fa7af7b739ac5a4cdf47e32a085ce74e351bbf5d2ae33890a298b1904afd0dfd",
    "carshare": "a0bbf2c15a87142158e5975719a8ea197ce27bd08430df7c903a3e225aba5cd0",
}
_PROTOCOL = "plotly-concordance-v1"
_RULE = (
    "Choose distinct x and y and a direction. Kendall tau-a = (concordant minus discordant) "
    "/ all unordered pairs, ties contribute zero. Positive requires tau > 0.20, negative "
    "tau < -0.20. Other estimable values refute this bound. Fewer than 20 rows or 20 "
    "untied pairs is unresolved. Descriptive only, no causality or significance test."
)


def _read(name):
    raw = files("plotly").joinpath("package_data", "datasets", name + ".csv.gz").read_bytes()
    if sha256(raw).hexdigest() != _PINS[name]:
        raise ValueError("Plotly data fingerprint mismatch: " + name)
    return list(csv.DictReader(io.StringIO(gzip.decompress(raw).decode("utf-8"))))


def _pairs(points):
    """Direct unordered comparisons. A tie on either coordinate adds no vote."""
    up = down = 0
    for (x, y), (u, v) in combinations(points, 2):
        if x == u or y == v:
            continue
        if (x < u) == (y < v):
            up += 1
        else:
            down += 1
    return up, down


def _sweep(points):
    """Rank each Y against a multiset for strictly smaller X groups only."""
    lower = higher = 0
    history = []
    for _, group in groupby(sorted(points), key=itemgetter(0)):
        ys = [y for _, y in group]
        for y in ys:
            lower += bisect_left(history, y)
            higher += len(history) - bisect_right(history, y)
        for y in ys:
            insort(history, y)
    return lower, higher


def _receipt(phase, spec, n, up, down):
    total = n * (n - 1) // 2
    delta = up - down
    directed = delta if spec["direction"] == "positive" else -delta
    if n < 20 or up + down < 20:
        verdict = "unresolved"
    else:
        verdict = "support" if 5 * directed > total else "refute"
    tau = f"{delta / total:.6f}" if total else "undefined"
    return dict(
        verdict=verdict,
        summary=(
            f"{phase} {spec['x']} vs {spec['y']} ({spec['direction']}), n={n}, "
            f"concordant={up}, discordant={down}, tied={total - up - down}, "
            f"pairs={total}, Kendall tau-a={tau}."
        ),
        method=_PROTOCOL + ". " + _RULE,
    )


def _project(name, domain, question, variables, split, groups):
    tables = [[], []]
    for row in _read(name):
        index = split(row)
        if index is None:
            continue
        values = tuple(float(row[k]) for k in variables)
        if not all(map(isfinite, values)):
            raise ValueError("invalid measurement")
        tables[index].append(values)
    train, blind = map(tuple, tables)
    if min(len(train), len(blind)) < 20:
        raise ValueError("missing study group")
    payload = json.dumps([variables, blind], separators=(",", ":"), allow_nan=False).encode()
    source = sha256(payload).hexdigest()
    scope = dict(dataset="Plotly " + name, population=groups[1], observations=len(blind))
    brief = (
        f"{question} Plotly {name}. Explore {groups[0]} (n={len(train)}), "
        f"then test on {groups[1]} (n={len(blind)}). Variables: {', '.join(variables)}. " + _RULE
    )
    schema = dict(
        type="object",
        additionalProperties=False,
        required=["x", "y", "direction"],
        properties=dict(
            x=dict(type="string", enum=list(variables)),
            y=dict(type="string", enum=list(variables)),
            direction=dict(type="string", enum=["positive", "negative"]),
        ),
    )
    design = dict(
        variables=list(variables),
        schema=schema,
        rule=_RULE,
        discovery=groups[0],
        confirmation=groups[1],
        input_sha256=_PINS[name],
        protocol=_PROTOCOL,
    )

    def validate(spec):
        return (
            type(spec) is dict
            and set(spec) == {"x", "y", "direction"}
            and spec["x"] in variables
            and spec["y"] in variables
            and spec["x"] != spec["y"]
            and spec["direction"] in ("positive", "negative")
        )

    def evaluate(spec, data, phase, count):
        if not validate(spec):
            raise ValueError("inadmissible rank test")
        xy = itemgetter(variables.index(spec["x"]), variables.index(spec["y"]))
        return _receipt(phase, spec, len(data), *count(tuple(map(xy, data))))

    def discover(spec):
        return evaluate(spec, train, "Discovery", _pairs)

    def measure(spec):
        return evaluate(spec, blind, "Confirmation", _pairs)

    def reference(spec):
        return evaluate(spec, blind, "Confirmation", _sweep)

    return dict(
        id=name,
        domain=domain,
        lineage="plotly-" + name,
        source=source,
        scope=scope,
        protocol=_PROTOCOL,
        mode="observation",
        brief=brief,
        design=design,
        validate=validate,
        discover=discover,
        measure=measure,
        reference=reference,
    )


def load():
    """Return four isolated instruments, in a fixed order, or fail the whole load."""
    # One cross-section avoids repeated countries. The name is used for uniqueness
    # only because the source has non-unique numeric and alpha country codes.
    countries = set()

    def region(row):
        if row["year"] != "2007" or row["continent"] not in ("Europe", "Africa"):
            return None
        if row["country"] in countries:
            raise ValueError("repeated country")
        countries.add(row["country"])
        return int(row["continent"] == "Africa")

    def district(row):
        # Peak hour is circular. A larger deviation denotes a peak farther from noon.
        row["hours_from_noon"] = abs(int(row["peak_hour"]) - 12)
        return int(float(row["centroid_lat"]) >= 45.5)

    return [
        _project(
            "iris",
            "botany",
            "Investigate flower morphology across species.",
            ("sepal_length", "sepal_width", "petal_length", "petal_width"),
            lambda r: {"versicolor": 0, "virginica": 1}.get(r["species"]),
            ("versicolor flowers", "virginica flowers"),
        ),
        _project(
            "tips",
            "hospitality",
            "Investigate restaurant transactions across meal periods.",
            ("total_bill", "size", "tip"),
            lambda r: {"Lunch": 0, "Dinner": 1}[r["time"]],
            ("lunch bills", "dinner bills"),
        ),
        _project(
            "gapminder",
            "demography",
            "Explore country-level patterns. GDP per capita divides GDP by population.",
            ("pop", "lifeExp", "gdpPercap"),
            region,
            ("European countries in 2007", "African countries in 2007"),
        ),
        _project(
            "carshare",
            "urban mobility",
            "Study city usage. hours_from_noon is absolute peak-hour distance from 12.",
            ("centroid_lon", "car_hours", "hours_from_noon"),
            district,
            ("zones below latitude 45.5", "zones at or above latitude 45.5"),
        ),
    ]
