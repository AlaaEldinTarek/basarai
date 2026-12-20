import io

import pytest
from PIL import Image

from app.services.preview import PreviewError, make_preview


def _png(width, height, mode="RGBA") -> bytes:
    out = io.BytesIO()
    Image.new(mode, (width, height), (10, 120, 200, 128) if mode == "RGBA" else (10, 120, 200)).save(
        out, format="PNG"
    )
    return out.getvalue()


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ((1080, 1920), (288, 512)),
        ((1920, 1080), (512, 288)),
        ((1080, 1080), (512, 512)),
        ((300, 200), (300, 200)),
    ],
)
def test_preview_fits_512_on_the_long_edge_keeping_aspect(size, expected):
    preview = Image.open(io.BytesIO(make_preview(_png(*size))))

    assert preview.size == expected


def test_preview_is_an_rgb_jpeg():
    preview = Image.open(io.BytesIO(make_preview(_png(1080, 1080))))

    assert preview.format == "JPEG"
    assert preview.mode == "RGB"


def test_preview_is_much_smaller_than_a_lossless_original():
    noisy = Image.effect_noise((1080, 1080), 64).convert("RGB")
    out = io.BytesIO()
    noisy.save(out, format="PNG")

    assert len(make_preview(out.getvalue())) < len(out.getvalue()) / 4


def test_unreadable_image_raises_preview_error():
    with pytest.raises(PreviewError):
        make_preview(b"not an image")
