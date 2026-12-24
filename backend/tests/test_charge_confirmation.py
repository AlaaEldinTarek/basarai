# ruff: noqa: F811  (pytest fixtures are imported and then requested by name)
"""Charge Confirmation (ADR 0005) through REST, the web-only routes and MCP.

The gate itself is tested against real PostgreSQL in
tests/db/test_charge_confirmation_db.py; these tests use the in-memory mirror.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.core.auth import User, get_current_user
from app.main import app
from app.services import generation_queue
from tests.test_agent_transport import B, call, transport  # noqa: F401
from tests.test_rest_regression import (  # noqa: F401
    BRAND_ID,
    GEN_ID,
    OWNER,
    STRANGER,
    api,
    db,
    provider_calls,
)

PROMPT = "A latte on a wooden table"


@pytest.fixture
def uncertain(db):
    """An Uncertain Outcome for the owner's brand with the default test inputs."""
    db.record_uncertain_outcome(
        {"id": GEN_ID, "brand_id": BRAND_ID, "prompt": PROMPT, "provider": "openai",
         "platform_preset": "instagram_post", "logo_mode": "none"},
        OWNER,
    )


def _send(api, key, **overrides):
    body = {"prompt": PROMPT, "provider": "openai", "platform_preset": "instagram_post", **overrides}
    return api.post(f"/brands/{BRAND_ID}/generate", json=body, headers={"Idempotency-Key": key})


def test_web_request_matching_an_uncertain_outcome_needs_confirmation(api, db, uncertain, provider_calls):
    generations_before = len(db.tables["generations"])

    resp = _send(api, "retry", prompt="  A latte   on a wooden table ")

    assert resp.status_code == 409, resp.text
    error = resp.json()["error"]
    assert error["code"] == "CONFIRMATION_REQUIRED"
    assert error["confirmation_url"] == (
        f"{settings.WEB_APP_URL.rstrip('/')}/account/confirmations/{error['confirmation_id']}"
    )
    assert len(db.tables["generations"]) == generations_before
    assert not db.tables.get("generation_requests")
    assert provider_calls == []


def test_approving_then_resending_the_same_key_runs_once(api, db, uncertain, provider_calls):
    confirmation = _send(api, "retry").json()["error"]["confirmation_id"]

    approved = api.post(f"/me/charge-confirmations/{confirmation}/approve")
    resent = _send(api, "retry")

    assert approved.json() == {"id": confirmation, "state": "approved"}
    assert resent.status_code == 200, resent.text
    assert resent.json()["status"] == "succeeded"
    assert len(provider_calls) == 1
    assert db.tables["charge_confirmations"][0]["state"] == "consumed"
    # Approving twice is harmless; changing your mind afterwards is not allowed.
    assert api.post(f"/me/charge-confirmations/{confirmation}/approve").status_code == 200
    assert api.post(f"/me/charge-confirmations/{confirmation}/decline").json()["error"]["code"] == "CONFIRMATION_CONSUMED"


def test_a_caller_without_an_idempotency_key_can_resend_after_approval(api, db, uncertain, provider_calls):
    body = {"prompt": PROMPT, "provider": "openai", "platform_preset": "instagram_post"}
    error = api.post(f"/brands/{BRAND_ID}/generate", json=body).json()["error"]
    assert error["code"] == "CONFIRMATION_REQUIRED"

    api.post(f"/me/charge-confirmations/{error['confirmation_id']}/approve")
    resent = _send(api, error["idempotency_key"])

    assert resent.status_code == 200, resent.text
    assert len(provider_calls) == 1
    assert len(db.tables["charge_confirmations"]) == 1


def test_a_deleted_brands_confirmation_can_no_longer_be_read_or_decided(api, db, uncertain):
    confirmation = _send(api, "retry").json()["error"]["confirmation_id"]

    db.table("brands").delete().eq("id", BRAND_ID).execute()

    assert db.tables["charge_confirmations"][0]["pending_request"] is None
    assert api.get(f"/me/charge-confirmations/{confirmation}").status_code == 404
    assert api.post(f"/me/charge-confirmations/{confirmation}/approve").status_code == 404
    assert api.get("/me/charge-confirmations").json() == []
    assert len(db.tables["duplicate_charge_fingerprints"]) == 1


def test_a_declined_key_stays_declined(api, uncertain, provider_calls):
    confirmation = _send(api, "retry").json()["error"]["confirmation_id"]
    api.post(f"/me/charge-confirmations/{confirmation}/decline")

    resp = _send(api, "retry")

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "CONFIRMATION_DECLINED"
    assert provider_calls == []


def test_different_inputs_do_not_need_confirmation(api, uncertain, provider_calls):
    resp = _send(api, "fresh", platform_preset="instagram_story")

    assert resp.status_code == 200, resp.text
    assert len(provider_calls) == 1


def test_the_pending_list_and_detail_show_what_is_being_approved(api, uncertain):
    confirmation = _send(api, "retry").json()["error"]["confirmation_id"]

    [pending] = api.get("/me/charge-confirmations").json()
    detail = api.get(f"/me/charge-confirmations/{confirmation}").json()

    assert pending == detail
    assert pending["id"] == confirmation
    assert pending["state"] == "pending"
    assert pending["brand_name"] == "Acme Coffee"
    assert pending["prompt"] == PROMPT
    assert pending["from_agent"] is False
    api.post(f"/me/charge-confirmations/{confirmation}/approve")
    assert api.get("/me/charge-confirmations").json() == []
    assert api.get(f"/me/charge-confirmations/{confirmation}").json()["prompt"] is None


def test_another_user_cannot_see_or_decide_a_confirmation(api, uncertain):
    confirmation = _send(api, "retry").json()["error"]["confirmation_id"]
    app.dependency_overrides[get_current_user] = lambda: User(id=STRANGER, email="s@example.com")

    assert api.get(f"/me/charge-confirmations/{confirmation}").status_code == 404
    assert api.post(f"/me/charge-confirmations/{confirmation}/approve").status_code == 404
    assert api.get("/me/charge-confirmations").json() == []


def test_the_sweep_expires_undecided_confirmations(api, db, uncertain):
    _send(api, "retry")
    expired_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    db.tables["charge_confirmations"][0]["expires_at"] = expired_at

    generation_queue.purge_charge_confirmations()

    assert db.tables["charge_confirmations"][0]["state"] == "expired"
    assert db.tables["charge_confirmations"][0]["pending_request"] is None


def test_mcp_returns_the_approval_link_and_reserves_nothing(transport, monkeypatch):
    client, fake = transport
    monkeypatch.setattr(settings, "MCP_GENERATION_WAIT_SECONDS", 0)
    fake.tables["provider_keys"] = [
        {"id": "k", "brand_id": B, "provider": "openai", "is_active": True, "vault_secret_id": "s"}
    ]
    fake.tables["agent_connections"] = [{
        "id": "test", "user_id": "mine", "spending_approved": True,
        "scopes": ["generations:read", "generations:write"], "client_name": "Client", "client_version": "1",
    }]
    monkeypatch.setattr(
        "app.services.connections.touch",
        lambda data: {"id": "test", "user_id": "mine", "scopes": data["scopes"], "spending_approved": True},
    )

    def reserve(**params):
        row = fake._reserve_generation_request({
            "p_user_id": "mine", "p_brand_id": B, "p_source": "mcp", "p_client_name": "Client",
            "p_client_version": "1", "p_idempotency_key": params["p_key"],
            "p_fingerprint": params["p_fingerprint"], "p_agent_connection_id": params["p_connection"],
            **{"p_" + k: v for k, v in params["p_input"].items()},
        })[0]
        for request in fake.tables.get("generation_requests", []):
            if request["id"] == row["request_id"]:  # reserve_agent_generation links the connection
                request["agent_connection_id"] = params["p_connection"]
        return row

    monkeypatch.setattr(fake, "_rpc_reserve_agent_generation", reserve, raising=False)
    fake.record_uncertain_outcome(
        {"id": "uncertain", "brand_id": B, "prompt": "coffee", "provider": "openai",
         "platform_preset": "instagram_post", "logo_mode": "none"},
        "mine",
    )

    def send():
        return call(
            client, "generate_image", "generations:read,generations:write",
            brand_id=B, prompt="coffee", provider="openai", platform_preset="instagram_post",
            logo_mode="none", idempotency_key="agent-key",
        ).json()["result"]

    result = send()

    error = result["structuredContent"]
    assert error["code"] == "CONFIRMATION_REQUIRED" and error["retryable"]
    assert error["confirmation_url"].endswith("/account/confirmations/" + error["confirmation_id"])
    text = " ".join(item["text"] for item in result["content"] if item["type"] == "text")
    assert error["confirmation_url"] in text
    assert not fake.tables.get("generation_requests")
    assert fake.tables["charge_confirmations"][0]["agent_connection_id"] == "test"

    fake._rpc_decide_charge_confirmation("mine", error["confirmation_id"], True)
    # The approved key gets past the gate. With no vault secret the worker stops before any provider call.
    assert not send()["structuredContent"].get("code", "").startswith("CONFIRMATION_")
    assert len(fake.tables["generation_requests"]) == 1
