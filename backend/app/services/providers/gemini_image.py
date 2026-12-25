import base64
import json
import logging

from google import genai
from google.genai import types as genai_types

from app.services.error_mapping import ERROR_USER_MESSAGES
from app.services.providers.base import ProviderError, ProviderResult

logger = logging.getLogger(__name__)


# Gemini's inline-data limit covers the whole request: text, encoded images
# and everything else in the body (ADR 0006).
GEMINI_MAX_REQUEST_BYTES = 20_000_000
_IMAGE_SIZE = "2K"
_MODALITIES = ["Image"]
_MIME_TYPE = "image/png"


def gemini_edit_request_bytes(*, prompt: str, image_bytes: bytes, aspect_ratio: str) -> int:
    """Size of the JSON body an edit sends: the image inline, base64-encoded, then the instruction.

    The body is the one the SDK builds, serialised as it serialises it:
    json.dumps defaults, so non-ASCII text goes as \\u escapes. A test pins
    this to the bytes the SDK actually sends.
    """
    body = {
        "contents": [{"parts": [
            {"inlineData": {"data": base64.b64encode(image_bytes).decode("ascii"), "mime_type": _MIME_TYPE}},
            {"text": prompt},
        ], "role": "user"}],
        "generationConfig": {
            "responseModalities": _MODALITIES,
            "imageConfig": {"aspectRatio": aspect_ratio, "imageSize": _IMAGE_SIZE},
        },
    }
    return len(json.dumps(body))


def gemini_edit_too_large(*, prompt: str, image_bytes: bytes, aspect_ratio: str) -> bool:
    return gemini_edit_request_bytes(
        prompt=prompt, image_bytes=image_bytes, aspect_ratio=aspect_ratio,
    ) > GEMINI_MAX_REQUEST_BYTES


def gemini_generate(
    *,
    api_key: str,
    prompt: str,
    aspect_ratio: str,
    model: str,
) -> ProviderResult:
    logger.info("gemini_generate: model=%s aspect_ratio=%s", model, aspect_ratio)
    return _generate(api_key, model, [prompt], aspect_ratio)


def gemini_edit(
    *,
    api_key: str,
    prompt: str,
    image_bytes: bytes,
    aspect_ratio: str,
    model: str,
) -> ProviderResult:
    """Edit one source image: the image goes inline, followed by the instruction."""
    logger.info("gemini_edit: model=%s aspect_ratio=%s", model, aspect_ratio)
    image = genai_types.Part.from_bytes(data=image_bytes, mime_type=_MIME_TYPE)
    return _generate(api_key, model, [image, prompt], aspect_ratio)


def _generate(api_key: str, model: str, contents: list, aspect_ratio: str) -> ProviderResult:
    client = genai.Client(
        api_key=api_key,
        # One attempt only: SDK retries stay off (ADR 0004).
        http_options=genai_types.HttpOptions(
            timeout=120000, retry_options=genai_types.HttpRetryOptions(attempts=1)
        ),
    )
    response = client.models.generate_content(
        model=model,
        contents=contents,
        config=genai_types.GenerateContentConfig(
            response_modalities=_MODALITIES,
            image_config=genai_types.ImageConfig(
                aspect_ratio=aspect_ratio,
                image_size=_IMAGE_SIZE,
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
