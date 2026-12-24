# ruff: noqa: F811  (pytest fixtures are imported and then requested by name)
"""Reuse of a Based-On Generation (ADR 0006) through REST and MCP.

The reservation itself is tested against real PostgreSQL in
tests/db/test_based_on_db.py; these tests use the in-memory mirror.
"""

import hashlib
import json

import pytest

from app.config import settings
from app.services import generation_requests
from tests.test_agent_transport import B, call, transport  # noqa: F401
from tests.test_rest_regression import (  # noqa: F401
    BRAND_ID,
    FAILED_GEN_ID,
    GEN_ID,
    MISSING_ID,
    OTHER_BRAND_ID,
    PENDING_GEN_ID,
    _error,
    _generation,
    api,
    db,
    provider_calls,
)

UNCERTAIN_ID = "20000000-0000-0000-0000-000000000009"
STRANGERS_GEN_ID = "20000000-0000-0000-0000-000000000008"


def _reuse(api, key, based_on=GEN_ID, **overrides):
    body = {
        "prompt": "A cosy coffee shop at dusk",
        "provider": "openai",
        "platform_preset": "instagram_post",
        "based_on_generation_id": based_on,
        "kind": "reuse",
        **overrides,
    }
    return api.post(f"/brands/{BRAND_ID}/generate", json=body, headers={"Idempotency-Key": key})


@pytest.fixture
def more_generations(db):
    db.tables["generations"] += [
        _generation(id=UNCERTAIN_ID, status="failed", image_path=None, error_code="PROVIDER_OUTCOME_UNKNOWN",
                    error_message="Your provider may have charged you."),
        _generation(id=STRANGERS_GEN_ID, brand_id=OTHER_BRAND_ID, image_path=None),
    ]


def test_a_reuse_records_its_based_on_generation(api, db, provider_calls):
    resp = _reuse(api, "reuse-1")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["based_on_generation_id"], body["based_on_kind"]) == (GEN_ID, "reuse")
    assert body["prompt"] == "A cosy coffee shop at dusk"  # the edited default
    assert len(provider_calls) == 1
    detail = api.get(f"/brands/{BRAND_ID}/generations/{body['id']}").json()
    assert (detail["based_on_generation_id"], detail["based_on_kind"]) == (GEN_ID, "reuse")


def test_kind_defaults_to_reuse_and_needs_a_based_on_generation(api, provider_calls):
    body = {"prompt": "A cosy coffee shop at dusk", "provider": "openai", "platform_preset": "instagram_post"}

    defaulted = api.post(f"/brands/{BRAND_ID}/generate", json={**body, "based_on_generation_id": GEN_ID})
    alone = api.post(f"/brands/{BRAND_ID}/generate", json={**body, "kind": "reuse"})
    edit = api.post(f"/brands/{BRAND_ID}/generate", json={**body, "based_on_generation_id": GEN_ID, "kind": "edit"})

    assert defaulted.json()["based_on_kind"] == "reuse"
    assert alone.json()["error"]["code"] == "VALIDATION_ERROR"
    assert edit.json()["error"]["code"] == "VALIDATION_ERROR"  # Variations and Edits come later
    assert len(provider_calls) == 1


def test_a_failed_generation_can_be_reused(api, provider_calls):
    assert _reuse(api, "from-failed", based_on=FAILED_GEN_ID).status_code == 200


@pytest.mark.parametrize("based_on", [STRANGERS_GEN_ID, MISSING_ID, PENDING_GEN_ID])
def test_only_a_final_generation_of_the_same_brand_can_be_reused(api, db, more_generations, provider_calls, based_on):
    requests_before = len(db.tables.get("generation_requests", []))

    resp = _reuse(api, "elsewhere", based_on=based_on)

    _error(resp, 404, "GENERATION_NOT_FOUND", "Generation not found")
    assert provider_calls == []
    assert len(db.tables.get("generation_requests", [])) == requests_before


def test_another_users_brand_stays_hidden(api, more_generations, provider_calls):
    body = {"prompt": "A cosy coffee shop", "provider": "openai", "platform_preset": "instagram_post",
            "based_on_generation_id": STRANGERS_GEN_ID}

    resp = api.post(f"/brands/{OTHER_BRAND_ID}/generate", json=body)

    _error(resp, 404, "BRAND_NOT_FOUND", "Brand not found")
    assert provider_calls == []


def test_changing_only_the_based_on_generation_is_an_idempotency_conflict(api, provider_calls):
    plain = {"prompt": "A cosy coffee shop at dusk", "provider": "openai", "platform_preset": "instagram_post"}
    first = api.post(f"/brands/{BRAND_ID}/generate", json=plain, headers={"Idempotency-Key": "same"})

    linked = _reuse(api, "same")
    other_source = _reuse(api, "linked")
    other_source_again = _reuse(api, "linked", based_on=FAILED_GEN_ID)

    assert first.status_code == 200
    assert linked.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert other_source.status_code == 200
    assert other_source_again.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(provider_calls) == 2


def test_requests_without_a_based_on_generation_keep_their_fingerprint():
    inputs = {"brand_id": BRAND_ID, "prompt": "p", "provider": "openai",
              "platform_preset": "instagram_post", "logo_mode": "none"}
    before = hashlib.sha256(
        json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()

    assert generation_requests.fingerprint(**inputs) == before
    assert generation_requests.fingerprint(**inputs, based_on_generation_id=None, kind=None) == before


def test_reusing_an_uncertain_outcome_needs_confirmation_even_with_changed_inputs(
    api, db, more_generations, provider_calls
):
    # Nothing matches its duplicate-charge fingerprint: only the link triggers this.
    error = _reuse(api, "uncertain", based_on=UNCERTAIN_ID, prompt="Something else entirely",
                   platform_preset="instagram_story").json()["error"]

    assert error["code"] == "CONFIRMATION_REQUIRED"
    assert provider_calls == []
    assert not db.tables.get("generation_requests")
    assert db.tables["charge_confirmations"][0]["uncertain_generation_id"] == UNCERTAIN_ID

    api.post(f"/me/charge-confirmations/{error['confirmation_id']}/approve")
    resent = _reuse(api, "uncertain", based_on=UNCERTAIN_ID, prompt="Something else entirely",
                    platform_preset="instagram_story")

    assert resent.status_code == 200, resent.text
    assert resent.json()["based_on_generation_id"] == UNCERTAIN_ID
    assert len(provider_calls) == 1


def test_deleting_the_based_on_generation_keeps_the_reuse(api, provider_calls):
    reuse = _reuse(api, "reuse-1").json()

    assert api.delete(f"/brands/{BRAND_ID}/generations/{GEN_ID}").status_code == 204
    detail = api.get(f"/brands/{BRAND_ID}/generations/{reuse['id']}")

    assert detail.status_code == 200
    assert (detail.json()["based_on_generation_id"], detail.json()["based_on_kind"]) == (None, "reuse")


# --- MCP ---------------------------------------------------------------------

LONG_PROMPT = "A sunlit flat lay of single-origin coffee beans, " * 6


@pytest.fixture
def agent(transport, monkeypatch):
    """An approved Agent Connection with two finished Generations on Brand B."""
    client, fake = transport
    monkeypatch.setattr(settings, "MCP_GENERATION_WAIT_SECONDS", 0)
    # No vault secret: the worker stops before any provider call.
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
            if request["id"] == row.get("request_id"):  # reserve_agent_generation links the connection
                request["agent_connection_id"] = params["p_connection"]
        return row

    monkeypatch.setattr(fake, "_rpc_reserve_agent_generation", reserve, raising=False)
    fake.tables["generations"] = [
        _generation(id=GEN_ID, brand_id=B, prompt=LONG_PROMPT, image_path=None),
        _generation(id=UNCERTAIN_ID, brand_id=B, status="failed", image_path=None,
                    error_code="PROVIDER_OUTCOME_UNKNOWN", error_message="Uncertain"),
    ]
    return client, fake


def _agent_generate(client, key, **args):
    args = {"prompt": "Coffee beans at dusk", "provider": "openai", "platform_preset": "instagram_post", **args}
    return call(
        client, "generate_image", "generations:read,generations:write", brand_id=B, idempotency_key=key, **args
    ).json()["result"]


def test_mcp_reuse_records_its_based_on_generation(agent):
    client, fake = agent

    _agent_generate(client, "reuse", based_on_generation_id=GEN_ID, kind="reuse")

    [request] = fake.tables["generation_requests"]
    reused = next(g for g in fake.tables["generations"] if g["id"] == request["generation_id"])
    assert (reused["based_on_generation_id"], reused["based_on_kind"]) == (GEN_ID, "reuse")
    assert reused["prompt"] == "Coffee beans at dusk"


def test_mcp_generate_without_a_based_on_generation_still_works(agent):
    client, fake = agent

    _agent_generate(client, "plain")

    [request] = fake.tables["generation_requests"]
    plain = next(g for g in fake.tables["generations"] if g["id"] == request["generation_id"])
    assert (plain["based_on_generation_id"], plain["based_on_kind"]) == (None, None)


def test_mcp_reuse_of_another_brands_generation_is_not_found(agent):
    client, fake = agent
    fake.tables["generations"].append(
        _generation(id=STRANGERS_GEN_ID, brand_id=fake.tables["brands"][2]["id"], image_path=None)
    )

    result = _agent_generate(client, "elsewhere", based_on_generation_id=STRANGERS_GEN_ID)

    assert result["isError"] and result["structuredContent"]["code"] == "NOT_FOUND"
    assert not fake.tables.get("generation_requests")


def test_mcp_reuse_of_an_uncertain_outcome_needs_confirmation_even_with_changed_inputs(agent):
    client, fake = agent

    result = _agent_generate(client, "uncertain", based_on_generation_id=UNCERTAIN_ID,
                             platform_preset="instagram_story")

    error = result["structuredContent"]
    assert error["code"] == "CONFIRMATION_REQUIRED" and error["retryable"]
    assert error["confirmation_url"].endswith("/account/confirmations/" + error["confirmation_id"])
    assert not fake.tables.get("generation_requests")

    fake._rpc_decide_charge_confirmation("mine", error["confirmation_id"], True)
    again = _agent_generate(client, "uncertain", based_on_generation_id=UNCERTAIN_ID,
                            platform_preset="instagram_story")

    assert not again["structuredContent"].get("code", "").startswith("CONFIRMATION_")
    [request] = fake.tables["generation_requests"]
    assert request["agent_connection_id"] == "test"


@pytest.mark.parametrize("prompt", ["Short latte", LONG_PROMPT], ids=["short", "long"])
def test_mcp_get_generation_returns_the_full_prompt_and_listings_carry_no_prompt_text(agent, prompt):
    client, fake = agent
    fake.tables["generations"][0]["prompt"] = prompt

    detail = call(client, "get_generation", "generations:read", brand_id=B, generation_id=GEN_ID,
                  include_preview=False).json()["result"]
    listing = call(client, "list_generations", "generations:read", brand_id=B).json()["result"]

    assert detail["structuredContent"]["prompt"] == prompt
    item = next(i for i in listing["structuredContent"]["items"] if i["id"] == GEN_ID)
    assert "prompt" not in item and "prompt_excerpt" not in item
    # Neither the prompt nor any excerpt of it appears anywhere in the result.
    assert prompt[:40] not in json.dumps(listing)


def test_rest_history_keeps_the_prompt_excerpt(api):
    [item] = [i for i in api.get(f"/brands/{BRAND_ID}/generations").json()["items"] if i["id"] == GEN_ID]

    assert item["prompt_excerpt"] == "A cosy coffee shop at dawn"
