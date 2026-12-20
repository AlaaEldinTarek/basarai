import base64
import json
import os

import pytest

os.environ.setdefault("SUPABASE_URL", "http://127.0.0.1:54321")
os.environ.setdefault("SUPABASE_SECRET_KEY", "test-secret-key")

from app.services.errors import ValidationError
from app.services.generations import (
    PROMPT_EXCERPT_LENGTH,
    build_detail_response,
    build_history_item,
    build_prompt_excerpt,
    decode_cursor,
    encode_cursor,
)
from tests.fake_supabase import FakeSupabase, patch_everywhere


@pytest.mark.parametrize(
    ("prompt", "expected_unchanged"),
    [
        ("hello", True),
        ("x", True),
    ],
)
def test_prompt_excerpt_shorter_than_limit_unchanged(prompt, expected_unchanged):
    result = build_prompt_excerpt(prompt)
    assert (result == prompt) == expected_unchanged


def test_prompt_excerpt_exact_limit_unchanged():
    prompt = "x" * PROMPT_EXCERPT_LENGTH
    assert build_prompt_excerpt(prompt) == prompt


def test_prompt_excerpt_over_limit_truncated_with_ellipsis():
    excerpt = build_prompt_excerpt("a" * 200)
    assert len(excerpt) == PROMPT_EXCERPT_LENGTH
    assert excerpt.endswith("…")


def test_prompt_excerpt_trims_trailing_whitespace_before_ellipsis():
    prompt = "a" * 119 + "   b"
    excerpt = build_prompt_excerpt(prompt)
    assert len(excerpt) == PROMPT_EXCERPT_LENGTH
    assert excerpt.endswith("…")


SAMPLE_IMAGE_PATH = "brands/aaa/generations/00000000-0000-0000-0000-000000000001.png"


@pytest.fixture(autouse=True)
def private_bucket(monkeypatch):
    fake = FakeSupabase()
    fake.bucket("brand-generations")[SAMPLE_IMAGE_PATH] = b"png"
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    return fake


def test_cursor_round_trip_preserves_values():
    created_at = "2026-06-07T12:30:00Z"
    row_id = "00000000-0000-0000-0000-000000000001"
    decoded_at, decoded_id = decode_cursor(encode_cursor(created_at, row_id))
    assert decoded_at == "2026-06-07T12:30:00+00:00"
    assert decoded_id == row_id


@pytest.mark.parametrize(
    ("label", "bad_cursor"),
    [
        ("bad_base64", "not-valid-base64!!!"),
        ("missing_keys", base64.urlsafe_b64encode(json.dumps({"wrong": 1}).encode()).decode()),
        ("not_json", base64.urlsafe_b64encode(b"not json").decode()),
        ("non_string_created_at", base64.urlsafe_b64encode(json.dumps({"c": 1, "i": "00000000-0000-0000-0000-000000000001"}).encode()).decode()),
        ("non_string_id", base64.urlsafe_b64encode(json.dumps({"c": "2026-06-07T12:30:00Z", "i": 1}).encode()).decode()),
        ("invalid_datetime", base64.urlsafe_b64encode(json.dumps({"c": "not-a-date", "i": "00000000-0000-0000-0000-000000000001"}).encode()).decode()),
        ("invalid_uuid", base64.urlsafe_b64encode(json.dumps({"c": "2026-06-07T12:30:00Z", "i": "not-a-uuid"}).encode()).decode()),
    ],
)
def test_decode_malformed_cursor_returns_400(label, bad_cursor):
    with pytest.raises(ValidationError) as exc_info:
        decode_cursor(bad_cursor)
    assert exc_info.value.code == "VALIDATION_ERROR"


def _sample_row(**overrides):
    base = {
        "id": "00000000-0000-0000-0000-000000000001",
        "prompt": "A modern minimal office with natural light and desk plants",
        "provider": "openai",
        "model": "gpt-image-2",
        "platform_preset": "instagram_post",
        "width": 1080,
        "height": 1080,
        "logo_mode": "none",
        "status": "succeeded",
        "image_path": "brands/aaa/generations/00000000-0000-0000-0000-000000000001.png",
        "error_code": None,
        "error_message": None,
        "created_at": "2026-06-07T12:30:00Z",
        "completed_at": "2026-06-07T12:30:15Z",
        "provider_request_id": "req_abc",
    }
    base.update(overrides)
    return base


def test_build_history_item_succeeded_has_image_no_error():
    item = build_history_item(_sample_row(), "https://signed.example/img.png")
    assert item.image_url == "https://signed.example/img.png"
    assert item.error_message is None
    assert len(item.prompt_excerpt) <= PROMPT_EXCERPT_LENGTH


def test_build_history_item_failed_exposes_error_message():
    item = build_history_item(_sample_row(
        status="failed",
        image_path=None,
        error_code="RATE_LIMIT",
        error_message="Rate limit exceeded",
    ))
    assert item.image_url is None
    assert item.error_message == "Rate limit exceeded"


def test_build_history_item_missing_image_path_yields_null_url():
    assert build_history_item(_sample_row(image_path=None)).image_url is None


def test_build_detail_response_succeeded_has_download_filename():
    detail = build_detail_response(_sample_row(), "Test Brand")
    assert detail.image_url is not None
    assert detail.download_filename is not None
    assert detail.download_filename.endswith(".png")
    assert detail.provider_request_id == "req_abc"


def test_build_detail_response_arabic_brand_keeps_arabic_filename():
    detail = build_detail_response(_sample_row(), "قهوة الصباح")
    assert detail.download_filename == "قهوة-الصباح-instagram_post-20260607-123015.png"


def test_build_detail_response_failed_has_no_download():
    detail = build_detail_response(_sample_row(
        status="failed",
        image_path=None,
        error_code="INTERNAL_ERROR",
        error_message="Something went wrong",
        completed_at="2026-06-07T12:30:05Z",
    ), "Test Brand")
    assert detail.image_url is None
    assert detail.download_filename is None
    assert detail.error_code == "INTERNAL_ERROR"


def test_build_detail_response_without_completed_at_omits_filename():
    assert build_detail_response(_sample_row(completed_at=None), "Test Brand").download_filename is None


def test_build_detail_response_never_exposes_image_path():
    detail = build_detail_response(_sample_row(), "Test Brand")
    assert not hasattr(detail, "image_path") or detail.model_fields.get("image_path") is None


def test_build_history_item_never_exposes_image_path():
    item = build_history_item(_sample_row())
    assert "image_path" not in item.model_fields_set
    assert not hasattr(item, "image_path") or getattr(item, "image_path", None) is None


def test_build_detail_response_failed_with_missing_image():
    detail = build_detail_response(_sample_row(
        status="failed",
        image_path=None,
        error_code="RATE_LIMIT",
        error_message="Rate limit exceeded",
        completed_at="2026-06-07T12:30:05Z",
    ), "Brand")
    assert detail.image_url is None
    assert detail.download_filename is None
    assert detail.error_code == "RATE_LIMIT"
    assert detail.error_message == "Rate limit exceeded"

