import re
import unicodedata
from datetime import UTC, datetime

PLATFORM_PRESETS: dict[str, tuple[int, int, str]] = {
    "instagram_post":       (1080, 1080, "Instagram Post"),
    "instagram_story":      (1080, 1920, "Instagram Story"),
    "instagram_reel_cover": (1080, 1920, "Instagram Reel Cover"),
    "facebook_post":        (1200,  630, "Facebook Post"),
    "facebook_cover":       ( 820,  312, "Facebook Cover"),
    "facebook_story":       (1080, 1920, "Facebook Story"),
    "twitter_post":         (1200,  675, "Twitter Post"),
    "twitter_header":       (1500,  500, "Twitter Header"),
    "linkedin_post":        (1200,  627, "LinkedIn Post"),
    "linkedin_banner":      (1584,  396, "LinkedIn Banner"),
    "tiktok_video_cover":   (1080, 1920, "TikTok Video Cover"),
    "youtube_thumbnail":    (1280,  720, "YouTube Thumbnail"),
    "youtube_banner":       (2560, 1440, "YouTube Banner"),
}

PRESET_TO_ASPECT_RATIO: dict[str, str] = {
    "instagram_post":       "1:1",
    "instagram_story":      "9:16",
    "instagram_reel_cover": "9:16",
    "facebook_story":       "9:16",
    "tiktok_video_cover":   "9:16",
    "facebook_post":        "16:9",
    "twitter_post":         "16:9",
    "linkedin_post":        "16:9",
    "youtube_thumbnail":    "16:9",
    "twitter_header":       "16:9",
    "facebook_cover":       "16:9",
    "linkedin_banner":      "16:9",
    "youtube_banner":       "16:9",
}

MODEL_FOR_PROVIDER: dict[str, str] = {
    # gpt-image-2 shuts down on 10 Feb 2027 (ADR 0007). Past Generations keep
    # the model they recorded.
    "openai": "gpt-image-2.6-flare",
    # Nano Banana Pro. The "-preview" ID was retired (404 NOT_FOUND).
    "gemini": "gemini-3-pro-image",
}

_HYPHEN_RUNS = re.compile(r"-+")

# Arabic, Arabic Supplement, Arabic Extended-A. Presentation forms (FB50–FDFF,
# FE70–FEFF) are folded into these blocks by NFKC before filtering.
_ARABIC_RANGES = ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF))
_TATWEEL = "ـ"  # decorative elongation, not a letter worth keeping


def _is_arabic_word_char(ch: str) -> bool:
    cp = ord(ch)
    if not any(lo <= cp <= hi for lo, hi in _ARABIC_RANGES):
        return False
    # Letters, Arabic-Indic digits and diacritics (harakat); excludes Arabic
    # punctuation such as ، ؛ ؟ ٪.
    return ch.isalnum() or unicodedata.category(ch).startswith("M")


def _keep_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("0" <= ch <= "9") or _is_arabic_word_char(ch)


def sanitize_brand_name(raw: str) -> str:
    normalized = unicodedata.normalize("NFKC", raw).lower().replace(_TATWEEL, "")
    replaced = "".join(ch if _keep_char(ch) else "-" for ch in normalized)
    cleaned = _HYPHEN_RUNS.sub("-", replaced).strip("-")
    if not cleaned:
        return "brand"
    truncated = cleaned[:40].rstrip("-")
    return truncated or "brand"


def build_download_filename(
    brand_name: str, preset_identifier: str, completed_at: datetime
) -> str:
    ts = completed_at.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{sanitize_brand_name(brand_name)}-{preset_identifier}-{ts}.png"
