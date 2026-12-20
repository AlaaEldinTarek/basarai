"""Agent Access: agent-facing service queries see only Brands opened to agents.

A Brand with Agent Access off must look exactly like a missing Brand to an
agent, including its Brand Kit and Generation history, while web queries keep
seeing it.
"""

import pytest
from fastapi.testclient import TestClient

from app.core.auth import User, get_current_user
from app.main import app
from app.services import brands as brand_service
from app.services import generations as generation_service
from app.services import kit as kit_service
from app.services.errors import NotFoundError
from tests.fake_supabase import FakeSupabase, patch_everywhere

OWNER = "user-1"
OPEN_BRAND_ID = "10000000-0000-0000-0000-000000000001"
CLOSED_BRAND_ID = "10000000-0000-0000-0000-000000000002"
MISSING_ID = "99999999-0000-0000-0000-000000000000"
OPEN_GEN_ID = "20000000-0000-0000-0000-000000000001"
CLOSED_GEN_ID = "20000000-0000-0000-0000-000000000002"


def _brand(brand_id, name, created_at, **overrides):
    row = {
        "id": brand_id,
        "owner_user_id": OWNER,
        "name": name,
        "logo_path": None,
        "created_at": created_at,
        "updated_at": created_at,
    }
    row.update(overrides)
    return row


def _generation(gen_id, brand_id):
    return {
        "id": gen_id,
        "brand_id": brand_id,
        "prompt": "A cosy coffee shop at dawn",
        "provider": "openai",
        "model": "gpt-image-2",
        "platform_preset": "instagram_post",
        "width": 1080,
        "height": 1080,
        "logo_mode": "none",
        "status": "succeeded",
        "image_path": f"brands/{brand_id}/generations/{gen_id}.png",
        "provider_request_id": "req_abc",
        "error_code": None,
        "error_message": None,
        "created_at": "2026-06-07T12:30:00+00:00",
        "completed_at": "2026-06-07T12:30:15+00:00",
    }


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase()
    fake.tables["brands"] = [
        _brand(OPEN_BRAND_ID, "Open Brand", "2026-06-02T09:00:00+00:00", agent_access_enabled=True),
        # Inserted without the column: the migration default (off) applies.
        fake.with_defaults("brands", _brand(CLOSED_BRAND_ID, "Closed Brand", "2026-06-01T09:00:00+00:00")),
    ]
    fake.tables["brand_kits"] = []
    fake.tables["generations"] = [
        _generation(OPEN_GEN_ID, OPEN_BRAND_ID),
        _generation(CLOSED_GEN_ID, CLOSED_BRAND_ID),
    ]
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    return fake


def _assert_brand_not_found(call):
    with pytest.raises(NotFoundError) as exc:
        call()
    assert exc.value.code == "BRAND_NOT_FOUND"
    return exc.value


# --- agent-facing queries ------------------------------------------------------


def test_agent_brand_list_contains_only_brands_with_agent_access(db):
    brands = brand_service.list_brands(OWNER, for_agent=True)

    assert [b.id for b in brands] == [OPEN_BRAND_ID]


def test_agent_can_read_a_brand_with_agent_access(db):
    assert brand_service.get_brand(OWNER, OPEN_BRAND_ID, for_agent=True).name == "Open Brand"


def test_disabled_brand_is_indistinguishable_from_a_missing_one_for_agents(db):
    disabled = _assert_brand_not_found(
        lambda: brand_service.get_brand(OWNER, CLOSED_BRAND_ID, for_agent=True)
    )
    missing = _assert_brand_not_found(
        lambda: brand_service.get_brand(OWNER, MISSING_ID, for_agent=True)
    )
    assert disabled.message == missing.message


def test_agent_cannot_read_the_kit_of_a_disabled_brand(db):
    _assert_brand_not_found(lambda: kit_service.get_kit(OWNER, CLOSED_BRAND_ID, for_agent=True))


def test_agent_can_read_the_kit_of_a_brand_with_agent_access(db):
    assert kit_service.get_kit(OWNER, OPEN_BRAND_ID, for_agent=True).brand_name == "Open Brand"


def test_agent_cannot_list_the_history_of_a_disabled_brand(db):
    _assert_brand_not_found(
        lambda: generation_service.list_history(OWNER, CLOSED_BRAND_ID, for_agent=True)
    )


def test_agent_sees_the_history_of_a_brand_with_agent_access(db):
    page = generation_service.list_history(OWNER, OPEN_BRAND_ID, for_agent=True)

    assert [item.id for item in page.items] == [OPEN_GEN_ID]


def test_agent_cannot_read_a_generation_of_a_disabled_brand(db):
    _assert_brand_not_found(
        lambda: generation_service.get_generation(
            OWNER, CLOSED_BRAND_ID, CLOSED_GEN_ID, for_agent=True
        )
    )


def test_agent_can_read_a_generation_of_a_brand_with_agent_access(db):
    detail = generation_service.get_generation(OWNER, OPEN_BRAND_ID, OPEN_GEN_ID, for_agent=True)

    assert detail.id == OPEN_GEN_ID


# --- web queries are unaffected ---------------------------------------------


def test_web_brand_list_still_contains_disabled_brands(db):
    assert [b.id for b in brand_service.list_brands(OWNER)] == [OPEN_BRAND_ID, CLOSED_BRAND_ID]


def test_web_still_reads_a_disabled_brand_its_kit_and_history(db):
    assert brand_service.get_brand(OWNER, CLOSED_BRAND_ID).name == "Closed Brand"
    assert kit_service.get_kit(OWNER, CLOSED_BRAND_ID).brand_name == "Closed Brand"
    assert [i.id for i in generation_service.list_history(OWNER, CLOSED_BRAND_ID).items] == [
        CLOSED_GEN_ID
    ]
    assert generation_service.get_generation(OWNER, CLOSED_BRAND_ID, CLOSED_GEN_ID).id == CLOSED_GEN_ID


# --- the switch -------------------------------------------------------------


def test_agent_access_is_off_for_a_new_brand(db):
    brand = brand_service.create_brand(OWNER, "Fresh Brand")

    assert brand_service.get_agent_access(OWNER, brand.id) is False
    _assert_brand_not_found(lambda: brand_service.get_brand(OWNER, brand.id, for_agent=True))


def test_turning_agent_access_on_opens_the_brand_to_agents(db):
    assert brand_service.set_agent_access(OWNER, CLOSED_BRAND_ID, enabled=True) is True

    assert brand_service.get_agent_access(OWNER, CLOSED_BRAND_ID) is True
    assert brand_service.get_brand(OWNER, CLOSED_BRAND_ID, for_agent=True).name == "Closed Brand"


def test_turning_agent_access_off_hides_the_brand_from_agents(db):
    assert brand_service.set_agent_access(OWNER, OPEN_BRAND_ID, enabled=False) is False

    assert brand_service.list_brands(OWNER, for_agent=True) == []
    _assert_brand_not_found(
        lambda: generation_service.get_generation(OWNER, OPEN_BRAND_ID, OPEN_GEN_ID, for_agent=True)
    )


def test_only_the_owner_can_switch_agent_access(db):
    _assert_brand_not_found(
        lambda: brand_service.set_agent_access("user-2", CLOSED_BRAND_ID, enabled=True)
    )
    assert brand_service.get_agent_access(OWNER, CLOSED_BRAND_ID) is False


# --- the web app's switch over REST -----------------------------------------


@pytest.fixture
def api(db):
    app.dependency_overrides[get_current_user] = lambda: User(id=OWNER, email="o@example.com")
    yield TestClient(app)
    app.dependency_overrides.pop(get_current_user, None)


def test_web_reads_the_agent_access_switch(api):
    resp = api.get(f"/brands/{CLOSED_BRAND_ID}/agent-access")

    assert resp.status_code == 200
    assert resp.json() == {"agent_access_enabled": False}


def test_web_turns_agent_access_on(api):
    resp = api.put(f"/brands/{CLOSED_BRAND_ID}/agent-access", json={"agent_access_enabled": True})

    assert resp.status_code == 200
    assert resp.json() == {"agent_access_enabled": True}
    assert brand_service.get_brand(OWNER, CLOSED_BRAND_ID, for_agent=True).name == "Closed Brand"


def test_web_switch_on_another_users_brand_is_404(api, db):
    db.tables["brands"].append(
        _brand(MISSING_ID, "Not Yours", "2026-06-01T09:00:00+00:00", owner_user_id="user-2")
    )

    resp = api.put(f"/brands/{MISSING_ID}/agent-access", json={"agent_access_enabled": True})

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "BRAND_NOT_FOUND"


def test_web_switch_requires_a_boolean(api):
    resp = api.put(f"/brands/{CLOSED_BRAND_ID}/agent-access", json={})

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
