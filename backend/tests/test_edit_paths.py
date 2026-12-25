"""Provider edit paths for Variations and Edits (#40, ADR 0006). All providers are faked."""
# ruff: noqa: F811

import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from app.services import generation_requests
from app.services.postprocess import resize_to_preset
from app.services.presets import (
    MODEL_FOR_PROVIDER,
    PLATFORM_PRESETS,
    PRESET_TO_ASPECT_RATIO,
)
from app.services.provider_sizes import openai_size_for
from app.services.providers import gemini_image, openai_image
from app.services.providers.base import ProviderResult
from tests.fake_supabase import patch_everywhere
from tests.test_generation_worker import BRAND_ID, OWNER, PRIVATE, _row, db, worker  # noqa: F401

PRESETS = sorted(PLATFORM_PRESETS)
SOURCE_ID = "30000000-0000-0000-0000-000000000001"
FLARE = MODEL_FOR_PROVIDER["openai"]
GEMINI = MODEL_FOR_PROVIDER["gemini"]


def _png(width=64, height=64, color="red") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, format="PNG")
    return out.getvalue()


def _size(image_bytes: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(image_bytes)).size


# --- adapters ---------------------------------------------------------------


@pytest.fixture
def openai_http(monkeypatch):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append({"url": str(request.url), "json": body})
        width, height = (int(v) for v in body["size"].split("x"))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png(width, height)).decode()}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        openai_image.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", PRESETS)
async def test_an_openai_edit_sends_the_image_inline_to_the_edit_endpoint(openai_http, preset):
    width, height, _ = PLATFORM_PRESETS[preset]
    source = _png(color="blue")

    result = await openai_image.openai_edit(
        api_key="sk-test", prompt="Make it autumn", image_bytes=source, width=width, height=height, model=FLARE,
    )

    [request] = openai_http
    assert request["url"] == "https://api.openai.com/v1/images/edits"
    assert request["json"] == {
        "model": "gpt-image-2.6-flare",
        "prompt": "Make it autumn",
        "images": [{"image_url": "data:image/png;base64," + base64.b64encode(source).decode()}],
        "size": openai_size_for(FLARE, width, height),
        "n": 1,
        "store": False,
    }
    assert _size(resize_to_preset(result.image_bytes, width, height)) == (width, height)


@pytest.mark.asyncio
async def test_an_openai_edit_is_sent_once_even_when_it_fails(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500, json={"error": {"message": "boom"}})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        openai_image.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )

    with pytest.raises(httpx.HTTPStatusError):
        await openai_image.openai_edit(
            api_key="sk-test", prompt="p", image_bytes=_png(), width=1080, height=1080, model=FLARE,
        )

    assert len(calls) == 1


@pytest.fixture
def gemini_sdk(monkeypatch):
    sent = {}

    class FakeModels:
        def generate_content(self, **kwargs):
            sent.update(kwargs)
            part = SimpleNamespace(inline_data=SimpleNamespace(data=_png(2048, 2048)))
            candidate = SimpleNamespace(content=SimpleNamespace(parts=[part]), finish_reason=None)
            return SimpleNamespace(
                candidates=[candidate], prompt_feedback=SimpleNamespace(block_reason=None), response_id="r1",
            )

    class FakeClient:
        def __init__(self, **kwargs):
            sent["client"] = kwargs
            self.models = FakeModels()

    monkeypatch.setattr(gemini_image.genai, "Client", FakeClient)
    return sent


@pytest.mark.parametrize("preset", PRESETS)
def test_a_gemini_edit_sends_the_image_inline_with_the_instruction(gemini_sdk, preset):
    width, height, _ = PLATFORM_PRESETS[preset]
    ratio = PRESET_TO_ASPECT_RATIO[preset]
    source = _png(color="blue")

    result = gemini_image.gemini_edit(
        api_key="k", prompt="Make it autumn", image_bytes=source, aspect_ratio=ratio, model=GEMINI,
    )

    image, instruction = gemini_sdk["contents"]
    assert (image.inline_data.data, image.inline_data.mime_type) == (source, "image/png")
    assert instruction == "Make it autumn"
    assert gemini_sdk["model"] == "gemini-3-pro-image"
    assert gemini_sdk["config"].image_config.aspect_ratio == ratio
    assert gemini_sdk["config"].image_config.image_size == "2K"
    assert gemini_sdk["client"]["http_options"].retry_options.attempts == 1
    assert _size(resize_to_preset(result.image_bytes, width, height)) == (width, height)


def test_the_openai_limit_is_checked_on_the_image_at_the_boundary():
    limit = openai_image.OPENAI_EDIT_MAX_IMAGE_BYTES

    assert not openai_image.openai_edit_too_large(bytes(limit - 1))
    assert openai_image.openai_edit_too_large(bytes(limit))


@pytest.mark.parametrize("prompt", ["Make it autumn", "اجعلها خريفية بألوان دافئة"], ids=["ascii", "arabic"])
def test_the_gemini_count_is_the_body_the_sdk_sends(monkeypatch, prompt):
    """The real SDK, with its HTTP transport faked: nothing leaves the machine."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        image = base64.b64encode(_png(8, 8)).decode()
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": image}}]}}]})

    real_client = gemini_image.genai.Client

    def client(**kwargs):
        transport = httpx.Client(transport=httpx.MockTransport(handler))
        kwargs["http_options"] = kwargs["http_options"].model_copy(update={"httpx_client": transport})
        return real_client(**kwargs)

    monkeypatch.setattr(gemini_image.genai, "Client", client)
    image = _png(color="blue")

    gemini_image.gemini_edit(api_key="test", prompt=prompt, image_bytes=image, aspect_ratio="4:5", model=GEMINI)

    [body] = sent
    assert gemini_image.gemini_edit_request_bytes(prompt=prompt, image_bytes=image, aspect_ratio="4:5") == len(body)


def test_the_gemini_limit_covers_the_whole_request_at_the_boundary():
    image = _png()
    limit = gemini_image.GEMINI_MAX_REQUEST_BYTES
    base = gemini_image.gemini_edit_request_bytes(prompt="", image_bytes=image, aspect_ratio="1:1")
    at_limit = "a" * (limit - base)

    assert base > len(base64.b64encode(image))  # the encoded image plus the rest of the body
    # Sent as the six characters é, not its two UTF-8 bytes.
    assert gemini_image.gemini_edit_request_bytes(prompt="é", image_bytes=image, aspect_ratio="1:1") == base + 6
    assert not gemini_image.gemini_edit_too_large(prompt=at_limit, image_bytes=image, aspect_ratio="1:1")
    assert gemini_image.gemini_edit_too_large(prompt=at_limit + "a", image_bytes=image, aspect_ratio="1:1")


def test_a_large_image_alone_can_exceed_the_gemini_limit():
    # 15 MB of image becomes 20 MB once base64-encoded.
    assert gemini_image.gemini_edit_too_large(prompt="p", image_bytes=bytes(15_000_000), aspect_ratio="1:1")


# --- the worker -------------------------------------------------------------


class EditProvider:
    def __init__(self):
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return ProviderResult(image_bytes=_png(), request_id=f"req_{len(self.calls)}")


@pytest.fixture
def edits(monkeypatch):
    fake = EditProvider()
    patch_everywhere(monkeypatch, "openai_edit", fake)
    return fake


ORIGINAL = _png(color="green")  # watermarked when the source has a clean copy
CLEAN = _png(color="blue")


def _source(db, *, clean_copy=True, available=True, status="succeeded"):
    image_path = f"brands/{BRAND_ID}/generations/{SOURCE_ID}.png"
    clean_path = f"brands/{BRAND_ID}/generations/{SOURCE_ID}.clean.png" if clean_copy and available else None
    db.tables.setdefault("generations", []).append({
        "id": SOURCE_ID, "brand_id": BRAND_ID, "prompt": "A latte", "provider": "openai", "model": FLARE,
        "platform_preset": "instagram_post", "width": 1080, "height": 1080, "logo_mode": "watermark",
        "status": status, "source": "web", "image_path": image_path, "preview_path": None,
        "clean_image_path": clean_path, "clean_image_available": available,
        "created_at": "2026-06-01T09:00:00+00:00", "completed_at": "2026-06-01T09:01:00+00:00",
    })
    db.bucket(PRIVATE)[image_path] = ORIGINAL
    if clean_path:
        db.bucket(PRIVATE)[clean_path] = CLEAN
    return image_path, clean_path


def _enqueue_edit(*, source="web", preset="instagram_post", provider="openai", kind="variation"):
    width, height, _ = PLATFORM_PRESETS[preset]
    inputs = {"prompt": "Make it autumn", "provider": provider, "platform_preset": preset, "logo_mode": "none"}
    reservation = generation_requests.reserve(
        OWNER, f"edit-{preset}-{source}-{provider}",
        generation_requests.fingerprint(brand_id=BRAND_ID, **inputs, based_on_generation_id=SOURCE_ID, kind=kind),
        brand_id=BRAND_ID, model=MODEL_FOR_PROVIDER[provider], width=width, height=height, source=source,
        client_name=None, client_version=None, based_on_generation_id=SOURCE_ID, based_on_kind=kind, **inputs,
    )
    return reservation.generation_id


def _request(db, generation_id):
    return next(r for r in db.tables["generation_requests"] if r["generation_id"] == generation_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["variation", "edit"])
async def test_an_edit_sends_the_clean_copy_never_the_watermarked_original(db, worker, edits, kind):
    _source(db)
    generation_id = _enqueue_edit(kind=kind)

    await worker.run_once()

    [call] = edits.calls
    assert call["image_bytes"] == CLEAN
    assert call["model"] == FLARE
    assert _row(db, generation_id)["status"] == "succeeded"


@pytest.mark.asyncio
async def test_an_unwatermarked_source_sends_its_original(db, worker, edits):
    _source(db, clean_copy=False)
    _enqueue_edit()

    await worker.run_once()

    assert [call["image_bytes"] for call in edits.calls] == [ORIGINAL]


@pytest.mark.asyncio
async def test_a_gemini_edit_goes_through_the_gemini_edit_path(db, worker, monkeypatch):
    db.tables["provider_keys"].append(
        {"id": "k2", "brand_id": BRAND_ID, "provider": "gemini", "is_active": True, "vault_secret_id": "s2"})
    db.secrets["s2"] = "gm-test"
    sent = []
    patch_everywhere(monkeypatch, "gemini_edit", lambda **kw: sent.append(kw) or ProviderResult(_png(), "r1"))
    _source(db)
    generation_id = _enqueue_edit(provider="gemini")

    await worker.run_once()

    [call] = sent
    assert (call["image_bytes"], call["model"], call["aspect_ratio"]) == (CLEAN, GEMINI, "1:1")
    assert _row(db, generation_id)["status"] == "succeeded"


def _delete_source(db):
    db.table("generations").delete().eq("id", SOURCE_ID).execute()


def _drop_clean_object(db):
    db.bucket(PRIVATE).pop(f"brands/{BRAND_ID}/generations/{SOURCE_ID}.clean.png")


def _make_reuse_only(db):
    source = _row(db, SOURCE_ID)
    db.bucket(PRIVATE).pop(source["clean_image_path"])
    source.update(clean_image_path=None, clean_image_available=False)


UNAVAILABLE = {"source deleted": _delete_source, "clean object missing": _drop_clean_object,
               "source reuse-only": _make_reuse_only}


@pytest.mark.asyncio
@pytest.mark.parametrize("make_unavailable", UNAVAILABLE.values(), ids=UNAVAILABLE.keys())
async def test_an_unavailable_source_cancels_before_dispatch_and_refunds_the_agent(db, worker, edits, make_unavailable):
    _source(db)
    generation_id = _enqueue_edit(source="mcp")
    make_unavailable(db)

    await worker.run_once()

    row = _row(db, generation_id)
    assert (row["status"], row["error_code"], row["error_message"]) == (
        "failed", "CANCELLED_BEFORE_DISPATCH", "SOURCE_IMAGE_UNAVAILABLE")
    assert row.get("dispatched_at") is None
    assert _request(db, generation_id)["refunded_at"] is not None
    assert edits.calls == []


@pytest.mark.asyncio
async def test_an_unavailable_source_fails_a_web_edit_before_dispatch(db, worker, edits):
    _source(db)
    generation_id = _enqueue_edit()
    _drop_clean_object(db)

    await worker.run_once()

    row = _row(db, generation_id)
    assert (row["status"], row["error_code"], row.get("dispatched_at")) == ("failed", "SOURCE_IMAGE_UNAVAILABLE", None)
    assert edits.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["mcp", "web"])
async def test_an_oversized_request_fails_before_dispatch(db, worker, edits, monkeypatch, source):
    _source(db)
    monkeypatch.setattr(openai_image, "OPENAI_EDIT_MAX_IMAGE_BYTES", len(CLEAN))
    generation_id = _enqueue_edit(source=source)

    await worker.run_once()

    row = _row(db, generation_id)
    assert row["status"] == "failed" and row.get("dispatched_at") is None
    if source == "mcp":
        assert (row["error_code"], row["error_message"]) == ("CANCELLED_BEFORE_DISPATCH", "REQUEST_TOO_LARGE")
        assert _request(db, generation_id)["refunded_at"] is not None
    else:
        assert row["error_code"] == "REQUEST_TOO_LARGE"
    assert edits.calls == []


@pytest.mark.asyncio
async def test_an_oversized_gemini_request_counts_the_instruction(db, worker, monkeypatch):
    db.tables["provider_keys"].append(
        {"id": "k2", "brand_id": BRAND_ID, "provider": "gemini", "is_active": True, "vault_secret_id": "s2"})
    db.secrets["s2"] = "gm-test"
    sent = []
    patch_everywhere(monkeypatch, "gemini_edit", lambda **kw: sent.append(kw) or ProviderResult(_png(), "r1"))
    _source(db)
    image_only = gemini_image.gemini_edit_request_bytes(prompt="", image_bytes=CLEAN, aspect_ratio="1:1")
    monkeypatch.setattr(gemini_image, "GEMINI_MAX_REQUEST_BYTES", image_only)  # no room for any instruction
    generation_id = _enqueue_edit(provider="gemini")

    await worker.run_once()

    assert _row(db, generation_id)["error_code"] == "REQUEST_TOO_LARGE"
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", PRESETS)
async def test_an_edit_is_requested_at_the_preset_size_and_stored_at_its_exact_dimensions(db, worker, edits, preset):
    width, height, _ = PLATFORM_PRESETS[preset]
    _source(db)
    generation_id = _enqueue_edit(preset=preset)

    await worker.run_once()

    [call] = edits.calls
    assert (call["width"], call["height"]) == (width, height)
    assert _size(db.bucket(PRIVATE)[_row(db, generation_id)["image_path"]]) == (width, height)
