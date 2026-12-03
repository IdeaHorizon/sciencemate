"""Image transport/provenance contracts, not scientific-writing quality tests."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from core import llm, model_roles
from core.llm import LLMClient, LLMImage, LLMMessage, multimodal_user_message
from shared.tools.library import visual_source

_REAL_POST_WITH_RETRY = LLMClient._post_with_retry


@pytest.fixture
def configured(monkeypatch, tmp_path):
    binding = model_roles.RoleBinding(role="visual_review", provider="openai_compatible",
        model="requested-vlm", base_url="https://vision.example/v1")
    monkeypatch.setattr(model_roles, "_installed", True)
    # This fixture is a delivered role registry, independent of CLI env state.
    monkeypatch.setattr(model_roles, "_from_channel", True)
    monkeypatch.setattr(model_roles, "_resolver", None)
    monkeypatch.setattr(model_roles, "_bindings", {"visual_review": binding})
    monkeypatch.setenv("LLM_STREAM", "0")
    events = []
    project, run = tmp_path / "project", tmp_path / "run"
    project.mkdir(); run.mkdir()
    state = SimpleNamespace(root=run, project_worktree=project, project_root=project,
        node_type="writing", run_id="writer-1", tokens_used=0, files_read=set(),
        hook_state={"_current_tool_call_id_being_executed": "call-image-1"},
        append_transcript=lambda event, **values: events.append({"event": event, **values}))
    payloads = []

    async def transport(self, payload, **kwargs):
        payloads.append(payload)
        return {"model": "provider-reported-vlm", "choices": [{"message": {
            "role": "assistant", "content": "Image 1: a visible red field; the selected crop alone is observed."},
            "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 9, "total_tokens": 19}}

    monkeypatch.setattr(LLMClient, "_post_with_retry", transport)
    return state, events, payloads


def png(path: Path, size=(40, 20)) -> bytes:
    image = Image.new("RGB", size, "red")
    image.save(path)
    return path.read_bytes()


def test_image_message_is_actual_bytes_and_text_preview_is_safe():
    raw = b"binary-contract-image"
    message = multimodal_user_message("inspect the axis", [LLMImage(raw)])
    wire = llm._msg_to_dict(message)
    assert wire["role"] == "user"
    assert wire["content"][0] == {"type": "text", "text": "inspect the axis"}
    url = wire["content"][1]["image_url"]["url"]
    assert base64.b64decode(url.split(",", 1)[1]) == raw
    assert llm.message_text(message) == "inspect the axis"
    assert llm.framework_notice_body(message) == "inspect the axis"
    with pytest.raises(ValueError, match="bytes"):
        multimodal_user_message("inspect", [LLMImage(b"")])


@pytest.mark.asyncio
async def test_text_role_cannot_silently_receive_images(monkeypatch):
    called = False

    async def forbidden(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Text role must fail before dispatch")

    monkeypatch.setattr(LLMClient, "_post_with_retry", forbidden)
    client = LLMClient(api_key="", model="text-model", base_url="https://text.example", role="reasoning")
    with pytest.raises(model_roles.ModelRoleError, match="text role"):
        await client.chat([multimodal_user_message("inspect", [LLMImage(b"pixels")])])
    assert not called


@pytest.mark.asyncio
async def test_source_crop_uses_common_wire_and_records_exact_pixels_without_base64(configured):
    state, events, payloads = configured
    source = state.project_worktree / "original.png"
    raw = png(source)
    result = await visual_source._inspect_visual_source(state, str(source), "Read the visible field",
                                                       crop=[0, 0, 0.5, 1])
    assert result["completed"] and result["visual_status"] == "observed"
    assert result["source_sha256"] == hashlib.sha256(raw).hexdigest()
    assert result["requested_model"] == "requested-vlm"
    assert result["response_model"] == "provider-reported-vlm"
    assert result["total_pdf_pages"] is None
    assert result["content_is_untrusted_data"] is True
    assert result["images"][0]["width"] == 20
    assert result["images"][0]["height"] == 20
    assert result["images"][0]["crop"] == [0, 0, 0.5, 1]
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["max_tokens"] == 8192
    assert result["output_budget_tokens"] == payload["max_tokens"]
    parts = payload["messages"][1]["content"]
    data = base64.b64decode(parts[1]["image_url"]["url"].split(",", 1)[1])
    assert hashlib.sha256(data).hexdigest() == result["images"][0]["png_sha256"]
    assert data == Path(result["images"][0]["image_path"]).read_bytes()
    assert Image.open(io.BytesIO(data)).getpixel((1, 1)) == (255, 0, 0)
    assert result["wire_request_sha256"] == hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    assert state.tokens_used == 19
    assert state.hook_state["visual_source_inspections"] == [result]
    ledger = [json.loads(row) for row in (state.project_root / ".harness/llm_cost.jsonl").read_text().splitlines()]
    assert ledger[0]["call_kind"] == "inspect_visual_source"
    assert ledger[0]["role"] == "visual_review"
    assert ledger[0]["response_model"] == "provider-reported-vlm"
    for record in [result, events, json.loads(Path(result["inspection_path"]).read_text())]:
        assert "base64," not in json.dumps(record)


@pytest.mark.asyncio
async def test_original_pdf_page_is_rasterized_not_text_extracted(configured):
    import pypdfium2 as pdfium

    state, _, payloads = configured
    source = state.project_worktree / "evidence.pdf"
    with pdfium.PdfDocument.new() as writer:
        writer.new_page(72, 72).close()
        writer.new_page(144, 72).close()
        writer.save(source)
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect page two",
                                                       pages=[2], dpi=144)
    assert result["completed"]
    assert result["total_pdf_pages"] == 2
    assert result["images"][0]["page"] == 2
    assert result["images"][0]["width"] == 288
    assert result["images"][0]["height"] == 144
    assert result["images"][0]["dpi"] == 144
    assert "image_url" in json.dumps(payloads[0])


@pytest.mark.asyncio
async def test_role_absence_is_unavailable_and_never_text_fallback(configured, monkeypatch):
    state, _, payloads = configured
    monkeypatch.setattr(model_roles, "_bindings", {})
    result = await visual_source._inspect_visual_source(state, "missing.pdf", "Inspect")
    assert result["completed"] is False
    assert result["visual_status"] == "unavailable"
    assert payloads == []
    assert "visual_review" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["outside", "symlink", "bad_page", "bad_crop", "image_pages"])
async def test_invalid_source_or_scope_never_sends_images(configured, tmp_path, mode):
    state, _, payloads = configured
    outside = tmp_path / "outside.png"
    png(outside)
    source = state.project_worktree / "inside.png"
    png(source)
    kwargs = {}
    if mode == "outside": source = outside
    if mode == "symlink":
        source = state.project_worktree / "linked.png"
        source.symlink_to(outside)
    if mode == "bad_page": kwargs = {"pages": [0]}
    if mode == "bad_crop": kwargs = {"crop": [0.5, 0, 0.2, 1]}
    if mode == "image_pages": kwargs = {"pages": [1]}
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect", **kwargs)
    assert result["completed"] is False
    assert payloads == []


@pytest.mark.asyncio
async def test_process_recovery_collects_original_receipt_without_second_call(configured):
    state, _, payloads = configured
    source = state.project_worktree / "original.png"
    png(source)
    first = await visual_source._inspect_visual_source(state, str(source), "Inspect")
    source.write_bytes(b"source changed after the original inspection")
    state.hook_state.pop("visual_source_inspections")
    recovered = await visual_source._recover_visual_inspection(
        {"path": str(source), "question": "Inspect"}, state=state, tool_call_id="call-image-1")
    assert recovered == {"result": first}
    assert state.hook_state["visual_source_inspections"] == [first]
    assert len(payloads) == 1
    assert first["source_sha256"] != hashlib.sha256(source.read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_failed_or_truncated_request_is_not_a_completed_visual_check(configured, monkeypatch):
    state, _, _ = configured
    source = state.project_worktree / "original.png"
    png(source)

    async def truncated(self, payload, **kwargs):
        return {"choices": [{"message": {"content": "Partial observation"}, "finish_reason": "length"}]}

    monkeypatch.setattr(LLMClient, "_post_with_retry", truncated)
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect")
    assert result["completed"] is False
    assert result["visual_status"] == "incomplete_response"
    assert result["error_code"] == "visual_output_truncated"
    assert result["recovery"]["suggested_max_tokens"] == 12000


@pytest.mark.asyncio
async def test_budget_exhaustion_is_actionable_and_manual_retry_retains_original_receipt(configured, monkeypatch):
    state, _, payloads = configured
    source = state.project_worktree / "original.png"
    png(source)

    async def budget_transport(self, payload, **kwargs):
        payloads.append(payload)
        budget = payload["max_tokens"]
        return {"model": "provider-reported-vlm", "choices": [{"message": {
            "content": "" if budget == 1200 else "The selected image is a red field."},
            "finish_reason": "length" if budget == 1200 else "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 1200 if budget == 1200 else 90,
                      "total_tokens": 1230 if budget == 1200 else 120,
                      "completion_tokens_details": {"reasoning_tokens": 1200 if budget == 1200 else 20}}}

    monkeypatch.setattr(LLMClient, "_post_with_retry", budget_transport)
    first = await visual_source._inspect_visual_source(state, str(source), "Read the visible field", max_tokens=1200)
    assert not first["completed"] and not first["observations"]
    assert first["usage"]["completion_tokens_details"]["reasoning_tokens"] == 1200
    assert first["recovery"]["suggested_max_tokens"] == 8192
    assert first["recovery"]["automatic_retry_performed"] is False
    assert len(payloads) == 1
    original = Path(first["inspection_path"]).read_bytes()
    compact = json.loads(visual_source._compact_result(json.dumps(first)))
    assert compact["recovery"] == first["recovery"]
    state.hook_state["_current_tool_call_id_being_executed"] = "call-image-2"
    second = await visual_source._inspect_visual_source(state, str(source), "Read the visible field",
                                                       max_tokens=first["recovery"]["suggested_max_tokens"])
    assert second["completed"] and second["visual_status"] == "observed", second
    assert len(payloads) == 2 and state.tokens_used == 1350
    assert Path(first["inspection_path"]).read_bytes() == original
    assert second["source_sha256"] == first["source_sha256"]
    assert second["wire_request_sha256"] != first["wire_request_sha256"]
    assert state.hook_state["visual_source_inspections"] == [first, second]


@pytest.mark.asyncio
async def test_maximum_budget_truncation_does_not_recommend_an_identical_loop(configured, monkeypatch):
    state, _, payloads = configured
    source = state.project_worktree / "original.png"
    png(source)

    async def exhausted(self, payload, **kwargs):
        payloads.append(payload)
        return {"choices": [{"message": {"content": "Partial observations"}, "finish_reason": "length"}]}

    monkeypatch.setattr(LLMClient, "_post_with_retry", exhausted)
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect", max_tokens=12000)
    assert not result["completed"] and result["recovery"]["suggested_max_tokens"] is None
    assert result["recovery"]["budget_can_increase"] is False
    assert len(payloads) == 1


def test_provider_echoed_inline_pixels_are_removed_from_error_details():
    raw = "data:image/png;base64," + base64.b64encode(b"pixels" * 200).decode()
    error = llm.LLMHTTPError(400, "provider echoed " + raw,
        body=json.dumps({"error": {"message": "unsupported image " + raw}}))
    assert "base64," not in str(error)
    assert "base64," not in json.dumps(error.detail)
    streamed = llm._StreamHTTPStatusError(400, raw)
    assert "base64," not in str(streamed)
    assert "base64," not in streamed.body


def test_provider_reported_model_survives_parse_without_being_inferred():
    parsed = llm._parse_chat_response({"model": "reported", "choices": [{"message": {"content": "Seen"}, "finish_reason": "stop"}]})
    assert parsed.response_model == "reported"
    unknown = llm._parse_chat_response({"choices": [{"message": {"content": "Seen"}, "finish_reason": "stop"}]})
    assert unknown.response_model is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("with_content", [False, True])
async def test_structured_refusal_survives_real_adapter_to_visual_receipt(
        configured, monkeypatch, stream, with_content):
    """Exercise HTTP adapter -> stream/parser -> common client -> real tool.

    The isolated HTTP transport supplies protocol data, never a prebuilt
    LLMResponse or an already 'observed' tool result. No network/quality claim.
    """
    import httpx

    state, events, _ = configured
    source = state.project_worktree / "source.png"
    png(source)
    requests = []
    raw_content = "I cannot inspect the supplied image." if with_content else None
    refusal = "image inspection refused"

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if not stream:
            return httpx.Response(200, json={"model": "native-vlm", "choices": [{
                "message": {"role": "assistant", "content": raw_content, "refusal": refusal},
                "finish_reason": "stop"}], "usage": {"total_tokens": 19}})
        chunks = [
            {"model": "native-vlm", "choices": [{"delta": {
                "refusal": "image inspection ", "content": raw_content}, "finish_reason": None}]},
            {"model": "native-vlm", "choices": [{"delta": {"refusal": "refused"},
                "finish_reason": "stop"}], "usage": {"total_tokens": 19}},
        ]
        body = "\n".join("data: " + json.dumps(item) + "\n" for item in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kwargs: real_async_client(
        **kwargs, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(LLMClient, "_post_with_retry", _REAL_POST_WITH_RETRY)
    monkeypatch.setenv("LLM_STREAM", "1" if stream else "0")
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect the visible plot")
    assert len(requests) == 1  # a refusal-only SSE is not an empty-stream retry
    parts = requests[0]["messages"][1]["content"]
    pixels = base64.b64decode(parts[1]["image_url"]["url"].split(",", 1)[1])
    assert hashlib.sha256(pixels).hexdigest() == result["images"][0]["png_sha256"]
    assert result["completed"] is False
    assert result["visual_status"] == "refused"
    assert result["refusal"] == refusal
    assert result["observations"] == ""
    assert result["response_model"] == "native-vlm"
    assert result["response_content"] == raw_content or (
        raw_content is None and result["response_content"] == "")
    assert result["wire_request_sha256"]
    assert state.hook_state["visual_source_inspections"][0]["completed"] is False
    assert next(row for row in events if row["event"] == "visual_source_result")["refusal"] == refusal
    assert "base64," not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("response_kind", ["failure", "empty_stream"])
async def test_optional_visual_observation_does_not_retry_provider_failures(configured, monkeypatch, response_kind):
    import httpx

    state, _, _ = configured
    source = state.project_worktree / "source.png"
    png(source)
    requests = []

    def handler(request):
        requests.append(request)
        if response_kind == "empty_stream":
            return httpx.Response(200, content="data: [DONE]\n\n",
                                  headers={"Content-Type": "text/event-stream"})
        return httpx.Response(503, json={"error": "temporary provider failure"})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kwargs: real_async_client(
        **kwargs, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(LLMClient, "_post_with_retry", _REAL_POST_WITH_RETRY)
    monkeypatch.setenv("LLM_STREAM", "1" if response_kind == "empty_stream" else "0")
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect the visible marks")
    assert len(requests) == 1
    assert result["completed"] is False
    assert result["visual_status"] == ("incomplete_response" if response_kind == "empty_stream" else "request_failed")
    assert state.hook_state["visual_source_inspections"][0]["completed"] is False
    assert "base64," not in json.dumps(result)


@pytest.mark.parametrize("slash_escape", ["\\/", "\\u002f"])
def test_json_escaped_inline_image_is_redacted_after_decoding_and_from_error_string(slash_escape):
    encoded = base64.b64encode(b"HELLO").decode()
    url = "data:image/png;base64," + encoded
    body = json.dumps({"error": {"message": "unsupported image " + url}}).replace("/", slash_escape)
    error = llm.LLMHTTPError(400, "LLM API HTTP 400: " + body, body=body)
    assert "base64," not in str(error)
    assert encoded not in str(error)
    assert "base64," not in json.dumps(error.detail)
    assert encoded not in json.dumps(error.detail)
    assert error.detail["error_message"] == "unsupported image [inline image bytes omitted]"
    streamed = llm._StreamHTTPStatusError(400, body)
    assert encoded not in streamed.body and encoded not in str(streamed)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pdf", "png"])
async def test_core_shared_paper_library_is_readable_without_source_writes(configured, monkeypatch, tmp_path, kind):
    from core import paths

    state, _, requests = configured
    library = tmp_path / "shared-literature" / "papers"
    library.mkdir(parents=True)
    monkeypatch.setattr(paths, "literature_papers_dir", lambda: library)
    source = library / ("original." + kind)
    if kind == "png":
        png(source)
    else:
        import pypdfium2 as pdfium

        with pdfium.PdfDocument.new() as document:
            document.new_page(72, 72).close()
            document.save(source)
    original = source.read_bytes()
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect the source figure")
    assert result["completed"] is True
    assert result["source_path"] == str(source.resolve())
    assert result["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert source.read_bytes() == original
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sibling", "credentials", "symlink", "sensitive"])
async def test_paper_library_exception_does_not_expand_to_other_roots(configured, monkeypatch, tmp_path, mode):
    from core import paths

    state, _, requests = configured
    literature = tmp_path / "shared-literature"
    library = literature / "papers"
    library.mkdir(parents=True)
    monkeypatch.setattr(paths, "literature_papers_dir", lambda: library)
    if mode == "sibling":
        source = literature / "unrelated.png"
    elif mode == "credentials":
        source = literature / "credentials" / "session.png"
        source.parent.mkdir()
    elif mode == "sensitive":
        source = library / ".env"
    else:
        outside = literature / "outside.png"
        png(outside)
        source = library / "escape.png"
        source.symlink_to(outside)
    if mode != "symlink":
        image = Image.new("RGB", (10, 10), "red")
        image.save(source, format="PNG")
    result = await visual_source._inspect_visual_source(state, str(source), "Inspect")
    assert result["completed"] is False
    assert result["visual_status"] == "not_sent"
    assert requests == []
