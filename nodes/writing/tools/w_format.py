"""Versioned format resources, separate from research type and chapter structure.

No model call, web execution, journal certification or scientific pass. Existing
projects remain the editing authority unless an explicit conversion is requested.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import zipfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse, urljoin

from core.tool_registry import ToolDefinition, register_tool
from .w_common import NODE_DIR, checked_write_path, ensure_directory, paper_dir, read_json, write_json
from .w_project import project_spec, _configure_manuscript_project, _import_destination

ASSETS = NODE_DIR / "format_assets"
CATALOG = {
    "generic": {"name": "Neutral academic working manuscript", "source_url": "", "languages": ["en", "zh"],
                "note": "A working format, not a journal template or a fixed research structure."},
    "revtex": {"name": "APS REVTeX 4.2", "source_url": "https://journals.aps.org/revtex", "languages": ["en"],
               "note": "Select the actual journal option; preprint is a review layout, not the publisher's final PDF."},
    "ieee": {"name": "IEEEtran", "source_url": "https://journals.ieeeauthorcenter.ieee.org/create-your-ieee-journal-article/authoring-tools-and-templates/", "languages": ["en"],
             "note": "Journal and conference options differ; check the exact publication and stage."},
    "acm": {"name": "ACM acmart", "source_url": "https://www.acm.org/publications/proceedings-template", "languages": ["en"],
            "note": "Review layout and anonymity depend on the exact conference/year/track; no automatic camera-ready certification."},
    "springer_nature": {"name": "Springer Nature authoring template", "source_url": "https://www.springernature.com/gp/authors/campaigns/latex-author-support", "languages": ["en"],
                        "note": "The journal's author instructions still apply; this is not a Nature-quality or all-journal compliance label."},
    "elsevier": {"name": "Elsevier elsarticle", "source_url": "https://www.elsevier.com/researcher/author/policies-and-guidelines/latex-instructions", "languages": ["en"],
                 "note": "This package is elsarticle, not CAS or every Elsevier journal. Exact reference style and submission packaging remain target-specific."},
    "plos": {"name": "PLOS authoring resources", "source_url": "https://journals.plos.org/plosone/s/latex", "languages": ["en"],
             "note": "Reconcile the exact journal/stage: PLOS ONE offers format-free initial submission. A working multi-file project is not the required final submission package."},
    "tmlr": {"name": "TMLR official author style", "source_url": "https://www.jmlr.org/tmlr/author-guide.html", "languages": ["en"],
             "note": "Official tmlr.sty AND tmlr.bst are installed together. Submissions are anonymous; accepted mode is a separate option."},
}

_STYLES = {
    "generic": ["plainnat", "unsrtnat"], "revtex": ["apsrev4-2", "apsrmp4-2"],
    "ieee": ["IEEEtran", "IEEEtranN"], "acm": ["ACM-Reference-Format"],
    "springer_nature": ["sn-mathphys-num", "sn-mathphys-ay", "sn-nature", "sn-basic", "sn-vancouver-num", "sn-vancouver-ay", "sn-chicago", "sn-aps"],
    "elsevier": ["elsarticle-num", "elsarticle-harv", "elsarticle-num-names"],
    "plos": ["plos2025"], "tmlr": ["tmlr"],
}


def _runtime_asset(path):
    return (path.suffix in {".cls", ".sty", ".bst", ".rtx", ".clo", ".def", ".cfg"}
            and not {"doc", "docs", "auguide"}.intersection(path.parts))


@lru_cache(maxsize=24)
def _release_assets(directory):
    """Identity comes from the platform release, independently of editable working files."""
    manifest = json.loads((directory / "manifest.json").read_text())
    hashes = {}
    for entry in manifest.get("files", []) + manifest.get("derived_assets", []):
        path = Path(entry["path"])
        if _runtime_asset(path):
            hashes.setdefault(path.name, set()).add(entry["sha256"])
    return manifest.get("source_url"), hashes


def format_context(state, source_manifest=None):
    profile = read_json(paper_dir(state) / "manuscript_format.json")
    if not isinstance(profile, dict):
        profile = {}
    # Do not present another entry's layout as this paper's. A target recorded
    # before any project was selected remains a request, not a previous layout.
    bound = profile.get("manuscript_project")
    if isinstance(bound, dict) and bound.get("mode") == "native":
        current = project_spec(state)
        if any(bound.get(k) != current[k] for k in ("working_root", "main_tex")):
            profile = {}
    profile.pop("resource_comparison", None)  # A previous observation cannot describe new inputs.
    if source_manifest is None:
        return profile
    venue = profile.get("venue")
    family = profile.get("format_id")
    basis = "selected_format"
    if not family or family == "generic":
        family = _target_family(venue if isinstance(venue, str) else "") or "generic"
        basis = "recorded_venue"
    if family == "generic":
        # An imported project can use a publisher's files without installing a
        # platform format. Compare observed names only; the author still owns the target.
        names = {Path(row["path"]).name for row in source_manifest.get("files") or []
                 if Path(row["path"]).suffix in {".cls", ".sty", ".bst"}}
        matches = [key for key in CATALOG if key != "generic" and names
                   and not names.isdisjoint(_release_assets(ASSETS / key)[1])]
        if len(matches) != 1:
            return profile
        family, basis = matches[0], "observed_asset_names"
    if not isinstance(family, str) or family not in CATALOG:
        return profile
    upstream, reference = _release_assets(ASSETS / family)
    observations = []
    for row in source_manifest.get("files") or []:
        path = row["path"]
        expected = reference.get(Path(path).name)
        if not expected:
            continue
        actual = (row.get("sha256") or "").removeprefix("sha256:")
        observations.append({"path": path, "observed_sha256": actual, "reference_sha256": sorted(expected),
                             "status": ("unavailable" if not actual else
                                        "matches_release" if actual in expected else "differs_from_release")})
    return {**profile, "resource_comparison": {
        "family": family, "reference_basis": basis, "release_source": upstream, "source_revision": source_manifest.get("revision"),
        "observation_mode": source_manifest.get("dependency_mode"), "observed_local_assets": observations,
        "scope": "File identities in this source snapshot against the bundled release. A different version or a user-customized file may be intentional. System-installed and unobserved files have not been compared."}}


def is_verified_format_asset(state, path, raw=None):
    """Omit only byte-identical bundled implementation from inline prose views.

    The native file, snapshot, compilation dependency and source bundle remain.
    Unknown/custom/modified macros must not be classified by filename alone.
    """
    project = project_spec(state)
    root = Path(project["root"]).resolve()
    path = Path(path).resolve()
    if path.parent != root:
        return False
    profile = format_context(state)
    installed = ((profile.get("resources") or {}).get("installed_files") or {}).get(path.name)
    family = profile.get("format_id")
    if not isinstance(installed, str) or not isinstance(family, str) or family not in CATALOG or family == "generic":
        return False
    _, release = _release_assets(ASSETS / family)
    return installed in release.get(path.name, ()) and hashlib.sha256(
        path.read_bytes() if raw is None else raw).hexdigest() == installed


def _target_family(venue: str) -> str | None:
    """Recognize explicit names and official hosts, never paper-title fragments."""
    value = venue.strip().casefold()
    if value in CATALOG:
        return value
    aliases = {
        "transactions on machine learning research": "tmlr", "elsarticle": "elsevier",
        "ieeetran": "ieee", "revtex4-2": "revtex", "acmart": "acm",
        "springer nature": "springer_nature", "plos one": "plos",
    }
    if value in aliases:
        return aliases[value]
    link = urlparse(value if "://" in value else "//" + value)
    host = link.hostname or ""
    section = link.path.strip("/").partition("/")[0]
    if host in {"www.jmlr.org", "jmlr.org"} and section == "tmlr":
        return "tmlr"
    domains = {
        "journals.aps.org": "revtex", "ieeeauthorcenter.ieee.org": "ieee",
        "authors.acm.org": "acm", "journals.plos.org": "plos",
        "springernature.com": "springer_nature", "elsevier.com": "elsevier",
    }
    if host in {"acm.org", "www.acm.org"} and section == "publications":
        return "acm"
    return next((name for domain, name in domains.items()
                 if host == domain or host.endswith("." + domain)), None)


def _rules(rules):
    if not isinstance(rules, list):
        raise ValueError("requirements must be a list")
    for rule in rules:
        if not isinstance(rule, dict) or not rule.get("text") or rule.get("kind") not in {"requirement", "recommendation", "unknown", "not_applicable"}:
            raise ValueError("Each supplied rule needs text and kind (requirement/recommendation/unknown/not_applicable)")
        if rule["kind"] in {"requirement", "recommendation"} and not str(rule.get("source_url", "")).startswith("https://"):
            raise ValueError("A journal rule needs the actual HTTPS source URL")
    return rules


async def _record_manuscript_target(state, venue="", article_type="", stage="working", anonymous=None,
                                    requirements=None, **_):
    try:
        if stage not in {"working", "initial", "revision", "accepted"}:
            raise ValueError("Unknown manuscript stage")
        profile = format_context(state)
        profile.update(venue=venue, article_type=article_type, stage=stage,
                       requirements=_rules(requirements or []), manuscript_project=project_spec(state),
                       compliance="not_certified", requirements_status="author_recorded_not_independently_verified")
        if anonymous is not None:
            profile["anonymous"] = anonymous
        write_json(state, paper_dir(state) / "manuscript_format.json", profile)
        return {"status": "success", "format": profile,
                "note": "Target/rule working memory saved; no project, style or scientific content was changed. A rule's source and exact applicability still require review."}
    except (ValueError, OSError, TypeError) as exc:
        return {"status": "error", "error": str(exc)}


async def _fetch_manuscript_resource(state, url, destination, expected_sha256="", **_):
    """A bounded read/download of public template assets; never execute them."""
    import ipaddress
    import socket
    import asyncio
    import httpx
    try:
        target = checked_write_path(state, paper_dir(state) / destination)
        if not target.is_relative_to(paper_dir(state).resolve()) or target.suffix.lower() not in {".zip", ".cls", ".sty", ".bst", ".tex", ".docx", ".dotx", ".pdf"}:
            raise ValueError("Use a dedicated resource file inside paper with a supported document/style suffix")
        receipt_path = checked_write_path(state, Path(str(target) + ".source.json"))
        old = read_json(receipt_path) or {}
        if target.exists():
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            if old.get("source_url") == url and old.get("sha256") == digest and (not expected_sha256 or digest == expected_sha256):
                return {"status": "success", **old, "path": str(target), "reused_existing_resource": True}
            raise ValueError("Resource destination already exists; nothing was overwritten")
        content = bytearray()
        current = url
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            for hop in range(7):
                parsed = urlparse(current)
                if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError("Template resource URLs must be public HTTPS without credentials")
                addresses = await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, parsed.hostname, parsed.port or 443), timeout=10)
                if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
                    raise ValueError("Template resource host must resolve to public addresses")
                async with client.stream("GET", current) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        current = urljoin(current, response.headers.get("location", ""))
                        continue
                    response.raise_for_status()
                    if "text/html" in response.headers.get("content-type", ""):
                        raise ValueError("This URL is an HTML page; use web_fetch and follow its actual resource link")
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 32 * 1024 * 1024:
                            raise ValueError("Template resource exceeds32 MiB")
                    break
            else:
                raise ValueError("Too many template resource redirects")
        digest = hashlib.sha256(content).hexdigest()
        if expected_sha256 and digest != expected_sha256:
            raise ValueError("Template resource does not match expected_sha256")
        if target.suffix.lower() in {".zip", ".docx", ".dotx"} and not content.startswith(b"PK"):
            raise ValueError("The returned bytes are not a ZIP-based resource")
        ensure_directory(state, target.parent)
        with target.open("xb") as stream:
            stream.write(content)
        record = {"source_url": url, "resolved_url": current, "sha256": digest, "bytes": len(content),
                  "retrieved_at": datetime.now(timezone.utc).isoformat(), "executed": False}
        write_json(state, receipt_path, record)
        return {"status": "success", **record, "path": str(target),
                "next": "Inspect the real resource. A source ZIP can be imported with configure_manuscript_project; multiple entries need actual selection. The download did not execute commands or establish journal compliance."}
    except (OSError, ValueError, TypeError, httpx.HTTPError, asyncio.TimeoutError) as exc:
        return {"status": "error", "error": str(exc)}


async def _list_manuscript_formats(state, **_):
    return {"status": "success", "formats": [
        {"id": key, **value, "assets_available": key == "generic" or (ASSETS / key / "manifest.json").is_file(),
         "reference_styles": _STYLES[key], "compliance": "not_certified"} for key, value in CATALOG.items()],
        "selected_project": project_spec(state), "selected_format": format_context(state),
        "selection": "Keep an existing project for editing. A named venue/URL requires its exact type/stage rules; a quality target alone does not select a journal. Use neutral format when no venue is specified. Research guidance and outline are independent."}


def _escape(text):
    return "".join({"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}.get(c, c) for c in text)


def _asset_rows(family):
    root = ASSETS / family
    record = json.loads((root / "manifest.json").read_text())
    files = record.get("files", []) + record.get("derived_assets", [])
    for row in files:
        path = (root / row["path"]).resolve()
        if not path.is_relative_to(root.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError("Bundled template resource does not match its recorded bytes: " + row["path"])
    return root, record, files


def _install_assets(family, target):
    if family == "generic":
        return {"source": "platform generic working format", "files": []}
    root, record, rows = _asset_rows(family)
    copied = {}
    for row in rows:
        source = root / row["path"]
        if not _runtime_asset(source.relative_to(root)):
            continue
        previous = copied.get(source.name)
        if previous and previous != row["sha256"]:
            raise ValueError("Template resource basename collision: " + source.name)
        shutil.copyfile(source, target / source.name)
        copied[source.name] = row["sha256"]
    # Preserve upstream source/license notices without putting sample .tex/.bib
    # into the author's manuscript reader or bibliography.
    with zipfile.ZipFile(target / "template-upstream-source.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        for row in rows:
            archive.write(root / row["path"], row["path"])
        archive.writestr("manifest.json", json.dumps(record, indent=2))
    return {"source": record, "installed_files": copied}


def _layout(family, stage, option, columns, article_type):
    """Resolve explicit requests before creating files. A submission stage isn't a column count."""
    if columns is not None and (type(columns) is not int or columns not in (1, 2)):
        raise ValueError("columns must be 1 or 2")
    if family == "elsevier":
        if stage == "accepted" and option not in {"1p", "3p", "5p"}:
            raise ValueError("Confirm the accepted elsarticle layout: 1p, 3p or 5p.")
        option = option or ("5p" if columns == 2 else "preprint")
        allowed = {"preprint": (1,), "review": (1,), "1p": (1,), "3p": (1, 2), "5p": (2,)}
        if option not in allowed:
            raise ValueError("Select an elsarticle layout: preprint, review, 1p, 3p or 5p. "
                             "For a different class, supply the actual template.")
        choices = allowed[option]
    elif family == "revtex":
        option = option or "physrev"
        if stage == "accepted" and columns is None:
            raise ValueError("Specify the requested REVTeX body columns for the accepted paper.")
        choices = (1, 2)
    elif family == "ieee":
        kind = article_type.strip().casefold()
        if kind in {"journal", "conference"}:
            if option and option != kind:
                raise ValueError("IEEE article type conflicts with the selected class option.")
            option = kind
        option = option or "journal"
        choices = (2, 1)
    elif family == "acm":
        if stage == "accepted" and option not in {"sigconf", "acmsmall", "acmlarge", "acmtog"}:
            raise ValueError("Confirm the ACM layout: sigconf, acmsmall, acmlarge or acmtog.")
        if stage != "accepted" and option not in {"", "manuscript"}:
            raise ValueError("For ACM review use manuscript; select final layout at acceptance.")
        choices = (2,) if option in {"sigconf", "acmtog"} else (1,)
    else:
        if option:
            raise ValueError(f"{family} does not use journal_option; check the selected template.")
        choices = (1, 2) if family in {"generic", "springer_nature"} else (1,)
    if columns is not None and columns not in choices:
        raise ValueError(f"{family} {option} does not support columns={columns}. "
                         "Check the requested layout or supply the target template.")
    return option, columns or choices[0]


def _entry(
    family, language, title, authors, stage, anonymous, style, journal_option, section_ids, columns,
):
    abstract = ""
    if "abstract" in section_ids:
        source = r"\input{sections/abstract.tex}"
        if family == "springer_nature":
            abstract = r"\abstract{" + source + "}\n"
        else:
            abstract = "\\begin{abstract}\n" + source + "\n\\end{abstract}\n"
    body = "\n".join(r"\input{sections/" + part + ".tex}" for part in section_ids if part != "abstract")
    title_cmd = r"\title{" + _escape(title) + "}\n"
    names = [_escape(a) for a in authors]
    if family in {"revtex", "elsevier", "springer_nature", "acm"}:
        author_cmd = "".join(r"\author{" + name + "}\n" for name in names)
    else:
        separator = ", " if family == "ieee" and journal_option == "journal" else r" \and "
        author_cmd = r"\author{" + separator.join(names) + "}\n" if names else ""
    common = "\\usepackage{amsmath,amssymb,graphicx,booktabs}\n"
    bib = r"\bibliographystyle{" + style + "}\n\\bibliography{refs}\n"
    metadata = title_cmd + author_cmd
    begin = "\\begin{document}\n"
    make = "\\maketitle\n"
    floats = "\\suppressfloats[t]\n"
    start = metadata + begin + make + abstract + floats
    end = body + "\n" + bib + "\\end{document}\n"
    if family == "generic":
        opts = "11pt,a4paper" + (",twocolumn" if columns == 2 else "")
        cls = (r"\documentclass[" + opts + "]{article}" if language == "en" else
               r"\documentclass[scheme=chinese," + opts + "]{ctexart}")
        pre = cls + "\n\\usepackage[margin=25mm]{geometry}\n\\usepackage{fontspec}\n\\usepackage[numbers,sort&compress]{natbib}\n" + common + "\\usepackage[hidelinks]{hyperref}\n"
        return pre + metadata + "\\date{}\n" + begin + make + abstract + floats + end
    if family == "revtex":
        if journal_option not in {"prb", "pra", "prc", "prd", "pre", "prl", "prx", "prr", "rmp", "physrev"}:
            raise ValueError("Choose a supported explicit APS journal option")
        # REVTeX initializes front matter at begin{document}; a title declared
        # before that point silently disappears despite successful compilation.
        front = begin + metadata + abstract + make + floats
        layout = "reprint,twocolumn" if columns == 2 else "preprint"
        if stage == "accepted" and columns == 1:
            layout = "reprint,onecolumn"
        cls = r"\documentclass[aps," + journal_option + "," + layout + "]{revtex4-2}\n"
        return cls + common + "\\usepackage[hidelinks]{hyperref}\n" + front + end
    if family == "ieee":
        if journal_option not in {"journal", "conference"}:
            raise ValueError("IEEE option must be journal or conference")
        opts = journal_option + (",onecolumn" if columns == 1 else "")
        return (r"\documentclass[" + opts + "]{IEEEtran}\n" + common
                + "\\usepackage{cite}\n\\usepackage[hidelinks]{hyperref}\n" + start + end)
    if family == "acm":
        if stage == "accepted":
            opts = journal_option
        else:
            opts = "manuscript,review" if stage in {"initial", "revision"} else "manuscript"
        if anonymous:
            opts += ",anonymous"
        # acmart owns its math fonts; amssymb after newtxmath redefines Bbbk.
        acm_packages = "\\usepackage{amsmath,graphicx,booktabs}\n"
        cls = (r"\documentclass[" + opts + "]{acmart}\n\\setcopyright{none}\n"
               "\\settopmatter{printacmref=false}\n")
        return cls + acm_packages + metadata + begin + abstract + make + floats + end
    if family == "springer_nature":
        opts = "pdflatex,iicol," if columns == 2 else "pdflatex,"
        pre = r"\documentclass[" + opts + style + "]{sn-jnl}\n" + common
        # sn-jnl owns bibstyle through its class option; a second command makes
        # BibTeX fail even if both names are identical.
        return pre + metadata + abstract + begin + make + end.replace(
            r"\bibliographystyle{" + style + "}\n", "")
    if family == "elsevier":
        if journal_option in {"preprint", "review"}:
            opts = journal_option + ",12pt"
        else:
            opts = "final," + journal_option + (",twocolumn" if columns == 2 else "")
        if style == "elsarticle-harv":
            opts += ",authoryear"
        pre = r"\documentclass[" + opts + "]{elsarticle}\n\\usepackage{lmodern}\n" + common
        front = "\\begin{frontmatter}\n" + metadata + abstract + "\\end{frontmatter}\n"
        return pre + begin + front + floats + end
    if family == "plos":
        source = next((ASSETS / family).rglob("plos_latex_template.tex")).read_text()
        # Reuse the official preamble, not the sample research/authors/references.
        pre = source[source.index(r"\documentclass"):source.index(r"\begin{document}")]
        front = metadata + "\\date{}\n" + begin + make + abstract + floats
        return pre + common + front + end.replace(r"\bibliographystyle{" + style + "}\n", "")
    if family == "tmlr":
        option = "[accepted]" if stage == "accepted" else ""
        cls = "\\documentclass[10pt]{article}\n\\usepackage" + option + "{tmlr}\n"
        return cls + common + start + end
    raise ValueError("Unsupported bundled format")


async def _prepare_manuscript_format(state, format_id="", title="", language="en", stage="working",
        venue="", article_type="", anonymous=None, journal_option="", reference_style="", section_ids=None,
        destination="formatted-manuscript", conversion=False, authors=None, requirements=None,
        columns=None, **_):
    try:
        target_family = _target_family(venue)
        # An unknown venue is not an explicit choice of the neutral template.
        requested = format_id or target_family
        neutral_draft = stage == "working" and requested == "generic"
        format_id = requested or "generic"
        if format_id not in CATALOG or language not in CATALOG[format_id]["languages"]:
            raise ValueError("Unknown format or unsupported language; inspect list_manuscript_formats")
        if stage not in {"working", "initial", "revision", "accepted"}:
            raise ValueError("stage must be working/initial/revision/accepted")
        if anonymous is not None and type(anonymous) is not bool:
            raise ValueError("anonymous must be a boolean or omitted")
        if not isinstance(authors or [], list) or any(not isinstance(a, str) for a in authors or []):
            raise ValueError("authors must contain real author names, or be omitted")
        style = reference_style or _STYLES[format_id][0]
        if style not in _STYLES[format_id]:
            raise ValueError(f"Select a documented reference style for {format_id}: {', '.join(_STYLES[format_id])}. Omit reference_style to use {_STYLES[format_id][0]}.")
        # Files are editing units, not mandatory chapters. An unspecified
        # organization starts with one body that can contain any justified
        # heading/proof structure; the author can supply explicit file order.
        parts = section_ids if section_ids is not None else ["abstract", "body"]
        if not isinstance(parts, list) or not parts or len(set(parts)) != len(parts) or any(not isinstance(p, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", p) for p in parts):
            raise ValueError("section_ids must be unique safe file identifiers in actual argument order")
        # Format profiles describe provenance, not a reviewer pass. The author
        # records only requirements it actually read, retaining unknowns.
        rules = _rules(requirements or [])
        previous = project_spec(state)
        if previous["mode"] == "native" and not conversion:
            return {"status": "existing_project", "manuscript_project": previous, "selected_format": format_context(state),
                    "next": "Edit this real project. No template replaced it. For an explicitly requested venue conversion, create a new destination with conversion=true and transfer the whole manuscript; original files remain preserved."}
        old_root = Path(previous["root"])
        if old_root.exists() and any(p.stat().st_size for p in old_root.rglob("*.tex")) and not conversion:
            return {"status": "existing_project", "manuscript_project": previous,
                    "next": "Keep the existing author source. Select its native entry, or explicitly request a separate conversion destination. Nothing was overwritten."}
        # Resolve the whole selection before creating a directory or installing assets.
        try:
            if venue.strip() and not neutral_draft:
                if target_family and format_id != target_family:
                    raise ValueError(f"Venue suggests {target_family}, not {format_id}.")
                if format_id == "generic":
                    raise ValueError(
                        "No journal template selected. Check the official instructions or "
                        "choose a neutral working draft explicitly."
                    )
            journal_option, columns = _layout(
                format_id, stage, journal_option, columns, article_type,
            )
        except ValueError as exc:
            return {"status": "needs_selection", "error": str(exc)}
        target = _import_destination(state, destination)
        if target.exists() and any(target.iterdir()):
            raise ValueError("Destination contains files; author edits are never overwritten")
        if anonymous and authors:
            raise ValueError("Anonymous output must not install author identities")
        if format_id == "tmlr" and stage != "accepted":
            if anonymous is False or authors:
                raise ValueError("TMLR submissions require anonymity; accepted mode is separate")
            anonymous = True

        main = _entry(
            format_id, language, title, authors or [], stage, anonymous, style,
            journal_option, parts, columns,
        )
        # Validate upstream resources before creating an author destination.
        if format_id != "generic":
            _asset_rows(format_id)
        ensure_directory(state, target)
        resource = _install_assets(format_id, target)
        (target / "main.tex").write_text(main)
        sections = ensure_directory(state, target / "sections")
        for part in parts:
            (sections / (part + ".tex")).write_text("")
        (target / "refs.bib").write_text("")
        selected = await _configure_manuscript_project(state, source_path=str(target), main_tex="main.tex",
            engine="xelatex" if format_id == "generic" else "pdflatex", project_cwd="root", source_role="template")
        if selected.get("status") != "success":
            return selected
        profile = {"schema_version": 1, "format_id": format_id, "venue": venue, "article_type": article_type,
                   "stage": stage, "language": language, "anonymous": anonymous, "journal_option": journal_option,
                   "columns": columns, "reference_style": style,
                   "official_guidance_url": CATALOG[format_id]["source_url"],
                   "resources": resource, "requirements": rules, "manuscript_project": project_spec(state),
                   "previous_project": previous if conversion else None, "compliance": "not_certified",
                   "note": "Actual template resources, not scientific content or journal approval. Confirm target-specific rules and inspect the real final PDF."}
        write_json(state, paper_dir(state) / "manuscript_format.json", profile)
        state.append_transcript("writing_format_prepared", format_id=format_id, stage=stage, working_root=selected["working_root"])
        return {"status": "success", "format": profile, "main_path": str(target / "main.tex"),
                "section_paths": {p: str(sections / (p + ".tex")) for p in parts},
                "next": (
                    "直接写入 section_paths，核实一节就保存一节。"
                    "从回答原问题的比较写起。哪些量由定义和现有数据就能算出，哪些才缺材料？"
                    "讨论解释差异；结论给出原条件下的判断，不再逐项报数；最后提炼摘要。"
                    "只交源码用 submit_manuscript(source_only=true)；要 PDF 则核对实页。")}
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return {"status": "error", "error": str(exc)}


register_tool(ToolDefinition(name="list_manuscript_formats", replayable_read=True,
    description="List actual versioned format resource families and the real selected project. A template is not journal certification; research guidance/outline are independent.",
    parameters_schema={"type": "object", "properties": {}}, allowed_node_types=["writing"], risk_level="low"), _list_manuscript_formats)

register_tool(ToolDefinition(name="record_manuscript_target",
    description="Save actual venue/type/stage and sourced rules separately from the unchanged native project. Optional working memory, not a form or compliance certificate. Use after reading the official instructions; distinguish requirements, recommendations, unknowns and inapplicable items.",
    parameters_schema={"type": "object", "properties": {"venue": {"type": "string"}, "article_type": {"type": "string"},
        "stage": {"type": "string", "enum": ["working", "initial", "revision", "accepted"]}, "anonymous": {"type": "boolean"},
        "requirements": {"type": "array", "items": {"type": "object"}}}}, allowed_node_types=["writing"], risk_level="low"), _record_manuscript_target)

register_tool(ToolDefinition(name="fetch_manuscript_resource",
    description="Download a real public HTTPS template ZIP, class/style/bibliography file or Word/PDF resource into a new paper-local path, up to32MiB. Preserves source URL/hash, never executes downloaded code and never overwrites author files. Read HTML instructions with web_fetch first; importing a downloaded source ZIP uses configure_manuscript_project.",
    parameters_schema={"type": "object", "properties": {"url": {"type": "string", "pattern": "^https://"},
        "destination": {"type": "string"}, "expected_sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}, "required": ["url", "destination"]},
    allowed_node_types=["writing"], risk_level="low"), _fetch_manuscript_resource)

register_tool(ToolDefinition(name="prepare_manuscript_format",
    description=(
        "For a new paper (even a few sections or source only), call before writing. "
        "Creates a LaTeX project with bundled class and bibliography resources. Write to "
        "section_paths, not the paper/ root. For an existing paper or supplied template use "
        "configure_manuscript_project unless converting to a new venue. Never overwrites edits. "
        "Check the venue, article type and stage. Generic is neutral; quality is not a venue."),
    parameters_schema={"type": "object", "properties": {
        "format_id": {"type": "string", "enum": list(CATALOG)}, "title": {"type": "string"},
        "language": {"type": "string", "enum": ["en", "zh"]}, "venue": {"type": "string"}, "article_type": {"type": "string"},
        "stage": {"type": "string", "enum": ["working", "initial", "revision", "accepted"]}, "anonymous": {"type": "boolean"},
        "authors": {"type": "array", "items": {"type": "string"},
                    "description": "Author names supplied by the user or identified in the study. Omit unknown names. Use anonymous for blinded review. Missing affiliations and contact details belong in delivery notes unless the user requests a placeholder template."},
        "columns": {"type": "integer", "enum": [1, 2], "description": "Requested body columns."},
        "journal_option": {"type": "string", "description": (
            "Elsevier: preprint, review, 1p, 3p or 5p; for double-column use columns=2 "
            "(5p unless 3p specified). REVTeX: APS journal code; IEEE: journal or conference; "
            "ACM: final publication option only at acceptance.")},
        "reference_style": {"type": "string"}, "section_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional actual source-fragment order, independent of format. Omit for abstract plus one freely organized body; no mandatory IMRAD chapters."},
        "destination": {"type": "string"}, "conversion": {"type": "boolean"},
        "requirements": {"type": "array", "items": {"type": "object"}, "description": "Optional actual sourced rules: text, kind, source_url, applies_to. Unknowns remain unknown; no mandatory form."}}},
    allowed_node_types=["writing"], risk_level="low"), _prepare_manuscript_format)
