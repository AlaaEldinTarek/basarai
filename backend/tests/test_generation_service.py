"""Service-layer seam shared by REST and MCP: ownership and request validation."""

import pytest

from app.services import brands as brand_service
from app.services import generations as generation_service
from app.services.errors import NotFoundError, ValidationError
from tests.fake_supabase import FakeSupabase, patch_everywhere

OWNER = "user-1"
BRAND_ID = "10000000-0000-0000-0000-000000000001"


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
            "updated_at": "2026-06-01T09:00:00+00:00",
        }
    ]
    fake.tables["provider_keys"] = [
        {"id": "k1", "brand_id": BRAND_ID, "provider": "openai", "is_active": True, "vault_secret_id": "s1"},
        {"id": "k2", "brand_id": BRAND_ID, "provider": "gemini", "is_active": False, "vault_secret_id": "s2"},
    ]
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    return fake


def test_owned_brand_is_returned_to_its_owner(db):
    assert brand_service.get_owned_brand(OWNER, BRAND_ID)["name"] == "Acme Coffee"


def test_owned_brand_is_hidden_from_other_users(db):
    with pytest.raises(NotFoundError) as exc:
        brand_service.get_owned_brand("user-2", BRAND_ID)
    assert exc.value.code == "BRAND_NOT_FOUND"


def test_generation_service_checks_ownership_before_reading(db):
    with pytest.raises(NotFoundError) as exc:
        generation_service.list_history("user-2", BRAND_ID)
    assert exc.value.code == "BRAND_NOT_FOUND"


def test_validated_request_resolves_preset_size_model_and_key(db):
    brand = brand_service.get_owned_brand(OWNER, BRAND_ID)

    plan = generation_service.validate_generation_request(
        brand, provider="openai", platform_preset="instagram_story", logo_mode="prompt"
    )

    assert (plan.width, plan.height) == (1080, 1920)
    assert plan.aspect_ratio == "9:16"
    assert plan.model == "gpt-image-2.6-flare"
    assert plan.active_key["id"] == "k1"


def test_logo_mode_needing_a_logo_is_rejected_without_one(db):
    brand = brand_service.get_owned_brand(OWNER, BRAND_ID)

    with pytest.raises(ValidationError) as exc:
        generation_service.validate_generation_request(
            brand, provider="openai", platform_preset="instagram_post", logo_mode="both"
        )
    assert exc.value.code == "LOGO_REQUIRED"


def test_provider_with_only_an_inactive_key_is_rejected(db):
    brand = brand_service.get_owned_brand(OWNER, BRAND_ID)

    with pytest.raises(ValidationError) as exc:
        generation_service.validate_generation_request(
            brand, provider="gemini", platform_preset="instagram_post", logo_mode="none"
        )
    assert exc.value.code == "NO_ACTIVE_KEY"


def test_unknown_preset_is_rejected(db):
    brand = brand_service.get_owned_brand(OWNER, BRAND_ID)

    with pytest.raises(ValidationError) as exc:
        generation_service.validate_generation_request(
            brand, provider="openai", platform_preset="billboard", logo_mode="none"
        )
    assert exc.value.code == "VALIDATION_ERROR"
