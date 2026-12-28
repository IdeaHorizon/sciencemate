"""Offline TeX resource acquisition must never launch an online compiler."""
import asyncio
import hashlib
from pathlib import Path

import httpx
import pytest

from core import sandbox
from shared.lib import pdf_toolchain, tectonic_bundle as bundle
from shared.tools.library import latex


def test_index_is_pinned_and_requests_are_bounded():
    groups = list(bundle._ranges())
    entries = [entry for group in groups for entry in group]
    assert len({name for _, _, _, name in entries}) == len(entries) == 566
    assert sum(group[-1][1] - group[0][0] for group in groups) < 52_000_000
    assert all(Path(name).name == name and start < end and len(digest) == 64
               for start, end, digest, name in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["ignored", "truncated", "oversize", "wrong_hash", None])
async def test_only_exact_public_range_can_supply_resources(failure):
    def respond(request):
        assert str(request.url) == bundle._URL
        assert request.headers["Range"] == "bytes=12-15"
        data = {"truncated": b"tex", "oversize": b"text!", "wrong_hash": b"xxxx"}.get(failure, b"text")
        return httpx.Response(200 if failure == "ignored" else 206,
                              headers={"Content-Range": "bytes 12-15/22"}, content=data)

    group = [(12, 16, hashlib.sha256(b"text").hexdigest(), "sample.tex")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        if failure:
            with pytest.raises(ValueError):
                await bundle._fetch(client, group)
        else:
            assert await bundle._fetch(client, group) == [("sample.tex", b"text")]


@pytest.fixture
def native(monkeypatch, tmp_path):
    monkeypatch.setattr(bundle, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(pdf_toolchain, "needs_offline_bundle", lambda: True)
    monkeypatch.setattr(latex, "_resolve_compiler", lambda *a, **kw: ("tectonic", "tectonic"))
    return tmp_path


@pytest.mark.asyncio
async def test_refusal_and_corruption_do_not_publish_a_bundle(native, monkeypatch):
    def deny(state, roots, *, network_access):
        assert network_access and roots == [bundle._target().parent]
        raise sandbox.SandboxContractError("no download")

    monkeypatch.setattr(sandbox, "check_command_grants", deny)
    assert "no download" in await pdf_toolchain.acquire_packages(None)
    path = bundle._target()
    assert not path.exists()
    path.parent.mkdir()
    path.write_bytes(b"untrusted")
    assert bundle.verified_bundle() is None


@pytest.mark.asyncio
async def test_download_cancellation_waits_for_cleanup(native, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def wait(state):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(bundle, "install", wait)
    attempts = []
    task = asyncio.create_task(pdf_toolchain.acquire_packages(None, attempts=attempts))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert attempts[0]["status"] != "completed"
    assert not bundle._target().exists()


@pytest.mark.asyncio
async def test_cold_retry_uses_verified_bundle_and_only_offline_compiler(native, monkeypatch):
    installed = None
    commands = []

    async def fetch(state):
        nonlocal installed
        installed = native / "public.zip"
        return installed

    async def compile_(state, command, cwd, timeout, **kwargs):
        commands.append(command)
        assert kwargs["network"] is False
        assert "--only-cached" in command and "--untrusted" in command
        if len(commands) == 1:
            return "done", 1, b"", b'error: failed to open input file "tectonic-format-latex.tex"'
        return "done", 0, b"", b""

    monkeypatch.setattr(bundle, "verified_bundle", lambda: installed)
    monkeypatch.setattr(bundle, "install", fetch)
    monkeypatch.setattr(latex, "_run_process", compile_)
    run = await latex.run_tex(None, native, "paper.tex", "xelatex", 10)
    assert run.returncode == 0 and len(commands) == 2
    assert "--bundle" not in commands[0]
    assert commands[1][commands[1].index("--bundle") + 1] == str(installed)
    assert run.dependency_acquisitions[0]["status"] == "completed"
