"""Pinned Tectonic format 33 resources for native Windows.

The Windows sandbox cannot restrict reads for networked commands. The host
fetches a fixed set of public byte ranges, never names supplied by a manuscript.
Tectonic only sees the finished, read-only ZIP in a normal offline invocation.

tectonic-33.txt is the union of the framework's clean template runs, ordered by
the upstream tlextras index (offset, size, SHA-256, basename). When changing the
toolchain, regenerate from an empty cache and verify the installed PDF profiles.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
import zipfile
from pathlib import Path

import httpx

from core.isolation._native import cache_root
from shared.lib.private_files import mkdir_private

_URL = "https://data1b.fullyjustified.net/tlextras-2022.0r0.tar"
_INDEX = "5c5bd393e3beec640a032f0793c2da759ebec1670850788df7fa48edaa927249"
_DIGEST = "e4a211d581d6226b470628f61d3d9de84b95c0a27b2ca086dd8d6043c50fd485"


def _target() -> Path:
    folder = cache_root().resolve() / "sciencemate-tectonic"
    if folder.is_symlink() or folder.resolve() != folder:
        raise ValueError("TeX package cache was redirected")
    return folder / f"{_DIGEST}.zip"


def verified_bundle() -> Path | None:
    path = _target()
    if not path.is_symlink() and path.is_file() and _verified(path):
        return path
    return None


def _verified(path: Path) -> bool:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == _DIGEST


def _ranges():
    manifest = Path(__file__).with_name("tectonic-33.txt").read_text(encoding="ascii")
    if hashlib.sha256(manifest.encode("ascii")).hexdigest() != _INDEX:
        raise ValueError("Unexpected TeX resource index")
    # Coalesce nearby entries to avoid one round trip per input file.
    group = []
    end = 0
    for line in manifest.splitlines():
        offset, size, digest, name = line.split()
        start = int(offset)
        if group and start - end > 100_000:
            yield group
            group = []
        end = start + int(size)
        group.append((start, end, digest, name))
    yield group


async def _fetch(client, group):
    start, end = group[0][0], group[-1][1]
    headers = {"Range": f"bytes={start}-{end - 1}", "Accept-Encoding": "identity"}
    for attempt in range(3):
        try:
            async with client.stream("GET", _URL, headers=headers) as response:
                response.raise_for_status()
                if response.status_code != 206 or not response.headers.get(
                    "Content-Range", ""
                ).startswith(f"bytes {start}-{end - 1}/"):
                    raise ValueError("TeX server did not honor the requested range")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > end - start:
                        raise ValueError("Oversize TeX download")
                    data.extend(chunk)
                if len(data) != end - start:
                    raise ValueError("Incomplete TeX download")
                break
        except httpx.HTTPError:
            if attempt == 2:
                raise
            await asyncio.sleep(1 + attempt)
    result = []
    for lo, hi, digest, name in group:
        blob = data[lo - start:hi - start]
        if hashlib.sha256(blob).hexdigest() != digest:
            raise ValueError(f"TeX resource failed verification: {name}")
        result.append((name, blob))
    return result


async def install(state) -> Path:
    from core import sandbox

    path = _target()
    sandbox.check_command_grants(state, [path.parent], network_access=True)
    if verified_bundle():
        return path
    mkdir_private(path.parent)
    limits = httpx.Limits(max_connections=5)
    async with httpx.AsyncClient(limits=limits, timeout=60, follow_redirects=False) as client:
        jobs = [asyncio.create_task(_fetch(client, group)) for group in _ranges()]
        try:
            parts = await asyncio.gather(*jobs)
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
    # Keep the last good bundle intact on cancellation or concurrent installs.
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "templates.zip"
        with zipfile.ZipFile(temp, "w") as archive:
            def add(name, data):
                info = zipfile.ZipInfo(name)
                info.create_system = 3  # Stable ZIP headers on every OS.
                archive.writestr(info, data)

            add("SHA256SUM", (_INDEX + "\n").encode("ascii"))
            for part in parts:
                for name, blob in part:
                    add(name, blob)
        if not _verified(temp):
            raise ValueError("TeX bundle failed verification")
        if not verified_bundle():
            os.replace(temp, path)
    return path
