import io
import json
import math

import httpx
import pytest
from PIL import Image

from app.services.postprocess import resize_to_preset
from app.services.presets import (
    MODEL_FOR_PROVIDER,
    PLATFORM_PRESETS,
    PRESET_TO_ASPECT_RATIO,
)
from app.services.provider_sizes import openai_request_size
from app.services.providers import openai_image

PRESETS = sorted(PLATFORM_PRESETS)

# Gemini 2K output sizes for the ratios Basar requests.
GEMINI_2K = {"1:1": (2048, 2048), "9:16": (1536, 2752), "16:9": (2752, 1536)}


def _png(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(out, format="PNG")
    return out.getvalue()


def _size(image_bytes: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(image_bytes)).size


@pytest.mark.parametrize("preset", PRESETS)
def test_openai_size_follows_the_model_rules_and_covers_the_preset(preset):
    width, height, _ = PLATFORM_PRESETS[preset]

    req_w, req_h = openai_request_size(width, height)

    assert req_w % 16 == 0 and req_h % 16 == 0
    assert max(req_w, req_h) <= 3840
    assert max(req_w / req_h, req_h / req_w) <= 3
    assert 655_360 <= req_w * req_h <= 8_294_400
    assert req_w >= width and req_h >= height  # never upscaled
    clamped = min(max(width / height, 1 / 3), 3)
    assert abs(math.log((req_w / req_h) / clamped)) <= math.log(1.01)


@pytest.mark.parametrize("preset", PRESETS)
def test_openai_output_is_fitted_to_the_exact_preset_size(preset):
    width, height, _ = PLATFORM_PRESETS[preset]
    provider_image = _png(*openai_request_size(width, height))

    assert _size(resize_to_preset(provider_image, width, height)) == (width, height)


def test_wide_and_small_presets_are_handled():
    assert openai_request_size(1584, 396) == (1584, 528)  # 4:1 generated at 3:1, then cropped
    assert openai_request_size(820, 312) == (1344, 512)  # below the pixel minimum, scaled down


@pytest.mark.parametrize("preset", PRESETS)
def test_gemini_ratio_is_supported_and_fitted_to_the_exact_preset_size(preset):
    width, height, _ = PLATFORM_PRESETS[preset]
    ratio = PRESET_TO_ASPECT_RATIO[preset]

    provider_image = _png(*GEMINI_2K[ratio])

    assert _size(resize_to_preset(provider_image, width, height)) == (width, height)


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", PRESETS)
async def test_openai_request_uses_flare_and_the_preset_size(monkeypatch, preset):
    width, height, _ = PLATFORM_PRESETS[preset]
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["url"] = str(request.url)
        sent["json"] = json.loads(request.content)
        return httpx.Response(200, json={"data": [{"b64_json": "UE5H"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        openai_image.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    result = await openai_image.openai_generate(
        api_key="sk-test", prompt="p", width=width, height=height, model=MODEL_FOR_PROVIDER["openai"]
    )

    assert sent["url"] == "https://api.openai.com/v1/images/generations"
    assert sent["json"]["model"] == "gpt-image-2.6-flare"
    req_w, req_h = openai_request_size(width, height)
    assert sent["json"]["size"] == f"{req_w}x{req_h}"
    assert result.image_bytes == b"PNG"
