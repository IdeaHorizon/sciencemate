"""Resource download/target preservation mechanics, not journal compliance QA."""
import asyncio
import hashlib
import io
import socket
import zipfile

import httpx
import pytest

from core.bootstrap import bootstrap
from core.tool_registry import execute
from nodes.writing.tests.test_author_sources import _state
from nodes.writing.tools.w_common import paper_dir


@pytest.mark.parametrize("scenario", ["success", "hash_mismatch", "html", "private_redirect", "bad_credentials"])
def test_resource_download_is_bounded_recorded_and_does_not_execute_or_overwrite(tmp_path, monkeypatch, scenario):
    bootstrap()
    state = _state(tmp_path)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("main.tex", r"\documentclass{article}\begin{document}Resource fixture only.\end{document}")
    payload = archive.getvalue()
    requests = []
    def handle(request):
        requests.append(str(request.url))
        if scenario == "html":
            return httpx.Response(200, text="An HTML page", headers={"content-type": "text/html"})
        if scenario == "private_redirect":
            return httpx.Response(302, headers={"location": "https://127.0.0.1/private.zip"})
        return httpx.Response(200, content=payload, headers={"content-type": "application/zip"})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1" if host == "127.0.0.1" else "8.8.8.8", port))])
    url = "https://publisher.invalid/template.zip" if scenario != "bad_credentials" else "https://user:secret@publisher.invalid/template.zip"
    args = {"url": url, "destination": "format-resources/template.zip"}
    if scenario == "hash_mismatch":
        args["expected_sha256"] = "0" * 64
    result = asyncio.run(execute("fetch_manuscript_resource", state, **args))
    target = paper_dir(state) / "format-resources/template.zip"
    if scenario == "success":
        assert result["status"] == "success" and result["executed"] is False
        assert target.read_bytes() == payload and result["sha256"] == hashlib.sha256(payload).hexdigest()
        again = asyncio.run(execute("fetch_manuscript_resource", state, **args))
        assert again["status"] == "success" and again["reused_existing_resource"]
        assert len(requests) == 1
        other = asyncio.run(execute("fetch_manuscript_resource", state, url="https://publisher.invalid/different.zip", destination=args["destination"]))
        assert other["status"] == "error" and target.read_bytes() == payload
    else:
        assert result["status"] == "error", result
        assert not target.exists()
        assert not any("127.0.0.1" in request or "secret" in request for request in requests)


def test_target_rules_are_separate_from_existing_native_files_and_unknowns_stay_unknown(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    initial = asyncio.run(execute("prepare_manuscript_format", state, venue="https://www.jmlr.org/tmlr/author-guide.html", stage="initial"))
    assert initial["status"] == "success" and initial["format"]["format_id"] == "tmlr"
    from pathlib import Path
    main = Path(initial["main_path"])
    raw = main.read_bytes()
    rule = {"text": "Exact article type remains to be determined", "kind": "unknown"}
    result = asyncio.run(execute("record_manuscript_target", state, venue="A target under consideration", requirements=[rule]))
    assert result["status"] == "success" and result["format"]["compliance"] == "not_certified"
    assert result["format"]["requirements"] == [rule]
    assert main.read_bytes() == raw


def test_explicit_wrong_submission_style_is_not_relabelled_as_tmlr(tmp_path):
    bootstrap()
    state = _state(tmp_path)
    result = asyncio.run(execute("prepare_manuscript_format", state, venue="TMLR", format_id="generic", stage="initial"))
    assert result["status"] == "needs_selection"
    assert not (paper_dir(state) / "manuscript_project.json").exists()


def test_single_tex_import_exports_just_the_selected_paper(tmp_path):
    from pathlib import Path

    from nodes.writing.tools.w_deliver import _submit_manuscript

    bootstrap()
    state = _state(tmp_path)
    paper = paper_dir(state)
    paper.mkdir(parents=True, exist_ok=True)
    source = paper / "draft.tex"
    raw = rb"\documentclass{article}\begin{document}A focused edit.\end{document}"
    source.write_bytes(raw)
    (paper / "unrelated.tex").write_bytes(raw)
    opened = asyncio.run(execute(
        "configure_manuscript_project", state, source_path=str(source), source_role="manuscript",
    ))
    assert opened["status"] == "success", opened
    assert opened["main_tex"] == source.name
    assert opened["copied"] and opened["import_kind"] == "tex"
    delivery = asyncio.run(_submit_manuscript(state, source_only=True))
    assert delivery["status"] == "success", delivery
    with zipfile.ZipFile(Path(delivery["source_bundle_path"])) as bundle:
        assert bundle.read(source.name) == raw
        assert "unrelated.tex" not in bundle.namelist()
    assert source.read_bytes() == raw


@pytest.mark.parametrize("body", [
    rb"\section{A fragment}",
    rb"\documentclass{article}\begin{document}\input{part}\end{document}",
])
def test_standalone_import_does_not_silently_drop_required_sources(tmp_path, body):
    bootstrap()
    state = _state(tmp_path)
    source = paper_dir(state) / "draft.tex"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(body)
    result = asyncio.run(execute(
        "configure_manuscript_project", state, source_path=str(source), main_tex="draft.tex",
    ))
    assert result["status"] == "error"
    assert not (paper_dir(state) / "native-project").exists()
    assert source.read_bytes() == body


def test_template_edit_path_is_the_entry_that_gets_delivered(tmp_path):
    from core.project_workspace import resolve_tool_path
    from nodes.writing.tools.w_deliver import _submit_manuscript
    from nodes.writing.tools.w_project import manuscript_main

    bootstrap()
    state = _state(tmp_path)
    source = paper_dir(state) / "journal.zip"
    source.parent.mkdir(parents=True, exist_ok=True)
    raw = rb"\documentclass{article}\begin{document}Example.\end{document}"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("format/article.tex", raw)
    opened = asyncio.run(execute(
        "configure_manuscript_project", state, source_path=str(source), source_role="template",
    ))
    entry = resolve_tool_path(state, opened["entry_path"])
    assert entry == manuscript_main(state)
    draft = raw.replace(b"Example.", b"Study.")
    entry.write_bytes(draft)
    delivery = asyncio.run(_submit_manuscript(state, source_only=True))
    with zipfile.ZipFile(delivery["source_bundle_path"]) as archive:
        assert archive.read(opened["main_tex"]) == draft
        assert "main.tex" not in archive.namelist()
    with zipfile.ZipFile(source) as archive:
        assert archive.read("format/article.tex") == raw
