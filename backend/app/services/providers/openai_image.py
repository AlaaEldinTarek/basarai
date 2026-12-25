import base64
import logging

import httpx

from app.services.provider_sizes import openai_size_for
from app.services.providers.base import ProviderError, ProviderResult

logger = logging.getLogger(__name__)

OPENAI_IMAGES_URL = "https://api.openai.com/v1/images/generations"
OPENAI_EDITS_URL = "https://api.openai.com/v1/images/edits"

# Each edit input image must be smaller than 50 MB (OpenAI image edit reference).
OPENAI_EDIT_MAX_IMAGE_BYTES = 50_000_000


def openai_edit_body(*, prompt: str, image_bytes: bytes, width: int, height: int, model: str) -> dict:
    """The JSON body of an OpenAI edit: one inline PNG and the instruction.

    `store: false` keeps OpenAI from saving the edit (ADR 0007).
    """
    data_url = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    return {
        "model": model,
        "prompt": prompt,
        "images": [{"image_url": data_url}],
        "size": openai_size_for(model, width, height),
        "n": 1,
        "store": False,
    }


def openai_edit_too_large(image_bytes: bytes) -> bool:
    return len(image_bytes) >= OPENAI_EDIT_MAX_IMAGE_BYTES


async def openai_generate(
    *,
    api_key: str,
    prompt: str,
    width: int,
    height: int,
    model: str,
) -> ProviderResult:
    logger.info("openai_generate: model=%s size=%dx%d", model, width, height)
    body = {"model": model, "prompt": prompt, "size": openai_size_for(model, width, height), "n": 1}
    return await _post_image(OPENAI_IMAGES_URL, api_key, body, "openai_generate")


async def openai_edit(
    *,
    api_key: str,
    prompt: str,
    image_bytes: bytes,
    width: int,
    height: int,
    model: str,
) -> ProviderResult:
    """Edit one source image with the instruction. httpx never retries, so this is one attempt."""
    logger.info("openai_edit: model=%s size=%dx%d", model, width, height)
    body = openai_edit_body(prompt=prompt, image_bytes=image_bytes, width=width, height=height, model=model)
    return await _post_image(OPENAI_EDITS_URL, api_key, body, "openai_edit")


async def _post_image(url: str, api_key: str, body: dict, label: str) -> ProviderResult:
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        response = await client.post(url, headers={"Authorization": f"Bearer {api_key}"}, json=body)
        if response.status_code >= 400:
            logger.error(
                "%s http error: status=%s request_id=%s",
                label,
                response.status_code,
                response.headers.get("x-request-id"),
            )
        response.raise_for_status()
        data = response.json()

    try:
        b64 = data["data"][0]["b64_json"]
    except (KeyError, IndexError, TypeError) as e:
        raise ProviderError(
            "EMPTY_RESPONSE",
            "The provider returned no image. Please try again.",
        ) from e

    return ProviderResult(
        image_bytes=base64.b64decode(b64),
        request_id=response.headers.get("x-request-id"),
    )
