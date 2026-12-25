"""Pins the REST contract for brands, kit and generations.

Exercised through HTTP with only the Supabase client, auth and image providers
faked, so it survives moving logic from routers into services.
"""

import io
import re

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors
from PIL import Image

from app.core.auth import User, get_current_user
from app.main import app
from app.services.providers.base import ProviderError, ProviderResult
from tests.fake_supabase import FakeStorageError, FakeSupabase, patch_everywhere

OWNER = "user-1"
STRANGER = "user-2"
BRAND_ID = "10000000-0000-0000-0000-000000000001"
OTHER_BRAND_ID = "10000000-0000-0000-0000-000000000002"
GEN_ID = "20000000-0000-0000-0000-000000000001"
FAILED_GEN_ID = "20000000-0000-0000-0000-000000000002"
PENDING_GEN_ID = "20000000-0000-0000-0000-000000000003"
MISSING_ID = "99999999-0000-0000-0000-000000000000"
IMAGE_BASE = "http://127.0.0.1:54321/storage/v1/object/public/brand-assets/"
PRIVATE_BUCKET = "brand-generations"
SIGNED_BASE = "http://127.0.0.1:54321/storage/v1/object/sign/brand-generations/"
DAY_TOKEN = "?token=fake-token-expires-in-86400"


def _signed(path: str) -> str:
    return f"{SIGNED_BASE}{path}{DAY_TOKEN}"


def _png(width=64, height=64) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", (width, height), (200, 30, 30, 255)).save(out, format="PNG")
    return out.getvalue()


def _generation(**overrides):
    row = {
        "id": GEN_ID,
        "brand_id": BRAND_ID,
        "prompt": "A cosy coffee shop at dawn",
        "provider": "openai",
        "model": "gpt-image-2",
        "platform_preset": "instagram_post",
        "width": 1080,
        "height": 1080,
        "logo_mode": "none",
        "status": "succeeded",
        "image_path": f"brands/{BRAND_ID}/generations/{GEN_ID}.png",
        "provider_request_id": "req_abc",
        "error_code": None,
        "error_message": None,
        "created_at": "2026-06-07T12:30:00+00:00",
        "completed_at": "2026-06-07T12:30:15+00:00",
    }
    row.update(overrides)
    return row


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase()
    fake.tables["brands"] = [
        {
            "id": BRAND_ID,
            "owner_user_id": OWNER,
            "name": "Acme Coffee",
            "logo_path": None,
            "created_at": "2026-06-01T09:00:00+00:00",
            "updated_at": "2026-06-02T09:00:00+00:00",
        },
        {
            "id": OTHER_BRAND_ID,
            "owner_user_id": STRANGER,
            "name": "Not Yours",
            "logo_path": None,
            "created_at": "2026-06-01T09:00:00+00:00",
            "updated_at": "2026-06-01T09:00:00+00:00",
        },
    ]
    fake.tables["brand_kits"] = []
    fake.tables["provider_keys"] = [
        {
            "id": "30000000-0000-0000-0000-000000000001",
            "brand_id": BRAND_ID,
            "provider": "openai",
            "is_active": True,
            "vault_secret_id": "secret-1",
        }
    ]
    fake.secrets["secret-1"] = "sk-test"
    fake.tables["generations"] = [
        _generation(),
        _generation(
            id=FAILED_GEN_ID,
            provider="gemini",
            model="gemini-3-pro-image",
            status="failed",
            image_path=None,
            provider_request_id=None,
            error_code="PROVIDER_RATE_LIMITED",
            error_message="Check your provider account, limits and billing. Basar's Agent Allowance was not the cause.",
            created_at="2026-06-07T12:00:00+00:00",
            completed_at="2026-06-07T12:00:05+00:00",
        ),
        _generation(
            id=PENDING_GEN_ID,
            status="processing",
            image_path=None,
            provider_request_id=None,
            created_at="2026-06-07T13:00:00+00:00",
            completed_at=None,
        ),
    ]
    fake.bucket(PRIVATE_BUCKET)[f"brands/{BRAND_ID}/generations/{GEN_ID}.png"] = _png()
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    return fake


@pytest.fixture
def provider_calls(monkeypatch):
    calls = []

    async def fake_openai(**kwargs):
        calls.append(kwargs)
        return ProviderResult(image_bytes=_png(), request_id="req_new")

    patch_everywhere(monkeypatch, "openai_generate", fake_openai)
    return calls


@pytest.fixture
def api(db):
    app.dependency_overrides[get_current_user] = lambda: User(id=OWNER, email="o@example.com")
    yield TestClient(app)
    app.dependency_overrides.pop(get_current_user, None)


def _error(resp, status, code, message=None):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "request_id"}
    assert body["error"]["code"] == code
    if message is not None:
        assert body["error"]["message"] == message


def _brand_not_found(resp):
    _error(resp, 404, "BRAND_NOT_FOUND", "Brand not found")


# --- brands ---------------------------------------------------------------


def test_list_brands_returns_only_owned_brands_with_kit_status(api, db):
    db.tables["brand_kits"].append({"brand_id": BRAND_ID, "status": "complete"})

    resp = api.get("/brands")

    assert resp.status_code == 200
    assert resp.json() == [
        {
            "id": BRAND_ID,
            "name": "Acme Coffee",
            "logo_url": None,
            "kit_status": "complete",
            "created_at": "2026-06-01T09:00:00Z",
        }
    ]


def test_get_brand_returns_brand_with_versioned_logo_url(api, db):
    db.tables["brands"][0]["logo_path"] = f"brands/{BRAND_ID}/logo.png"

    resp = api.get(f"/brands/{BRAND_ID}")

    assert resp.status_code == 200
    assert resp.json() == {
        "id": BRAND_ID,
        "name": "Acme Coffee",
        "logo_url": f"{IMAGE_BASE}brands/{BRAND_ID}/logo.png?v=2026-06-02T09%3A00%3A00%2B00%3A00",
        "kit_status": "not_started",
        "created_at": "2026-06-01T09:00:00Z",
        "updated_at": "2026-06-02T09:00:00Z",
    }


@pytest.mark.parametrize("brand_id", [OTHER_BRAND_ID, MISSING_ID])
def test_get_brand_not_owned_or_missing_is_404(api, brand_id):
    _brand_not_found(api.get(f"/brands/{brand_id}"))


def test_create_brand_returns_201(api):
    resp = api.post("/brands", json={"name": "  New Brand  "})

    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "New Brand"
    assert body["kit_status"] == "not_started"
    assert body["logo_url"] is None


def test_update_brand_renames(api):
    resp = api.patch(f"/brands/{BRAND_ID}", json={"name": "Acme Tea"})

    assert resp.status_code == 200
    assert resp.json()["name"] == "Acme Tea"


def test_update_brand_not_owned_is_404(api):
    _brand_not_found(api.patch(f"/brands/{OTHER_BRAND_ID}", json={"name": "Mine now"}))


def test_delete_brand_name_mismatch_is_400(api, db):
    resp = api.request("DELETE", f"/brands/{BRAND_ID}", json={"confirm_name": "Wrong"})

    _error(resp, 400, "NAME_MISMATCH", "Confirmation name does not match brand name")
    assert any(b["id"] == BRAND_ID for b in db.tables["brands"])


def test_delete_brand_removes_images_secrets_and_row(api, db):
    resp = api.request("DELETE", f"/brands/{BRAND_ID}", json={"confirm_name": "Acme Coffee"})

    assert resp.status_code == 204
    assert all(b["id"] != BRAND_ID for b in db.tables["brands"])
    assert db.bucket(PRIVATE_BUCKET) == {}
    assert db.deleted_secrets == ["secret-1"]


def test_delete_brand_not_owned_is_404(api, db):
    resp = api.request("DELETE", f"/brands/{OTHER_BRAND_ID}", json={"confirm_name": "Not Yours"})

    _brand_not_found(resp)
    assert any(b["id"] == OTHER_BRAND_ID for b in db.tables["brands"])


def test_delete_logo_without_logo_is_404(api):
    _error(api.delete(f"/brands/{BRAND_ID}/logo"), 404, "LOGO_NOT_FOUND", "Brand has no logo to delete")


# --- kit ------------------------------------------------------------------


def test_get_kit_before_any_answers_is_not_started(api):
    resp = api.get(f"/brands/{BRAND_ID}/kit")

    assert resp.status_code == 200
    assert resp.json() == {
        "brand_id": BRAND_ID,
        "brand_name": "Acme Coffee",
        "answers": {
            "tagline": None,
            "tone": None,
            "audience": None,
            "colors": [],
            "avoid_words": None,
        },
        "summary": None,
        "status": "not_started",
        "completed_at": None,
        "updated_at": None,
    }


def test_put_kit_with_some_answers_is_in_progress(api):
    resp = api.put(
        f"/brands/{BRAND_ID}/kit",
        json={"answers": {"tagline": "Fresh every morning", "colors": []}},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "in_progress"
    assert body["answers"]["tagline"] == "Fresh every morning"
    assert body["completed_at"] is None


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_kit_of_brand_not_owned_is_404(api, method):
    resp = api.request(method, f"/brands/{OTHER_BRAND_ID}/kit", json={"answers": {"colors": []}})
    _brand_not_found(resp)


# --- generate -------------------------------------------------------------


def _generate(api, brand_id=BRAND_ID, **overrides):
    body = {"prompt": "A latte on a wooden table", "provider": "openai", "platform_preset": "instagram_post"}
    body.update(overrides)
    return api.post(f"/brands/{brand_id}/generate", json=body)


def test_generate_success_returns_succeeded_generation(api, db, provider_calls):
    resp = _generate(api)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {
        "id", "prompt", "provider", "model", "platform_preset", "width", "height",
        "logo_mode", "status", "image_url", "download_filename", "error_code",
        "error_message", "created_at", "completed_at", "based_on_generation_id", "based_on_kind",
        "variation_and_edit_available",
    }
    assert body["status"] == "succeeded"
    assert body["prompt"] == "A latte on a wooden table"
    assert body["provider"] == "openai"
    assert body["model"] == "gpt-image-2.6-flare"
    assert (body["width"], body["height"]) == (1080, 1080)
    assert body["logo_mode"] == "none"
    assert body["image_url"] == _signed(f"brands/{BRAND_ID}/generations/{body['id']}.png")
    assert re.fullmatch(r"acme-coffee-instagram_post-\d{8}-\d{6}\.png", body["download_filename"])
    assert body["error_code"] is None
    assert provider_calls[0]["api_key"] == "sk-test"
    stored = db.bucket(PRIVATE_BUCKET)[f"brands/{BRAND_ID}/generations/{body['id']}.png"]
    assert Image.open(io.BytesIO(stored)).size == (1080, 1080)


def test_generate_watermark_without_logo_is_logo_required(api, db, provider_calls):
    resp = _generate(api, logo_mode="watermark")

    _error(
        resp, 400, "LOGO_REQUIRED",
        "This logo mode requires an uploaded brand logo. Please upload a logo on the Settings page.",
    )
    assert provider_calls == []
    assert len(db.tables["generations"]) == 3


def test_generate_without_active_key_is_no_active_key(api, db, provider_calls):
    resp = _generate(api, provider="gemini")

    _error(
        resp, 400, "NO_ACTIVE_KEY",
        "No active gemini key for this brand. Add or activate a key on the Keys page.",
    )
    assert len(db.tables["generations"]) == 3


def test_generate_on_brand_not_owned_is_404(api, provider_calls):
    _brand_not_found(_generate(api, brand_id=OTHER_BRAND_ID))
    assert provider_calls == []


def _new_generation(db):
    return next(
        g for g in db.tables["generations"] if g["id"] not in {GEN_ID, FAILED_GEN_ID, PENDING_GEN_ID}
    )


def test_generate_provider_error_is_502_and_marks_failed(api, db, monkeypatch):
    async def failing(**_kwargs):
        raise ProviderError("CONTENT_POLICY", "Refused by policy")

    patch_everywhere(monkeypatch, "openai_generate", failing)

    resp = _generate(api)

    _error(resp, 502, "CONTENT_POLICY", "Refused by policy")
    row = _new_generation(db)
    assert row["status"] == "failed"
    assert row["error_code"] == "CONTENT_POLICY"


@pytest.mark.parametrize(
    ("provider", "has_http_response", "expected_code"),
    [
        ("gemini", True, "PROVIDER_RATE_LIMITED"),
        ("gemini", False, "PROVIDER_OUTCOME_UNKNOWN"),
        ("openai", True, "PROVIDER_OUTCOME_UNKNOWN"),
    ],
)
def test_provider_rate_limit_preserves_billing_uncertainty(
    api, db, monkeypatch, provider, has_http_response, expected_code
):
    db.tables["provider_keys"][0]["provider"] = provider
    calls = []
    response = httpx.Response(
        429, request=httpx.Request("POST", "https://provider.example"),
    )

    def gemini(**_kwargs):
        calls.append(1)
        raise genai_errors.ClientError(
            429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "private details"}},
            response if has_http_response else None,
        )

    async def openai(**_kwargs):
        calls.append(1)
        response.raise_for_status()

    patch_everywhere(monkeypatch, "gemini_generate", gemini)
    patch_everywhere(monkeypatch, "openai_generate", openai)
    resp = _generate(api, provider=provider)
    _error(resp, 502, expected_code)
    message = resp.json()["error"]["message"]
    assert "Agent Allowance" in message and "provider account" in message
    assert "private details" not in message
    assert ("may have been charged" in message) == (expected_code == "PROVIDER_OUTCOME_UNKNOWN")
    row = _new_generation(db)
    assert row["status"] == "failed" and row["dispatched_at"]
    assert row["error_code"] == expected_code and row["error_message"] == message
    assert len(calls) == 1


def test_generate_unexpected_provider_exception_is_classified(api, db, monkeypatch):
    async def failing(**_kwargs):
        raise httpx.ConnectError("boom")

    patch_everywhere(monkeypatch, "openai_generate", failing)

    resp = _generate(api)

    _error(resp, 502, "PROVIDER_OUTCOME_UNKNOWN", "You may have been charged. Confirm before trying again.")
    assert _new_generation(db)["error_code"] == "PROVIDER_OUTCOME_UNKNOWN"


def test_generate_timeout_is_502_timeout(api, db, monkeypatch):
    async def slow(**_kwargs):
        raise TimeoutError

    patch_everywhere(monkeypatch, "openai_generate", slow)

    resp = _generate(api)

    _error(resp, 502, "PROVIDER_OUTCOME_UNKNOWN", "You may have been charged. Confirm before trying again.")
    assert _new_generation(db)["status"] == "failed"


def test_generate_internal_failure_is_500(api, db, provider_calls):
    db.storage_upload_error = FakeStorageError("storage down")

    resp = _generate(api)

    _error(resp, 500, "INTERNAL_ERROR", "Something went wrong. Please try again.")
    row = _new_generation(db)
    assert (row["status"], row["error_code"]) == ("failed", "INTERNAL_ERROR")


# --- history, detail, delete ----------------------------------------------


def test_history_lists_terminal_generations_newest_first(api):
    resp = api.get(f"/brands/{BRAND_ID}/generations")

    assert resp.status_code == 200
    body = resp.json()
    assert body["page_size"] == 24
    assert body["next_cursor"] is None
    assert [i["id"] for i in body["items"]] == [GEN_ID, FAILED_GEN_ID]
    assert body["items"][0] == {
        "id": GEN_ID,
        "prompt_excerpt": "A cosy coffee shop at dawn",
        "provider": "openai",
        "model": "gpt-image-2",
        "platform_preset": "instagram_post",
        "width": 1080,
        "height": 1080,
        "logo_mode": "none",
        "status": "succeeded",
        "image_url": _signed(f"brands/{BRAND_ID}/generations/{GEN_ID}.png"),
        "preview_url": None,
        "error_message": None,
        "created_at": "2026-06-07T12:30:00Z",
        "completed_at": "2026-06-07T12:30:15Z",
    }
    assert "provider account" in body["items"][1]["error_message"]
    assert "Agent Allowance" in body["items"][1]["error_message"]


def test_history_filters_by_status(api):
    resp = api.get(f"/brands/{BRAND_ID}/generations", params={"status": "failed"})

    assert [i["id"] for i in resp.json()["items"]] == [FAILED_GEN_ID]


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"provider": "dalle"}, "Invalid provider filter: dalle"),
        ({"status": "processing"}, "Invalid status filter: processing"),
        ({"cursor": "not-valid!!!"}, "Invalid cursor"),
    ],
)
def test_history_invalid_query_is_400(api, params, message):
    resp = api.get(f"/brands/{BRAND_ID}/generations", params=params)
    _error(resp, 400, "VALIDATION_ERROR", message)


def test_history_of_brand_not_owned_is_404(api):
    _brand_not_found(api.get(f"/brands/{OTHER_BRAND_ID}/generations"))


def test_detail_returns_full_generation(api):
    resp = api.get(f"/brands/{BRAND_ID}/generations/{GEN_ID}")

    assert resp.status_code == 200
    assert resp.json() == {
        "id": GEN_ID,
        "prompt": "A cosy coffee shop at dawn",
        "provider": "openai",
        "model": "gpt-image-2",
        "platform_preset": "instagram_post",
        "width": 1080,
        "height": 1080,
        "logo_mode": "none",
        "status": "succeeded",
        "provider_request_id": "req_abc",
        "image_url": _signed(f"brands/{BRAND_ID}/generations/{GEN_ID}.png"),
        "preview_url": _signed(f"brands/{BRAND_ID}/generations/{GEN_ID}.preview.jpg"),
        "download_filename": "acme-coffee-instagram_post-20260607-123015.png",
        "error_code": None,
        "error_message": None,
        "created_at": "2026-06-07T12:30:00Z",
        "completed_at": "2026-06-07T12:30:15Z",
        "based_on_generation_id": None,
        "based_on_kind": None,
        "variation_and_edit_available": False,
    }


@pytest.mark.parametrize("generation_id", [PENDING_GEN_ID, MISSING_ID])
def test_detail_of_non_terminal_or_missing_generation_is_404(api, generation_id):
    resp = api.get(f"/brands/{BRAND_ID}/generations/{generation_id}")
    _error(resp, 404, "GENERATION_NOT_FOUND", "Generation not found")


def test_detail_through_brand_not_owned_is_404(api):
    _brand_not_found(api.get(f"/brands/{OTHER_BRAND_ID}/generations/{GEN_ID}"))


def test_delete_generation_removes_image_and_row(api, db):
    resp = api.delete(f"/brands/{BRAND_ID}/generations/{GEN_ID}")

    assert resp.status_code == 204
    assert all(g["id"] != GEN_ID for g in db.tables["generations"])
    assert db.bucket(PRIVATE_BUCKET) == {}


def test_delete_missing_generation_is_404(api):
    resp = api.delete(f"/brands/{BRAND_ID}/generations/{MISSING_ID}")
    _error(resp, 404, "GENERATION_NOT_FOUND", "Generation not found")


def test_delete_generation_storage_failure_is_502_and_keeps_row(api, db):
    db.storage_remove_error = FakeStorageError("Storage unavailable", status=500)

    resp = api.delete(f"/brands/{BRAND_ID}/generations/{GEN_ID}")

    _error(resp, 502, "STORAGE_DELETE_FAILED", "Failed to delete stored image. Please try again.")
    assert any(g["id"] == GEN_ID for g in db.tables["generations"])


def test_delete_generation_with_already_missing_image_deletes_row(api, db):
    db.storage_remove_error = FakeStorageError("Object not found", status=404, code="NotFound")

    resp = api.delete(f"/brands/{BRAND_ID}/generations/{GEN_ID}")

    assert resp.status_code == 204
    assert all(g["id"] != GEN_ID for g in db.tables["generations"])


def test_delete_failed_generation_without_image_skips_storage(api, db):
    db.storage_remove_error = FakeStorageError("must not be called")

    resp = api.delete(f"/brands/{BRAND_ID}/generations/{FAILED_GEN_ID}")

    assert resp.status_code == 204
    assert all(g["id"] != FAILED_GEN_ID for g in db.tables["generations"])


def test_delete_generation_db_failure_is_502(api, db):
    db.write_errors[("generations", "delete")] = RuntimeError("db down")

    resp = api.delete(f"/brands/{BRAND_ID}/generations/{GEN_ID}")

    _error(resp, 502, "DELETE_FAILED", "Failed to delete the generation. Please try again.")


def test_delete_generation_through_brand_not_owned_is_404(api, db):
    _brand_not_found(api.delete(f"/brands/{OTHER_BRAND_ID}/generations/{GEN_ID}"))
    assert any(g["id"] == GEN_ID for g in db.tables["generations"])


# --- private storage and signed URLs ----------------------------------------

FOREIGN_GEN_ID = "20000000-0000-0000-0000-000000000009"
FOREIGN_IMAGE = f"brands/{OTHER_BRAND_ID}/generations/{FOREIGN_GEN_ID}.png"


@pytest.mark.parametrize(
    "path",
    [
        f"/brands/{OTHER_BRAND_ID}/generations",
        f"/brands/{OTHER_BRAND_ID}/generations/{FOREIGN_GEN_ID}",
    ],
)
def test_no_signed_url_is_issued_for_a_brand_the_caller_does_not_own(api, db, path):
    db.tables["generations"].append(
        _generation(id=FOREIGN_GEN_ID, brand_id=OTHER_BRAND_ID, image_path=FOREIGN_IMAGE)
    )
    db.bucket(PRIVATE_BUCKET)[FOREIGN_IMAGE] = _png()

    _brand_not_found(api.get(path))
    assert db.signed_urls == []


def test_generated_image_is_not_written_to_the_public_bucket(api, db, provider_calls):
    body = _generate(api).json()

    assert f"brands/{BRAND_ID}/generations/{body['id']}.png" not in db.files


def test_history_with_missing_private_object_returns_null_image_url(api, db):
    db.bucket(PRIVATE_BUCKET).clear()

    resp = api.get(f"/brands/{BRAND_ID}/generations")

    assert resp.status_code == 200
    assert resp.json()["items"][0]["image_url"] is None


# --- previews ---------------------------------------------------------------

PREVIEW_PATH = f"brands/{BRAND_ID}/generations/{GEN_ID}.preview.jpg"


def _jpeg(width=64, height=64) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (1, 2, 3)).save(out, format="JPEG")
    return out.getvalue()


def test_generate_stores_a_jpeg_preview_next_to_the_original(api, db, provider_calls):
    body = _generate(api, platform_preset="instagram_story").json()

    preview_path = f"brands/{BRAND_ID}/generations/{body['id']}.preview.jpg"
    preview = Image.open(io.BytesIO(db.bucket(PRIVATE_BUCKET)[preview_path]))
    assert (preview.format, preview.size) == ("JPEG", (288, 512))
    assert _new_generation(db)["preview_path"] == preview_path


def test_preview_failure_does_not_fail_a_succeeded_generation(api, db, provider_calls):
    db.upload_errors_by_suffix[".preview.jpg"] = FakeStorageError("storage hiccup")

    resp = _generate(api)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "succeeded"
    row = _new_generation(db)
    assert (row["status"], row.get("preview_path")) == ("succeeded", None)


def test_history_and_detail_return_a_signed_preview_url_when_one_exists(api, db):
    db.tables["generations"][0]["preview_path"] = PREVIEW_PATH
    db.bucket(PRIVATE_BUCKET)[PREVIEW_PATH] = _jpeg()

    item = api.get(f"/brands/{BRAND_ID}/generations").json()["items"][0]
    detail = api.get(f"/brands/{BRAND_ID}/generations/{GEN_ID}").json()

    assert item["preview_url"] == _signed(PREVIEW_PATH)
    assert detail["preview_url"] == _signed(PREVIEW_PATH)


def test_detail_creates_a_missing_preview_lazily_once(api, db):
    first = api.get(f"/brands/{BRAND_ID}/generations/{GEN_ID}").json()
    stored = db.bucket(PRIVATE_BUCKET)[PREVIEW_PATH]
    second = api.get(f"/brands/{BRAND_ID}/generations/{GEN_ID}").json()

    assert first["preview_url"] == _signed(PREVIEW_PATH)
    assert second["preview_url"] == _signed(PREVIEW_PATH)
    assert Image.open(io.BytesIO(stored)).format == "JPEG"
    assert db.tables["generations"][0]["preview_path"] == PREVIEW_PATH
    assert db.bucket(PRIVATE_BUCKET)[PREVIEW_PATH] is stored


def test_lazy_preview_failure_still_returns_the_generation(api, db):
    db.upload_errors_by_suffix[".preview.jpg"] = FakeStorageError("storage hiccup")

    resp = api.get(f"/brands/{BRAND_ID}/generations/{GEN_ID}")

    assert resp.status_code == 200
    assert resp.json()["preview_url"] is None
    assert resp.json()["image_url"] == _signed(f"brands/{BRAND_ID}/generations/{GEN_ID}.png")


def test_delete_generation_removes_original_and_preview(api, db):
    db.tables["generations"][0]["preview_path"] = PREVIEW_PATH
    db.bucket(PRIVATE_BUCKET)[PREVIEW_PATH] = _jpeg()

    assert api.delete(f"/brands/{BRAND_ID}/generations/{GEN_ID}").status_code == 204
    assert db.bucket(PRIVATE_BUCKET) == {}


def test_delete_generation_also_removes_a_not_yet_migrated_public_copy(api, db):
    path = f"brands/{BRAND_ID}/generations/{GEN_ID}.png"
    db.files[path] = _png()

    assert api.delete(f"/brands/{BRAND_ID}/generations/{GEN_ID}").status_code == 204
    assert path not in db.files


def test_delete_brand_removes_originals_and_previews(api, db):
    db.tables["generations"][0]["preview_path"] = PREVIEW_PATH
    db.bucket(PRIVATE_BUCKET)[PREVIEW_PATH] = _jpeg()

    resp = api.request("DELETE", f"/brands/{BRAND_ID}", json={"confirm_name": "Acme Coffee"})

    assert resp.status_code == 204
    assert db.bucket(PRIVATE_BUCKET) == {}

