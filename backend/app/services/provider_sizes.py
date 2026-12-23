"""Request sizes per provider, chosen so each Platform Preset can be fitted exactly.

The provider returns an image at the requested size; `resize_to_preset` then
scales it down and centre-crops it to the preset's exact dimensions.
"""

import math

# OpenAI GPT-Image-2.6 custom size rules (ADR 0007).
OPENAI_SIZE_STEP = 16
OPENAI_MAX_EDGE = 3840
OPENAI_MAX_RATIO = 3.0
OPENAI_MIN_PIXELS = 655_360
OPENAI_MAX_PIXELS = 8_294_400

# A requested ratio within 1% of the target is cropped invisibly.
_RATIO_TOLERANCE = math.log(1.01)


def _openai_size_allowed(width: int, height: int) -> bool:
    return (
        width % OPENAI_SIZE_STEP == 0
        and height % OPENAI_SIZE_STEP == 0
        and max(width, height) <= OPENAI_MAX_EDGE
        and max(width / height, height / width) <= OPENAI_MAX_RATIO
        and OPENAI_MIN_PIXELS <= width * height <= OPENAI_MAX_PIXELS
    )


def openai_request_size(width: int, height: int) -> tuple[int, int]:
    """Smallest allowed size that covers the target without upscaling.

    The target ratio is clamped to 3:1, so wider presets are cropped. Among
    sizes within 1% of that ratio the one with the fewest pixels wins, since
    OpenAI bills by output tokens.
    """
    ratio = min(max(width / height, 1 / OPENAI_MAX_RATIO), OPENAI_MAX_RATIO)
    best: tuple[int, int] | None = None
    for h in range(OPENAI_SIZE_STEP, OPENAI_MAX_EDGE + 1, OPENAI_SIZE_STEP):
        w = max(OPENAI_SIZE_STEP, round(h * ratio / OPENAI_SIZE_STEP) * OPENAI_SIZE_STEP)
        if w < width or h < height or not _openai_size_allowed(w, h):
            continue
        if abs(math.log((w / h) / ratio)) > _RATIO_TOLERANCE:
            continue
        if best is None or w * h < best[0] * best[1]:
            best = (w, h)
    if best is None:
        raise ValueError(f"No OpenAI size covers {width}x{height}")
    return best
