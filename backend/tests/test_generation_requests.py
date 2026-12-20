"""Generation Requests through REST: idempotent web generation and Generation Source."""

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.auth import User, get_current_user
from app.main import app
from app.services.providers.base import ProviderError, ProviderResult
from tests.fake_supabase import FakeSupabase, patch_everywhere

OWNER = "user-1"
BRAND_ID = "10000000-0000-0000-0000-000000000001"
BODY = {"prompt": "A latte on a wooden table", "provider": "openai", "platform_preset": "instagram_post"}


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", (64, 64), (200, 30, 30, 255)).save(out, format="PNG")
    return out.getvalue()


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
        }
    ]
    fake.tables["brand_kits"] = []
    fake.tables["provider_keys"] = [
        {"id": "k1", "brand_id": BRAND_ID, "provider": "openai", "is_active": True, "vault_secret_id": "s1"}
    ]
    fake.secrets["s1"] = "sk-test"
    fake.tables["generations"] = []
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    return fake


@pytest.fixture
def provider(monkeypatch):
    calls = []
    behaviour = {"fail": None}

    async def fake_openai(**kwargs):
        calls.append(kwargs)
        if behaviour["fail"]:
            raise behaviour["fail"]
        return ProviderResult(image_bytes=_png(), request_id="req_new")

    patch_everywhere(monkeypatch, "openai_generate", fake_openai)
    return calls, behaviour


@pytest.fixture
def api(db):
    app.dependency_overrides[get_current_user] = lambda: User(id=OWNER, email="o@example.com")
    yield TestClient(app)
    app.dependency_overrides.pop(get_current_user, None)


def _generate(api, key, **overrides):
    headers = {"Idempotency-Key": key} if key else {}
    return api.post(f"/brands/{BRAND_ID}/generate", json={**BODY, **overrides}, headers=headers)


def test_retry_with_the_same_key_returns_the_original_generation_without_calling_the_provider(
    api, db, provider
):
    calls, _ = provider
    first = _generate(api, "key-1")
    retry = _generate(api, "key-1")

    assert first.status_code == retry.status_code == 200
    assert retry.json() == first.json()
    assert len(calls) == 1
    assert len(db.tables["generations"]) == 1


def test_a_new_key_starts_a_new_generation(api, db, provider):
    calls, _ = provider
    first = _generate(api, "key-1")
    second = _generate(api, "key-2")

    assert first.json()["id"] != second.json()["id"]
    assert len(calls) == 2


def test_reusing_a_key_with_different_inputs_is_an_idempotency_conflict(api, db, provider):
    calls, _ = provider
    _generate(api, "key-1")

    resp = _generate(api, "key-1", prompt="A completely different picture")

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(calls) == 1
    assert len(db.tables["generations"]) == 1


def test_replay_after_deleting_the_generation_creates_no_new_work(api, db, provider):
    calls, _ = provider
    generation_id = _generate(api, "key-1").json()["id"]
    assert api.delete(f"/brands/{BRAND_ID}/generations/{generation_id}").status_code == 204

    resp = _generate(api, "key-1")

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "GENERATION_NOT_FOUND"
    assert len(calls) == 1
    assert db.tables["generations"] == []


def test_replay_after_deleting_the_brand_is_not_found_and_creates_no_new_work(api, db, provider):
    calls, _ = provider
    _generate(api, "key-1")
    resp = api.request("DELETE", f"/brands/{BRAND_ID}", json={"confirm_name": "Acme Coffee"})
    assert resp.status_code == 204

    replay = _generate(api, "key-1")

    assert replay.status_code == 404
    assert replay.json()["error"]["code"] == "BRAND_NOT_FOUND"
    assert len(calls) == 1
    assert len(db.tables["generation_requests"]) == 1


def test_replay_of_a_failed_generation_returns_the_same_failure_without_calling_again(api, provider):
    calls, behaviour = provider
    behaviour["fail"] = ProviderError("CONTENT_POLICY", "The provider rejected this prompt.")
    first = _generate(api, "key-1")
    behaviour["fail"] = None

    retry = _generate(api, "key-1")

    assert first.status_code == retry.status_code == 502
    assert retry.json()["error"]["code"] == "CONTENT_POLICY"
    assert len(calls) == 1


def test_a_failed_validation_does_not_hold_the_key(api, db, provider, monkeypatch):
    calls, _ = provider
    rejected = _generate(api, "key-1", provider="gemini")
    assert rejected.json()["error"]["code"] == "NO_ACTIVE_KEY"
    db.tables["provider_keys"].append(
        {"id": "k2", "brand_id": BRAND_ID, "provider": "gemini", "is_active": True, "vault_secret_id": "s1"}
    )

    def fake_gemini(**kwargs):
        calls.append(kwargs)
        return ProviderResult(image_bytes=_png(), request_id="req_g")

    patch_everywhere(monkeypatch, "gemini_generate", fake_gemini)

    resp = _generate(api, "key-1", provider="gemini")

    assert resp.status_code == 200, resp.text
    assert len(calls) == 1


def test_web_generations_record_web_source_and_finish_their_request(api, db, provider):
    _generate(api, "key-1")

    [generation] = db.tables["generations"]
    [request] = db.tables["generation_requests"]
    assert generation["source"] == "web"
    assert generation["client_name"] is None
    assert request["state"] == "succeeded"
    assert request["finished_at"] is not None
    assert "prompt" not in request
    assert BODY["prompt"] not in str(request)


def test_generation_without_a_key_still_works(api, db, provider):
    calls, _ = provider
    first = _generate(api, None)
    second = _generate(api, None)

    assert first.status_code == second.status_code == 200
    assert len(calls) == 2


@pytest.mark.parametrize("key", ["", "x" * 256])
def test_an_invalid_key_is_a_validation_error(api, provider, key):
    resp = api.post(f"/brands/{BRAND_ID}/generate", json=BODY, headers={"Idempotency-Key": key})

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
