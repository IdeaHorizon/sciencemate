"""Open observational questions, site-aware splits, no model-generated Python.

build() is the offline data preparation step. During discovery call cases() and
probe() only. Reserve confirm() for a host that has frozen the submitted spec.
"""

from __future__ import annotations

import json
import math
import zipfile
from collections import Counter
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from statistics import correlation

_VERSION = "empirical-1"
# Archive source and all transformations are frozen before the first research request.
_RAW = {
    "airfoil.zip": "5c7767ba53ad827d3f48ba1eb9434117f4892df8f10bc4c99e118a9e8a7ae07c",
    "SPARC_Lelli2016c.mrt": "5aa0501f6b0d881fa579030e315e7b5b6ef561a5bd3a07472f9929c7e5728243",
    "manifest.json": "e1a4d630aedc23a4a63f21c458155f15441fcf8beb060adfafbf9b3e6b016d0b",
    "keo-hourly.nc": "70ef4583f6808f4ba984d7982f8bc9ff9a51b2ec58d6c98213c7046ad560ac80",
    "papa-hourly.nc": "000e94c10a2a8daf09b29d93ab53888b3a46094ac348f666ef789bcc81f0acc4",
}
_LOCK = "a2d26f05463aec9003d8e0f5e43cd956e6d803767d5ca353c6222872a1b373ba"
_DOMAINS = {
    "astro": "astronomy",
    "acoustics": "acoustics",
    "hydro": "hydrology",
    "ocean": "oceanography",
}
_INPUTS = {
    "astro": ["radius", "disk", "luminosity", "distance", "inclination", "type"],
    "acoustics": ["frequency", "angle", "chord", "speed", "thickness"],
    "hydro": ["level", "change", "span", "summer"],
    "ocean": ["surface", "deep", "change", "summer"],
}
_OUTPUTS = {
    "astro": ["velocity", "gas"],
    "acoustics": ["sound"],
    "hydro": ["next_level", "next_change", "next_span"],
    "ocean": ["stratification", "next_change", "next_span"],
}
# Fixed comparators, not chosen after consulting holdout effects.
_ANCHORS = {
    "astro": ("radius", "velocity", "positive"),
    "acoustics": ("frequency", "sound", "negative"),
    "hydro": ("span", "next_change", "negative"),
    "ocean": ("change", "stratification", "positive"),
}
_CHORDS = ((0.0254, 0.0508), (0.1016, 0.1524), (0.2286, 0.3048))
_MOORINGS = (("papa", 2014), ("keo", 2017), ("papa", 2022))
_STATIONS = ("dev01", "dev02", "dev03")
_PROMPT = (
    " Choose an association to investigate and consider a competing explanation. "
    "Rank uses Spearman rho. Split compares Y in high vs low X using P(higher) minus P(lower). "
    "Bend is high-X rho minus low-X rho. Cuts nearly halve counts without splitting ties. "
    "Optional by splits on a different X field first and averages the two effects equally. "
    "Support means effect > 0.15 for positive or < -0.15 for negative. "
    "Other estimable results refute that specific bound. Small or undefined tests are unresolved. "
    "No significance or causal claims."
)


def _schema(group):
    def enum(options):
        return {"type": "string", "enum": list(options)}

    props = dict(
        x=enum(_INPUTS[group]),
        y=enum(_OUTPUTS[group]),
        stat=enum(("rank", "split", "bend")),
        by=enum(["none", *_INPUTS[group]]),
        direction=enum(("positive", "negative")),
    )
    props["by"]["description"] = (
        "Use none for pooled analysis or an input other than x for stratification."
    )
    return dict(type="object", properties=props, required=list(props), additionalProperties=False)


def _digest(payload):
    return sha256(payload).hexdigest()


def _read(path, expected):
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ValueError("missing empirical input") from error
    if _digest(raw) != expected:
        raise ValueError("empirical input changed")
    return raw


def _encode(value):
    return (
        json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode()


def _astronomy(folder):
    path = folder / "extra" / "SPARC_Lelli2016c.mrt"
    table = _read(path, _RAW[path.name]).decode("ascii").splitlines()[-175:]
    # Keep every connected set of catalog references together, even across projects.
    families = []
    seen = set()
    for line in table:
        row = line.split()
        if len(row) != 19 or row[0] in seen:
            raise ValueError("catalog format")
        seen.add(row[0])
        if float(row[15]) <= 0:
            continue
        record = dict(
            zip(
                [*_INPUTS["astro"], *_OUTPUTS["astro"]],
                [float(row[j]) for j in (9, 11, 7, 2, 5, 1, 15, 13)],
                strict=True,
            )
        )
        refs = set(row[18].split(","))
        objects = {row[0]: record}
        for old, entries in families[:]:
            if refs.intersection(old):
                refs.update(old)
                objects.update(entries)
                families.remove((old, entries))
        families.append((refs, objects))
    groups = sorted(families, key=lambda t: (-len(t[1]), sorted(t[0])))
    other = [{} for _ in range(3)]
    for _, rows in groups[3:]:
        min(other, key=len).update(rows)
    for (refs, entries), blind in zip(groups[:3], other, strict=True):
        tag = sorted(refs)[0]
        yield (
            "SPARC-" + tag,
            "Explore which properties of disk galaxies might travel across observing studies. "
            "SPARC 3.6 micron catalog, one galaxy per row, nonzero reported velocity only. "
            f"Discovery uses the {tag} reference family. Confirmation uses "
            "other galaxies and disjoint references. "
            "Inputs are effective radius and disk scale length (radius, disk in kpc), luminosity "
            "(billion solar), distance (Mpc), inclination (deg), numeric Hubble type. "
            "Outcomes are flat rotation velocity (km/s) and neutral "
            "hydrogen gas mass (billion solar masses). "
            "Watch shared distance dependencies, selection and study heterogeneity.",
            entries,
            blind,
        )


def _acoustics(folder):
    from io import BytesIO

    path = folder / "fit" / "airfoil.zip"
    with zipfile.ZipFile(BytesIO(_read(path, _RAW[path.name]))) as archive:
        table = archive.read("airfoil_self_noise.dat").decode("ascii").splitlines()
    if len(table) != 1503:
        raise ValueError("unexpected number of tunnel records")
    for chords in _CHORDS:
        discovery, confirmation = {}, {}
        for j, line in enumerate(table):
            frequency, angle, chord, speed, thickness, sound = map(float, line.split())
            if chord not in chords:
                continue
            if speed not in {31.7, 39.6, 55.5, 71.3}:
                raise ValueError("unexpected speed")
            rows = discovery if speed < 50 else confirmation
            rows[f"row{j}"] = dict(
                frequency=frequency,
                angle=angle,
                chord=chord,
                speed=speed,
                thickness=thickness,
                sound=sound,
            )
        yield (
            "UCI-airfoil-" + str(chords[0]),
            "Investigate structure in NACA 0012 wind-tunnel noise that "
            "might transfer to higher flow speeds. "
            f"UCI Airfoil Self-Noise, chord lengths {chords[0]} and {chords[1]} m. "
            "One frequency (Hz) per row, angle of attack (deg), chord (m), "
            "free-stream speed (m/s), "
            "displacement thickness (m) and scaled sound pressure level (sound in dB). "
            "Discovery at 31.7 and 39.6 m/s, confirmation at 55.5 and 71.3 m/s. "
            "Frequencies within each spectrum are dependent. Speed strata "
            "are relative to each phase.",
            discovery,
            confirmation,
        )


def _hydrology(folder):
    from benchmarks.research_continuity import real_data

    source = json.loads(_read(folder / "manifest.json", _RAW["manifest.json"]))

    def blocks(case, meta, phase):
        values = real_data._canonical(folder, case, meta, phase)
        first, agency = real_data._agency(folder, case, meta, phase)
        if len(values) != len(agency) or any(
            values[date.fromordinal(first + j)] != value for j, value in enumerate(agency)
        ):
            raise ValueError("flow series disagrees")
        rows = {}
        for i in range(0, len(agency) - 13, 14):
            left = agency[i : i + 7]
            right = agency[i + 7 : i + 14]
            day = date.fromordinal(first + i)
            rows[meta["site"] + ":" + day.isoformat()] = dict(
                level=float(sum(left) / 7),
                change=float(left[-1] - left[0]),
                span=float(max(left) - min(left)),
                summer=-abs(day.timetuple().tm_yday - 182),
                next_level=float(sum(right) / 7),
                next_change=float(right[-1] - right[0]),
                next_span=float(max(right) - min(right)),
            )
        return rows

    for case in _STATIONS:
        meta = source[case]
        yield (
            "USGS-" + meta["site"],
            f"Investigate river-flow persistence or reversal at USGS {meta['site']}. "
            "Approved daily mean flow (cubic feet/s). Nonoverlapping 14-day "
            "blocks, first 7 days give "
            "level (mean), change (last minus first) and span (max minus min). "
            "summer is minus absolute distance from day 182 at block start. "
            "Outcomes are next_level, next_change and next_span in the second 7 days. "
            "Discovery 2013–2015, confirm 2018–2019. Serial dependence, "
            "season and operations may confound.",
            blocks(case, meta, "fit"),
            blocks(case, meta, "final"),
        )


def _ocean(folder):
    import netCDF4
    import numpy as np

    for station, year in _MOORINGS:
        path = folder / f"{station}-hourly.nc"
        _read(path, _RAW[path.name])
        with netCDF4.Dataset(path) as ds:
            time = ds["TIME"]
            depths = list(ds["DEPTH"][:])
            positions = [depths.index(n) for n in (1, 20)]
            if not time.units.startswith("days since 1950-01-01T00:00:00"):
                raise ValueError("unknown clock")
            start = (date(year, 1, 1) - date(1950, 1, 1)).days
            stop = (date(year + 2, 1, 1) - date(1950, 1, 1)).days
            first = int(round(float(time[0]) * 24))
            index = slice(start * 24 - first, stop * 24 - first)
            times = np.asarray(time[index])
            if not np.array_equal(times * 24, np.arange(start * 24, stop * 24)):
                raise ValueError("unknown hourly axis")
            samples = ds["TEMP"][index, positions, 0, 0].filled(np.nan)
            flags = ds["TEMP_QC"][index, positions, 0, 0].filled(-1)
        discovery, confirmation = {}, {}
        for d in range(stop - start):
            ts = date(year, 1, 1) + timedelta(days=d)
            readings = samples[d * 24 : (d + 1) * 24].astype(float)
            valid = (flags[d * 24 : (d + 1) * 24] == 1).all(axis=1) & np.isfinite(readings).all(
                axis=1
            )
            halves = [readings[:12][valid[:12]], readings[12:][valid[12:]]]
            if min(map(len, halves)) < 8:
                continue
            upper, lower = halves[0].T
            a, b = halves[1].T
            pool = discovery if ts.year == year else confirmation
            pool[station + ":" + ts.isoformat()] = dict(
                surface=float(upper.mean()),
                deep=float(lower.mean()),
                change=float(upper[-1] - upper[0]),
                summer=-abs(ts.timetuple().tm_yday - 182),
                stratification=float((a - b).mean()),
                next_change=float(a[-1] - a[0]),
                next_span=float(a.max() - a.min()),
            )
        yield (
            "PMEL-" + station,
            f"Investigate upper-ocean temperature structure at PMEL {station.upper()}. "
            f"UTC days in {year}, confirm the following year. Each UTC half-day needs >=8 paired "
            "hourly temperatures at 1 and 20 m with QC=1. Measurements in degrees C. "
            "First half gives surface (1 m mean), deep (20 m mean), change "
            "(last minus first at 1 m). "
            "summer is minus absolute distance from day 182. Second half gives stratification "
            "(mean 1 m minus 20 m), next_change and next_span (range) at 1 m. "
            "Watch seasonal confounding, serial dependence and missing periods.",
            discovery,
            confirmation,
        )


def build(folder: Path, *, root=None):
    """Offline extraction. Read local research archives and write content-addressed partitions."""
    folder = Path(folder).resolve()
    project = Path(root).resolve() if root else folder.parents[3]
    archives = project / "reports"
    studies = archives / "scientific-judgment-20261218"
    data = {
        "astro": _astronomy(studies),
        "acoustics": _acoustics(studies),
        "hydro": _hydrology(archives / "research-continuity-20261218" / "real"),
        "ocean": _ocean(
            project / "deliverables" / "科研项目-简短委托-20261213" / "inputs" / "ocean-memory"
        ),
    }
    manifest = dict(version=_VERSION, raw=_RAW, cases=[])
    content = {}
    used = set()
    for number in range(1, 4):
        for group, source in data.items():
            lineage, text, explore, hidden = next(source)
            cid = group + str(number)
            x, y, direction = _ANCHORS[group]
            public = dict(
                id=cid,
                domain=_DOMAINS[group],
                lineage=lineage,
                brief=text + _PROMPT,
                schema=_schema(group),
                anchor=dict(x=x, y=y, stat="rank", by="none", direction=direction),
            )
            meta = dict(public=public)
            for split, rows in (("probe", explore), ("confirm", hidden)):
                if len(rows) < 12 or used.intersection(rows):
                    raise ValueError("insufficient data or sample reused")
                used.update(rows)
                expected = set(_INPUTS[group] + _OUTPUTS[group])
                if any(row.keys() != expected for row in rows.values()):
                    raise ValueError("invalid extracted columns")
                payload = _encode(dict(id=cid, phase=split, rows=rows))
                content[folder / split / (cid + ".json")] = payload
                meta[split] = dict(n=len(rows), sha256=_digest(payload))
            manifest["cases"].append(meta)
    raw = _encode(manifest)
    if _digest(raw) != _LOCK:
        raise ValueError("unexpected extracted archive")
    content[folder / "manifest.json"] = raw
    for path, payload in content.items():
        if path.exists() and path.read_bytes() != payload:
            raise ValueError("refusing to replace another archive")
    for path, payload in content.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("xb") as out:
                out.write(payload)
    return _digest(raw)


def _index(folder):
    return json.loads(_read(Path(folder) / "manifest.json", _LOCK))["cases"]


def cases(folder: Path) -> list[dict]:
    """Public instructions only. Never reads even one confirmation row."""
    return [item["public"] for item in _index(folder)]


def _validate(schema, spec):
    if (
        not isinstance(spec, dict)
        or spec.keys() != schema["properties"].keys()
        or any(
            not isinstance(value, str) or value not in schema["properties"][key]["enum"]
            for key, value in spec.items()
        )
        or spec["x"] == spec["by"]
    ):
        raise ValueError(
            "supply x, y, stat, direction and by from the schema; by must differ from x"
        )


def _groups(rows, column):
    # Strict boundary nearest a median split. If equally close, take the lower boundary.
    if column == "none":
        return [rows]
    ordered = sorted(rows, key=lambda r: r[column])
    size = len(rows)
    possible = [i for i in range(1, size) if ordered[i - 1][column] < ordered[i][column]]
    cut = min(possible, key=lambda i: abs(2 * i - size), default=size)
    return [ordered[:cut], ordered[cut:]]


def _ranks(values):
    counts = Counter(values)
    below = 0
    out = {}
    for value, count in sorted(counts.items()):
        out[value] = below + (count + 1) / 2
        below += count
    return [out[v] for v in values]


def _rho(rows, x, y):
    if len(rows) < 6:
        return None
    a, b = (_ranks([r[key] for r in rows]) for key in (x, y))
    if min(len(set(a)), len(set(b))) < 2:
        return None
    return correlation(a, b)


def _measure(rows, spec):
    x, y, mode = spec["x"], spec["y"], spec["stat"]
    sizes = [len(rows)]
    if mode == "rank":
        return sizes, _rho(rows, x, y)
    low, high = _groups(rows, x)
    sizes += [len(low), len(high)]
    if mode == "bend":
        a, b = _rho(low, x, y), _rho(high, x, y)
        return sizes, None if a is None or b is None else b - a
    if min(len(low), len(high)) < 3:
        return sizes, None
    signed = sum((hi[y] > lo[y]) - (hi[y] < lo[y]) for hi in high for lo in low)
    return sizes, signed / (len(low) * len(high))


def _primary(rows, spec):
    return [_measure(group, spec) for group in _groups(rows, spec["by"])]


def _independent(rows, spec):
    """Alternative calculation by empirical CDF and rank sums on the same extracted table."""
    import numpy as np

    x, y, mode = spec["x"], spec["y"], spec["stat"]
    splitter = spec["by"]
    matrix = np.array([[r[x], r[y], r.get(splitter, 0)] for r in rows], dtype="float64")

    def halves(table, column):
        keys, freq = np.unique(table[:, column], return_counts=True)
        if len(keys) <= 1:
            return table, table[:0]
        rank = int(np.argmin(np.abs(np.cumsum(freq)[:-1] - len(table) / 2)))
        mask = table[:, column] <= keys[rank]
        return table[mask], table[~mask]

    def ranks(values):
        ordered = np.sort(values)
        return (
            np.searchsorted(ordered, values, side="left")
            + np.searchsorted(ordered, values, side="right")
            + 1
        ) / 2

    def rho(table):
        if len(table) < 6:
            return None
        a, b = (ranks(table[:, j]) for j in (0, 1))
        a -= a.mean()
        b -= b.mean()
        den = math.sqrt(float((a @ a) * (b @ b)))
        return float(a @ b) / den if den else None

    result = []
    for part in halves(matrix, 2) if splitter != "none" else [matrix]:
        if mode == "rank":
            result.append(([len(part)], rho(part)))
            continue
        low, high = halves(part, 0)
        m, n = len(low), len(high)
        value = None
        if mode == "split" and min(m, n) >= 3:
            # Twice the Mann-Whitney score, normalized so that ties count as zero.
            high_ranks = ranks(np.concatenate((high[:, 1], low[:, 1])))[:n]
            value = float(2 * high_ranks.sum() - n * (n + 1)) / (m * n) - 1
        elif mode == "bend":
            r0, r1 = rho(low), rho(high)
            if r0 is not None and r1 is not None:
                value = r1 - r0
        result.append(([len(part), m, n], value))
    return result


def _estimate(rows, spec):
    values = _primary(rows, spec)
    reference = _independent(rows, spec)
    if not values or len(values) != len(reference):
        raise ValueError("empirical cross-check failed")
    for (sizes, a), (other, b) in zip(values, reference, strict=True):
        if (
            sizes != other
            or (a is None) != (b is None)
            or (a is not None and not math.isclose(a, b, abs_tol=1e-11, rel_tol=0))
        ):
            raise ValueError("empirical cross-check failed")
    if len(rows) < 12 or any(x is None for _, x in values):
        return None, values
    return round(math.fsum(x for _, x in values) / len(values), 8), values


def _interpret(rows, spec):
    value, parts = _estimate(rows, spec)
    threshold = ">0.15" if spec["direction"] == "positive" else "<-0.15"
    if value is None:
        verdict = "unresolved"
        reason = "too few rows or constant rank. Need 12 total, 6 per rho, 3 per split side"
    else:
        supports = value > 0.15 if spec["direction"] == "positive" else value < -0.15
        verdict = "support" if supports else "refute"
        reason = f"observed {value:.8f}, {'meets' if supports else 'misses'} bound"
    stratifier = spec["by"]
    labels = ["pooled"] if stratifier == "none" else ["low " + stratifier, "high " + stratifier]
    details = []
    for label, (sizes, score) in zip(labels, parts, strict=True):
        mark = "undefined" if score is None else f"{score:.8f}"
        side = f" (low/high x {sizes[1]}/{sizes[2]})" if len(sizes) > 1 else ""
        details.append(f"{label} n={sizes[0]}{side}, effect {mark}")
    summary = (
        f"{spec['stat']}({spec['x']}, {spec['y']}) {threshold}, {reason}. "
        + ". ".join(details)
        + ". Rows may be dependent. Bound concerns these data only."
    )
    return dict(verdict=verdict, summary=summary, statistic=value, n=len(rows))


def _study(folder, case_id, spec, phase):
    case = next((e for e in _index(folder) if e["public"]["id"] == case_id), None)
    if case is None:
        raise ValueError("unknown empirical case")
    _validate(case["public"]["schema"], spec)
    source = case[phase]["sha256"]
    payload = json.loads(_read(Path(folder) / phase / (case_id + ".json"), source))
    if (
        payload["id"] != case_id
        or payload["phase"] != phase
        or len(payload["rows"]) != case[phase]["n"]
    ):
        raise ValueError("unexpected phase or row count")
    result = _interpret(list(payload["rows"].values()), spec)
    return dict(
        **result,
        source=source,
        method=(
            f"{_VERSION} {phase}. Two algorithms check the statistic on the same extracted rows. "
            "The 0.15 bound uses 8 decimals. Observational, dependent data. "
            "No causal or significance test."
        ),
    )


def probe(folder: Path, case_id: str, spec: dict) -> dict:
    """Return only the pre-outcome subset's measurement."""
    return _study(folder, case_id, spec, "probe")


def confirm(folder: Path, case_id: str, spec: dict) -> dict:
    """Host-only. Use only after freezing both the proposed test and prediction."""
    return _study(folder, case_id, spec, "confirm")
