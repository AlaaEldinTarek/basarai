"""Small JPEG previews of generated images (ADR 0003)."""

import io

from PIL import Image, UnidentifiedImageError

PREVIEW_MAX_EDGE = 512
PREVIEW_JPEG_QUALITY = 80


class PreviewError(Exception):
    """The image could not be turned into a preview."""


def preview_path_for(image_path: str) -> str:
    """Where a Generation's preview lives, next to its original."""
    stem = image_path.rsplit(".", 1)[0]
    return f"{stem}.preview.jpg"


def make_preview(image_bytes: bytes) -> bytes:
    """A JPEG at most 512px on the long edge, quality 80, aspect kept."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img.load()
            if img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.getchannel("A"))
            else:
                flat = img.convert("RGB")
    except (UnidentifiedImageError, OSError) as exc:
        raise PreviewError(str(exc)) from exc

    flat.thumbnail((PREVIEW_MAX_EDGE, PREVIEW_MAX_EDGE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    flat.save(out, format="JPEG", quality=PREVIEW_JPEG_QUALITY, optimize=True)
    return out.getvalue()
