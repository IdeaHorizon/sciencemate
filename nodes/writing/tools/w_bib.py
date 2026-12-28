"""参考文献：保存 BibTeX，消费 Literature 的引用事实接口。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from email.utils import parsedate_to_datetime
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from core.tool_registry import ToolDefinition, register_tool
from nodes.literature.tools.reference_metadata import resolve_reference

from shared.contrib.literature_identity import normalize_title

from .w_reference_identity import reference_identity
from .w_common import (bib_keys, cite_keys, craft, manuscript_dir, paper_dir, read_json,
                       write_json, write_bytes, checked_write_path)
from .w_project import project_bibliography_sources, project_source_paths, project_spec, project_tex_sources

_HEAD_RE = re.compile(r"@(\w+)\s*\{\s*([^,\s]+)\s*,")
_FIELD_RE = re.compile(r"(\w+)\s*=\s*")


class _Entry:
    def __init__(self, etype: str, key: str, body: str) -> None:
        self.etype, self.key, self.body = etype, key, body

    def group(self, i: int) -> str:
        return (None, self.etype, self.key, self.body)[i]


def _split_entries(text: str) -> list[_Entry]:
    """按花括号配平切 BibTeX 条目（正则对单行闭合的条目会漏）。"""
    out: list[_Entry] = []
    for m in _HEAD_RE.finditer(text):
        start = m.end()
        depth = 1
        i = start
        while i < len(text) and depth > 0:
            c = text[i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            i += 1
        out.append(_Entry(m.group(1), m.group(2), text[start:i - 1]))
    return out


def _fields(body: str) -> dict[str, str]:
    fields, pos = {}, 0
    while m := _FIELD_RE.search(body, pos):
        start = pos = m.end()
        if pos < len(body) and body[pos] in '{"':
            delim, depth = body[pos], 1
            start = pos = pos + 1
            while pos < len(body) and depth:
                c = body[pos]
                if c == "\\":
                    pos += 2
                    continue
                if delim == "{" and c == "{":
                    depth += 1
                elif c == ("}" if delim == "{" else '"'):
                    depth -= 1
                pos += 1
            value = body[start:pos - 1]
        else:
            while pos < len(body) and body[pos] != ",":
                pos += 1
            value = body[start:pos]
        fields[m.group(1).lower()] = value.strip()
    return fields


def _library_identity(mdir: Path, frozen: dict[Path, bytes]) -> dict:
    counts = Counter()
    groups = defaultdict(list)
    unidentified = []
    for path, raw in sorted(frozen.items()):
        for entry in _split_entries(raw.decode("utf-8-sig")):
            counts[entry.key] += 1
            fields = _fields(entry.body)
            identity = reference_identity(fields)
            location = {"key": entry.key, "source_path": path.relative_to(mdir).as_posix()}
            if identity.error:
                unidentified.append({**location, "reason": identity.error})
                continue
            row = {**location, "doi": identity.doi, "arxiv": identity.arxiv,
                   "version": identity.version, **{k: fields.get(k, "") for k in ("title", "year", "author")}}
            for work in identity.work_ids:
                groups[work].append(row)
    works = []
    seen = set()
    for work, rows in sorted(groups.items()):
        keys = sorted({row["key"] for row in rows})
        locations = tuple((r["source_path"], r["key"]) for r in rows)
        if len(keys) < 2 or locations in seen:
            continue
        seen.add(locations)
        conflicts = [field for field in ("doi", "arxiv", "title", "year", "author")
                     if len({normalize_title(r[field]) if field == "title" else r[field].casefold()
                             for r in rows if r[field]}) > 1]
        versions = sorted({r["version"] for r in rows})
        works.append({"work_id": work, "keys": keys, "locations": rows, "versions": versions,
                      "conflicts": conflicts, "status": "needs_review" if conflicts or len(versions) > 1
                      or any(counts[k] > 1 for k in keys) else "possible_duplicate"})
    return {"duplicates": sorted(k for k, n in counts.items() if n > 1),
            "duplicate_works": works, "unidentified_entries": unidentified}


def cited_bibliography_keys(sources: Iterable[Path], keys: Iterable[str]) -> set[str]:
    cited = set()
    for path in sources:
        tex = re.sub(r"(?<!\\)%[^\n]*", "", path.read_text(encoding="utf-8-sig"))
        cited.update(cite_keys(tex))
        for listing in re.findall(r"\\nocite\s*\{([^}]*)\}", tex):
            printed = {key.strip() for key in listing.split(",") if key.strip()}
            cited.update(keys if "*" in printed else printed)
    return cited


def cited_duplicate_works(report: dict, cited: set[str]) -> list[dict]:
    return [{**group, "cited_keys": sorted(matches)} for group in report.get("duplicate_works", [])
            if len(matches := cited.intersection(group["keys"])) > 1]


def bibliography_facts(check: dict, keys: Iterable[str] = ()) -> list[dict]:
    """Project old observations for consumers; never rewrite or certify old evidence."""
    entries = []
    for entry in check.get("entries", []):
        raw = entry.get("check")
        if isinstance(raw, dict):
            entries.append(entry)
            continue
        status = ("resolved" if raw == "resolved" else "invalid" if raw == "missing identifier"
                  or str(raw).lower() in ("http 404", "http 410") else "unavailable")
        entries.append({**entry, "check": {"status": status, "scope": "identifier",
                                          "legacy_observation": raw}})
    known = {entry["key"] for entry in entries}
    entries.extend({"key": key, "check": {"status": "unavailable", "reason": "no recorded check"}}
                   for key in sorted(set(keys) - known))
    return entries


def bibliography_issues(check: dict, keys: Iterable[str] = ()) -> tuple[list[str], list[str]]:
    """Compatibility summaries are derived from entry facts, never another verdict."""
    entries = bibliography_facts(check, keys)
    return ([r["key"] for r in entries if r["check"]["status"] in ("invalid", "mismatch")],
            [r["key"] for r in entries if r["check"]["status"] == "unavailable"])


def _library_paths(mdir: Path) -> list[Path]:
    mdir = mdir.resolve()
    return sorted({path.resolve() for path in mdir.rglob("*.bib") if path.is_file() and not path.is_symlink()
                   and not any(part.startswith(".") or part in {"latex_build", "__pycache__"}
                               for part in path.relative_to(mdir).parts)})


def _input_manifest(mdir: Path, paths: list[Path], replacements: dict[Path, bytes] | None = None) -> tuple[list[dict], str]:
    mdir = mdir.resolve()
    replacements = replacements or {}
    records = [{"path": path.relative_to(mdir).as_posix(),
                "sha256": "sha256:" + hashlib.sha256(replacements[path] if path in replacements else path.read_bytes() if path.is_file() else b"").hexdigest()}
               for path in sorted(paths)]
    digest = (records[0]["sha256"] if len(records) == 1 else
              "sha256:" + hashlib.sha256(json.dumps(records, ensure_ascii=False,
                  sort_keys=True, separators=(",", ":")).encode()).hexdigest())
    return records, digest


def bibliography_cache_path(state: Any, *, for_write: bool = False) -> Path:
    mdir = manuscript_dir(state)
    if project_spec(state)["mode"] != "native":
        return mdir / "bib_check.json"
    path = paper_dir(state) / "bibliography_check.json"
    # Imported, byte-bound observations remain readable history. New native
    # observations stay outside the editable source tree.
    return path if for_write or path.is_file() else mdir / "bib_check.json"


def load_bibliography_check(mdir: Path, *, cache_path: Path | None = None) -> dict:
    """Read current-input facts without refreshing or rewriting old observations.

    A resolver observation describes the exact BibTeX bytes that were checked.
    Old or unbound observations remain visible as history, but cannot assign a
    resolved/mismatch/invalid verdict to subsequently edited bibliography text.
    Both the reader and renderer consume this projection.
    """
    mdir = mdir.resolve()
    paths = _library_paths(mdir)
    frozen = {path: path.read_bytes() for path in paths}
    text = "\n\n".join(raw.decode("utf-8-sig") for raw in frozen.values())
    keys = bib_keys(text)
    saved = read_json(cache_path or mdir / "bib_check.json") or {}
    manifest, current_sha = _input_manifest(mdir, paths, frozen)
    recorded_sha = saved.get("input_sha256")
    same_set = (saved.get("input_manifest") == manifest if saved.get("input_manifest") is not None else
                len(paths) == 1 and paths[0] == (mdir / "refs.bib").resolve())
    if recorded_sha == current_sha and same_set:
        binding = {"status": "current"}
    elif recorded_sha:
        binding = {"status": "stale", "reason":
                   "Bibliography bytes or library set/path changed; old observations do not apply. Use write_bibliography to refresh the actual selected input."}
    else:
        binding = {"status": "unavailable", "reason":
                   "旧核验未记录 BibTeX 输入 SHA-256，无法证明适用于当前输入；请用 write_bibliography 刷新核验。"}
    binding.update(recorded_sha256=recorded_sha, current_sha256=current_sha,
                   current_input_manifest=manifest)
    observed = {entry["key"]: entry for entry in bibliography_facts(saved) if entry["key"] in keys}
    entries = []
    for key in keys:
        entry = observed.get(key, {"key": key, "check": {
            "status": "unavailable", "reason": "no recorded check"}})
        if binding["status"] != "current" and key in observed:
            entry = {**entry, "check": {"status": "unavailable", "scope": "input_binding",
                "input_status": binding["status"], "reason": binding["reason"],
                "recorded_observation": entry["check"]}}
        entries.append(entry)
    return {**saved, "entries": entries, **_library_identity(mdir, frozen),
            "current_keys": keys, "input_binding": binding,
            "bib_paths": [path.relative_to(mdir).as_posix() for path in paths]}


def current_bibliography_check(state):
    mdir = manuscript_dir(state).resolve()
    check = load_bibliography_check(mdir, cache_path=bibliography_cache_path(state))
    library_hashes = {row["path"]: row["sha256"] for row in check["input_binding"]["current_input_manifest"]}
    verified = state.hook_state.get("writing_reference_lookups") or {}
    for i, entry in enumerate(check["entries"]):
        prior = verified.get(entry["key"])
        if not prior or entry["key"] in check["duplicates"]:
            continue
        if library_hashes.get(prior["source_path"]) != prior["checked_library_sha256"]:
            continue
        # A direct current library write takes precedence over earlier lookups.
        if entry["check"]["status"] == "unavailable" or entry["check"].get("legacy_observation"):
            check["entries"][i] = prior
    return check


def _lookup_due(entry, now):
    check = entry["check"]
    if check.get("legacy_observation"):
        return True
    if check.get("status") != "unavailable":
        return False
    retry = check.get("retry_not_before")
    if isinstance(retry, (int, float)):
        return now >= retry
    # Old unavailable observations had no retry clock. Recheck once with the
    # current DOI resolver, even if the same library already has an old receipt.
    return not entry.get("checked_library_sha256") or check.get("http_status") == 429


def _retry_delay(check, now):
    status = check.get("http_status")
    if check.get("status") != "unavailable":
        return None
    if status == 429:
        value = str(check.get("retry_after") or "")
        if value.isascii() and value.isdecimal() and len(value) < 12:
            return max(1, int(value))
        try:
            return max(1, parsedate_to_datetime(value).timestamp() - now)
        except (ValueError, TypeError, OverflowError):
            return 3600
    if isinstance(status, int) and status >= 500 or check.get("reason") in (
        "ReadTimeout", "ConnectTimeout", "ConnectError", "peer review lookup time elapsed",
    ):
        return 300
    return None


async def review_cited_bibliography(state, render):
    """At peer review, resolve actually cited, previously unchecked entries of an imported library."""
    report = await _read_bibliography(state)
    active = {key for path in project_bibliography_sources(state, render)
              for key in bib_keys(path.read_text(encoding="utf-8-sig"))}
    cited = cited_bibliography_keys(project_tex_sources(state, render),
                                    active if report.get("mode") == "bibtex" else report["keys"])
    if report.get("mode") != "bibtex":
        return {**report, "cited_keys": sorted(cited)}
    now = time.time()
    wanted = sorted(entry["key"] for entry in report["entries"]
                    if entry["key"] in cited and entry["key"] not in report["duplicates"]
                    and _lookup_due(entry, now))
    if wanted:
        mdir = manuscript_dir(state).resolve()
        libraries = _library_paths(mdir)
        lookup = await _verify_current_libraries(state, mdir, libraries, libraries, set(wanted), time_budget=15)
        if lookup["status"] == "success":
            report = await _read_bibliography(state)
        else:
            report["lookup_observation"] = lookup.get("error")
    discrepancies = []
    for entry in report["entries"]:
        check = entry["check"]
        if entry["key"] not in cited or check["status"] not in {"mismatch", "invalid"}:
            continue
        deposited = check.get("metadata") or {}
        discrepancies.append({"key": entry["key"], "source_path": entry.get("source_path"),
                              "identifier": check.get("identifier"), "status": check["status"],
                              "fields": check.get("comparisons"), "record": check.get("response_url"),
                              "title": deposited.get("title"), "families": deposited.get("families"),
                              "given_names": deposited.get("given_names")})
    observation = {"source_revision": render.get("source_revision"), "pdf_sha256": render.get("pdf_sha256"),
                   "discrepancies": discrepancies, "cited_duplicate_works": cited_duplicate_works(report, cited)}
    if render.get("source_revision"):
        state.hook_state["writing_cited_identity_observation"] = observation
    return {**report, "cited_keys": sorted(cited), "discrepancies": discrepancies,
            "cited_duplicate_works": observation["cited_duplicate_works"]}


def _inline_bibliography(state: Any) -> list[dict]:
    mdir = manuscript_dir(state)
    entries = []
    for path in project_source_paths(state, suffixes={".tex", ".bbl"}):
        text = re.sub(r"(?<!\\)%[^\n]*", "", path.read_text(encoding="utf-8"))
        for item in re.finditer(r"\\bibitem(?:\[[^\]]*\])?\s*\{([^}]+)\}\s*(.*?)(?=\\bibitem|\\end\{thebibliography\}|\Z)", text, re.S):
            snippet = re.sub(r"\s+", " ", item.group(2)).strip()
            entries.append({"key": item.group(1), "source_path": path.relative_to(mdir).as_posix(),
                            "source_sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
                            "text_excerpt": snippet[:1200], "check": {"status": "unavailable", "scope": "inline_bibliography",
                                "reason": "Inline reference read from the actual TeX source; identity and claim support have not been remotely verified"}})
    return entries


def _bib_target(state: Any, bib_path: str | None) -> tuple[Path | None, list[str]]:
    from core.project_workspace import resolve_tool_path
    from core.secrets import is_sensitive_path
    mdir = manuscript_dir(state).resolve()
    libraries = _library_paths(mdir)
    candidates = [path.relative_to(mdir).as_posix() for path in libraries]
    if bib_path:
        raw = Path(bib_path)
        if ".." in raw.parts or "\\" in bib_path:
            raise ValueError("bib_path must stay inside the selected manuscript project")
        if raw.is_absolute():
            path = raw.resolve()
        elif raw.parts and raw.parts[0] in {"paper", mdir.name}:
            path = resolve_tool_path(state, bib_path).resolve()
        else:
            path = (mdir / raw).resolve()
        if not path.is_relative_to(mdir) or path.suffix.lower() != ".bib" or is_sensitive_path(path):
            raise ValueError("bib_path must be a non-sensitive .bib file inside the manuscript project")
        return path, candidates
    if project_spec(state)["mode"] == "scaffold":
        return mdir / "refs.bib", candidates
    active = project_bibliography_sources(state)
    if len(active) == 1:
        return active[0], candidates
    if len(libraries) == 1:
        return libraries[0], candidates
    return None, candidates


async def _check_entries(mdir: Path, planned: dict[Path, bytes], wanted: set[str] | None = None, *,
                         time_budget: float | None = None) -> list[dict]:
    report: list[dict] = []
    tasks = []
    concurrency = asyncio.Semaphore(6)

    async def lookup(kind, identifier, fields):
        async with concurrency:
            return await resolve_reference(kind, identifier, fields)

    all_entries = [(library, entry) for library in planned
                   for entry in _split_entries(planned[library].decode("utf-8-sig"))
                   if wanted is None or entry.key in wanted]
    for library, m in all_entries:
        etype, key, body = m.group(1), m.group(2), m.group(3)
        f = _fields(body)
        doi = f.get("doi")
        eprint = f.get("eprint") if "arxiv" in (f.get("eprinttype", "") + f.get("archiveprefix", "")).lower() else None
        url = f.get("url")
        if doi:
            tasks.append(lookup("doi", doi, f))
        elif eprint:
            tasks.append(lookup("arxiv", eprint, f))
        elif url:
            tasks.append(lookup("url", url, f))
        else:
            tasks.append(lookup("none", "", f))
        report.append({"key": key, "type": etype, "title": f.get("title", "")[:80],
                       "source_path": library.relative_to(mdir).as_posix(),
                       "year": f.get("year"), "id_kind": "doi" if doi else ("arxiv" if eprint else ("url" if url else "none"))})
    if time_budget is None or not tasks:
        results = await asyncio.gather(*tasks)
    else:
        # A publisher outage must not hold up the independent reading of the paper.
        running = [asyncio.create_task(task) for task in tasks]
        try:
            done, _ = await asyncio.wait(running, timeout=time_budget)
            results = [task.result() if task in done else
                       {"status": "unavailable", "reason": "peer review lookup time elapsed",
                        "scope": "bibliographic_identity", "claim_support": "not_assessed"} for task in running]
        finally:
            for task in running:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
    now = time.time()
    for r, res in zip(report, results):
        delay = _retry_delay(res, now)
        r["check"] = {**res, "retry_not_before": now + delay} if delay is not None else res
    return report


async def _write_bibliography(state: Any, bibtex: str, mode: str = "replace", bib_path: str | None = None, **_: Any) -> dict:
    mdir = manuscript_dir(state).resolve()
    try:
        path, candidates = _bib_target(state, bib_path)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}
    if path is None:
        return {"status": "needs_selection", "bib_paths": candidates,
                "error": ("This native project uses inline bibliography; edit the actual bibitem source. No refs.bib was created."
                          if not candidates and _inline_bibliography(state) else
                          "Specify bib_path for the actual library to edit; the native project is not rewritten.")}
    if mode not in {"replace", "append"}:
        return {"status": "error", "error": "mode must be replace or append"}
    path = checked_write_path(state, path)
    cache_path = checked_write_path(state, bibliography_cache_path(state, for_write=True))
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    text = bibtex.strip() + "\n"
    if mode == "append" and old:
        text = old.rstrip() + "\n\n" + text
    entries = _split_entries(text)
    if not entries:
        return {"status": "error", "error": "没有解析到任何 @entry{key, ...}；检查花括号是否闭合"}
    libraries = sorted(set(_library_paths(mdir)) | {path})
    originals = {library: library.read_bytes() if library.is_file() else None for library in libraries}
    data = text.encode("utf-8")
    planned = {**{library: raw or b"" for library, raw in originals.items()}, path: data}
    report = await _check_entries(mdir, planned)
    identity = _library_identity(mdir, planned)
    dup = identity["duplicates"]
    if set(_library_paths(mdir)) != {library for library, raw in originals.items() if raw is not None} or any(
            (library.read_bytes() if library.is_file() else None) != raw for library, raw in originals.items()):
        return {"status": "error", "error": "Bibliography changed while identity checks were running; no source or observations were overwritten."}
    write_bytes(state, path, data)
    manifest, digest = _input_manifest(mdir, libraries, planned)
    check = {"schema_version": 3 if len(libraries) == 1 and path.name == "refs.bib" else 4,
             "input_sha256": digest, "input_manifest": manifest,
             "entries": report, **identity}
    bad, unchecked = bibliography_issues(check)
    write_json(state, cache_path, check)
    state.append_transcript("writing_bibliography_written", entries=len(report), bad=bad, duplicates=dup)
    return {"status": "success" if not (bad or dup or unchecked or identity["duplicate_works"]) else "success_with_issues", "count": len(report),
            "bib_path": path.relative_to(mdir).as_posix(), "bib_paths": candidates,
            "input_binding": {"status": "current", "current_sha256": digest, "current_input_manifest": manifest},
            "bad": bad, **identity, "unchecked": unchecked,
            "entries": [{k: r[k] for k in ("key", "type", "year", "id_kind", "check")} for r in report]}


async def _verify_current_libraries(state, mdir, libraries, paths, wanted, *, time_budget=None):
    frozen = {path: path.read_bytes() for path in paths}
    observations = await _check_entries(mdir, frozen, wanted, time_budget=time_budget)
    if _library_paths(mdir) != libraries or any(not path.is_file() or path.read_bytes() != raw for path, raw in frozen.items()):
        return {"status": "error", "error": "Bibliography changed during lookup; these observations have no current binding."}
    manifest, digest = _input_manifest(mdir, paths, frozen)
    hashes = {row["path"]: row["sha256"] for row in manifest}
    remembered = state.hook_state.setdefault("writing_reference_lookups", {})
    for entry in observations:
        if entry["id_kind"] != "none":
            remembered[entry["key"]] = {**entry, "checked_library_sha256": hashes[entry["source_path"]]}
    bad, unchecked = bibliography_issues({"entries": observations})
    return {"status": "success", "entries": observations, "bad": bad, "unchecked": unchecked,
            **_library_identity(mdir, frozen),
            "missing_keys": sorted(wanted - {row["key"] for row in observations}),
            "input_binding": {"status": "current", "current_sha256": digest, "current_input_manifest": manifest},
            "scope": "Public bibliographic identity of selected entries. Inspect the cited passage for claim support."}


async def _read_bibliography(state: Any, bib_path: str | None = None, verify_keys: list[str] | None = None, **_: Any) -> dict:
    mdir = manuscript_dir(state).resolve()
    libraries = _library_paths(mdir)
    inline = _inline_bibliography(state)
    if not libraries:
        keys = {entry["key"]: entry["text_excerpt"][:120] for entry in inline}
        return {"status": "success", "count": len(keys), "keys": keys, "bib_paths": [],
                "mode": "inline" if inline else "none", "entries": inline, "bad": [],
                "unchecked": sorted(keys), "input_binding": {"status": "unavailable", "scope": "inline_bibliography"},
                "guide": craft("bibliography"), "note": "Read only: no bibliography file or native project structure was created."}
    check = current_bibliography_check(state)
    keys = check["current_keys"]
    entries = bibliography_facts(check, keys)
    if bib_path:
        try:
            selected, _ = _bib_target(state, bib_path)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        if selected not in libraries:
            return {"status": "error", "error": "The selected bibliography does not exist in this project"}
        keys = bib_keys(selected.read_text(encoding="utf-8-sig"))
        entries = [entry for entry in entries if entry["key"] in keys]
    if verify_keys:
        if not isinstance(verify_keys, list) or not all(isinstance(key, str) for key in verify_keys):
            return {"status": "error", "error": "verify_keys must be a list of bibliography keys"}
        wanted = set(verify_keys)
        paths = [selected] if bib_path else libraries
        return await _verify_current_libraries(state, mdir, libraries, paths, wanted)
    visible_check = {**check, "entries": [entry for entry in check.get("entries", []) if entry["key"] in keys]}
    bad, unchecked = bibliography_issues(visible_check, keys)
    return {"status": "success", "count": len(keys), "keys": keys, "bad": bad, "unchecked": unchecked,
            "mode": "bibtex", "bib_paths": check["bib_paths"],
            "active_bib_paths": [path.relative_to(mdir).as_posix() for path in project_bibliography_sources(state)],
            "scope": "Project library collection; not every stored entry is cited or supports a manuscript claim",
            "inline_entries": inline, "entries": entries, "duplicates": check.get("duplicates", []),
            "duplicate_works": check["duplicate_works"], "unidentified_entries": check["unidentified_entries"],
            "input_binding": check["input_binding"],
            "guide": craft("bibliography")}


register_tool(
    ToolDefinition(
        name="write_bibliography",
        description=(
            "写参考文献（BibTeX 全文；mode=replace 覆盖，append 追加）。每条必须带 doi 或 arXiv eprint 或 url，"
            "框架返回 resolved/unavailable/invalid/mismatch 事实；bad 是无效或身份不符，unchecked 是暂不可核验。"
            "网络不可用不表示文献不存在；草稿仍保存。URL 可达不证明题名、作者或引用支持。"
            "直接编辑 refs.bib 会使旧检查过期；用本工具刷新，读取和渲染不自动联网。"
            "原工程用bib_path选择其实际库；多库需明确选择，不自动生成refs.bib或改主文件。"
            "只写你确定存在的文献。写之前先 read_bibliography 看写法。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {"bibtex": {"type": "string"}, "mode": {"type": "string", "enum": ["replace", "append"]},
                           "bib_path": {"type": "string"}},
            "required": ["bibtex"],
        },
        allowed_node_types=["writing"],
    ),
    _write_bibliography,
)

register_tool(
    ToolDefinition(
        name="read_bibliography",
        description="读当前书目。duplicates 是同键冲突，duplicate_works 是按 DOI 或 arXiv 识别的异键候选，须人工核对版本。显式传 verify_keys 可联网核对已存在条目的身份，不改写用户的 BibTeX 文件。是否支持论断还须读对应论文。",
        parameters_schema={"type": "object", "properties": {"bib_path": {"type": "string"},
            "verify_keys": {"type": "array", "items": {"type": "string"}}}},
        allowed_node_types=["writing"],
        replayable_read=True,
    ),
    _read_bibliography,
)
