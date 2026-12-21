import base64
import logging

from google import genai
from google.genai import types as genai_types

from app.services.error_mapping import ERROR_USER_MESSAGES
from app.services.providers.base import ProviderError, ProviderResult

logger = logging.getLogger(__name__)


def gemini_generate(
    *,
    api_key: str,
    prompt: str,
    aspect_ratio: str,
    model: str,
) -> ProviderResult:
    logger.info("gemini_generate: model=%s aspect_ratio=%s", model, aspect_ratio)
    client = genai.Client(
        api_key=api_key,
        http_options=genai_types.HttpOptions(
            timeout=120000, retry_options=genai_types.HttpRetryOptions(attempts=1)
        ),
    )
    response = client.models.generate_content(
        model=model,
        contents=[prompt],
        config=genai_types.GenerateContentConfig(
            response_modalities=["Image"],
            image_config=genai_types.ImageConfig(
                aspect_ratio=aspect_ratio,
                image_size="2K",
            ),
        ),
    )

    try:
        candidates = response.candidates or []
        parts = candidates[0].content.parts if candidates else []
    except (AttributeError, IndexError):
        parts = []

    for part in parts:
        inline = getattr(part, "inline_data", None)
        if inline is not None and getattr(inline, "data", None):
            data = inline.data
            if isinstance(data, bytes):
                image_bytes = data
            else:
                image_bytes = base64.b64decode(data)
            return ProviderResult(
                image_bytes=image_bytes,
                request_id=getattr(response, "response_id", None),
            )

    block_reason = _block_reason(response)
    if block_reason:
        logger.warning("gemini_generate: no image, blocked (%s)", block_reason)
        raise ProviderError("CONTENT_POLICY", ERROR_USER_MESSAGES["CONTENT_POLICY"])

    raise ProviderError(
        "EMPTY_RESPONSE",
        "The provider returned no image. Please try again.",
    )


# Finish reasons Gemini uses when it refuses to produce an image.
_BLOCKING_FINISH_REASONS = {
    "SAFETY",
    "PROHIBITED_CONTENT",
    "BLOCKLIST",
    "SPII",
    "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT",
}


def _enum_name(value: object) -> str:
    return str(getattr(value, "name", value) or "")


def _block_reason(response: object) -> str | None:
    """Return why Gemini withheld the image, if it was a safety/policy block."""
    feedback = getattr(response, "prompt_feedback", None)
    prompt_block = _enum_name(getattr(feedback, "block_reason", None))
    if prompt_block:
        return f"prompt {prompt_block}"
    for candidate in getattr(response, "candidates", None) or []:
        finish = _enum_name(getattr(candidate, "finish_reason", None))
        if finish in _BLOCKING_FINISH_REASONS:
            return f"finish {finish}"
    return None
