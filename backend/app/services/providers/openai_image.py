import base64
import logging

import httpx

from app.services.provider_sizes import openai_request_size
from app.services.providers.base import ProviderError, ProviderResult

logger = logging.getLogger(__name__)

OPENAI_IMAGES_URL = "https://api.openai.com/v1/images/generations"


def _openai_size(width: int, height: int) -> str:
    request_width, request_height = openai_request_size(width, height)
    return f"{request_width}x{request_height}"


async def openai_generate(
    *,
    api_key: str,
    prompt: str,
    width: int,
    height: int,
    model: str,
) -> ProviderResult:
    logger.info("openai_generate: model=%s size=%dx%d", model, width, height)
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        response = await client.post(
            OPENAI_IMAGES_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "prompt": prompt,
                "size": _openai_size(width, height),
                "n": 1,
            },
        )
        if response.status_code >= 400:
            logger.error(
                "openai_generate http error: status=%s request_id=%s",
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
