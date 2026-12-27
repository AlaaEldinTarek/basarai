# ruff: noqa: F811  (pytest fixtures are imported and then requested by name)
"""Variation and Edit on web and MCP (#41, ADR 0006). All providers are faked.

The reservation's eligibility check is tested against real PostgreSQL in
tests/db/test_variation_edit_db.py; these tests use the in-memory mirror.
"""

import asyncio

import pytest

from app.config import settings
from app.services import generation_queue
from app.services.based_on import MAX_VARIATION_NOTE, VARIATION_INSTRUCTION
from tests.fake_supabase import patch_everywhere
from tests.test_agent_transport import B, call, transport  # noqa: F401
from tests.test_edit_paths import CLEAN, ORIGINAL, EditProvider
from tests.test_rest_regression import (  # noqa: F401
    BRAND_ID,
    FAILED_GEN_ID,
    OTHER_BRAND_ID,
    OWNER,
    PRIVATE_BUCKET,
    _generation,
    api,
    db,
    provider_calls,
)

SOURCE_ID = "40000000-0000-0000-0000-000000000001"
REUSE_ONLY_ID = "40000000-0000-0000-0000-000000000002"
UNCERTAIN_ID = "40000000-0000-0000-0000-000000000003"
STRANGERS_ID = "40000000-0000-0000-0000-000000000004"
INSTRUCTION = "Make it autumn"


@pytest.fixture
def edits(monkeypatch):
    fake = EditProvider()
    patch_everywhere(monkeypatch, "openai_edit", fake)
    return fake


def _source(fake, brand_id, generation_id=SOURCE_ID, *, clean_copy=True, **overrides):
    """A succeeded Generation with its clean image: a clean copy beside a watermarked original."""
    image_path = f"brands/{brand_id}/generations/{generation_id}.png"
    clean_path = f"brands/{brand_id}/generations/{generation_id}.clean.png" if clean_copy else None
    row = _generation(
        id=generation_id, brand_id=brand_id, image_path=image_path, logo_mode="watermark" if clean_copy else "none",
        clean_image_path=clean_path, clean_image_available=True, **overrides,
    )
    fake.tables.setdefault("generations", []).append(row)
    fake.bucket(PRIVATE_BUCKET)[image_path] = ORIGINAL if clean_copy else CLEAN
    if clean_path:
        fake.bucket(PRIVATE_BUCKET)[clean_path] = CLEAN
    return row


@pytest.fixture
def sources(db):
    _source(db, BRAND_ID)
    db.tables["generations"] += [
        _generation(id=REUSE_ONLY_ID, clean_image_available=False),
        _generation(id=UNCERTAIN_ID, status="failed", image_path=None, error_code="PROVIDER_OUTCOME_UNKNOWN",
                    error_message="Your provider may have charged you."),
        _generation(id=STRANGERS_ID, brand_id=OTHER_BRAND_ID, clean_image_available=True),
    ]


# --- web --------------------------------------------------------------------


def _send(api, key, kind, based_on=SOURCE_ID, **overrides):
    body = {"provider": "openai", "platform_preset": "instagram_post", "based_on_generation_id": based_on,
            "kind": kind, **overrides}
    return api.post(f"/brands/{BRAND_ID}/generate", json=body, headers={"Idempotency-Key": key})


@pytest.mark.parametrize("note", [None, "In autumn colours"])
def test_a_variation_sends_the_clean_image_with_its_fixed_instruction(api, sources, edits, note):
    resp = _send(api, "variation", "variation", **({"prompt": note} if note else {}))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    expected = VARIATION_INSTRUCTION if note is None else f"{VARIATION_INSTRUCTION}\n\nNote: {note}"
    assert (body["based_on_generation_id"], body["based_on_kind"], body["prompt"]) == (
        SOURCE_ID, "variation", expected)
    [sent] = edits.calls
    assert sent["image_bytes"] == CLEAN  # never the watermarked original
    assert expected in sent["prompt"]


def test_a_variation_note_must_fit_the_prompt_limit(api, sources, edits):
    fits = _send(api, "fits", "variation", prompt="n" * MAX_VARIATION_NOTE)
    too_long = _send(api, "too-long", "variation", prompt="n" * (MAX_VARIATION_NOTE + 1))

    assert fits.status_code == 200, fits.text
    assert len(fits.json()["prompt"]) == 4000
    assert too_long.json()["error"]["code"] == "VALIDATION_ERROR"
    assert len(edits.calls) == 1


def test_an_edit_sends_the_users_instruction_and_needs_one(api, db, sources, edits):
    missing = _send(api, "no-instruction", "edit")
    resp = _send(api, "edit", "edit", prompt=INSTRUCTION)

    assert missing.json()["error"]["code"] == "VALIDATION_ERROR"
    assert resp.status_code == 200, resp.text
    assert (resp.json()["based_on_kind"], resp.json()["prompt"]) == ("edit", INSTRUCTION)
    [sent] = edits.calls
    assert sent["image_bytes"] == CLEAN and INSTRUCTION in sent["prompt"]
    assert len(db.tables["generation_requests"]) == 1


INELIGIBLE = {
    "failed": (FAILED_GEN_ID, 409, "SOURCE_IMAGE_UNAVAILABLE"),
    "uncertain": (UNCERTAIN_ID, 409, "SOURCE_IMAGE_UNAVAILABLE"),
    "reuse-only": (REUSE_ONLY_ID, 409, "SOURCE_IMAGE_UNAVAILABLE"),
    "another brand": (STRANGERS_ID, 404, "GENERATION_NOT_FOUND"),
}


@pytest.mark.parametrize("kind", ["variation", "edit"])
@pytest.mark.parametrize("ineligible", INELIGIBLE.values(), ids=INELIGIBLE.keys())
def test_an_ineligible_source_reserves_nothing(api, db, sources, edits, provider_calls, kind, ineligible):
    based_on, status, code = ineligible
    generations_before = len(db.tables["generations"])

    resp = _send(api, "ineligible", kind, based_on=based_on, prompt=INSTRUCTION)

    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    assert not db.tables.get("generation_requests") and not db.tables.get("charge_confirmations")
    assert len(db.tables["generations"]) == generations_before
    assert edits.calls == [] and provider_calls == []


def test_an_ineligible_source_can_still_be_reused(api, sources, provider_calls):
    resp = _send(api, "reuse", "reuse", based_on=REUSE_ONLY_ID, prompt="A cosy coffee shop at dusk")

    assert resp.status_code == 200, resp.text
    assert len(provider_calls) == 1


def test_a_generation_says_whether_it_can_be_varied_or_edited(api, sources):
    def available(generation_id):
        return api.get(f"/brands/{BRAND_ID}/generations/{generation_id}").json()["variation_and_edit_available"]

    assert available(SOURCE_ID) is True
    assert available(REUSE_ONLY_ID) is False
    assert available(FAILED_GEN_ID) is False


def test_an_edit_replays_and_conflicts_like_any_generation(api, db, sources, edits):
    first = _send(api, "same", "edit", prompt=INSTRUCTION)
    replay = _send(api, "same", "edit", prompt=INSTRUCTION)
    changed = _send(api, "same", "edit", prompt="Make it winter")
    as_variation = _send(api, "same", "variation", prompt=INSTRUCTION)

    assert replay.json()["id"] == first.json()["id"]
    assert changed.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert as_variation.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(edits.calls) == 1 and len(db.tables["generation_requests"]) == 1


OTHER_SOURCE_ID = "40000000-0000-0000-0000-000000000005"


def _uncertain(fake, brand_id, user, *, kind="edit", of=SOURCE_ID, prompt=INSTRUCTION,
               platform_preset="instagram_post"):
    """An Uncertain Outcome with these inputs; a Variation or Edit of `of`, or text-only for kind None."""
    fake.record_uncertain_outcome(
        {"id": UNCERTAIN_ID, "brand_id": brand_id, "prompt": prompt, "provider": "openai",
         "platform_preset": platform_preset, "logo_mode": "none",
         "based_on_generation_id": of if kind else None, "based_on_kind": kind},
        user,
    )


def test_an_edit_repeating_an_uncertain_outcome_needs_confirmation(api, db, sources, edits):
    _uncertain(db, BRAND_ID, OWNER)

    resp = _send(api, "repeat", "edit", prompt=INSTRUCTION)

    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert not db.tables.get("generation_requests") and edits.calls == []


@pytest.mark.parametrize("kind", ["variation", "edit"])
def test_the_same_instruction_on_another_image_needs_no_confirmation(api, db, sources, edits, kind):
    _source(db, BRAND_ID, OTHER_SOURCE_ID)
    prompt = VARIATION_INSTRUCTION if kind == "variation" else INSTRUCTION
    _uncertain(db, BRAND_ID, OWNER, kind=kind, prompt=prompt)

    resp = _send(api, "other-image", kind, based_on=OTHER_SOURCE_ID,
                 **({"prompt": INSTRUCTION} if kind == "edit" else {}))

    assert resp.status_code == 200, resp.text
    assert len(edits.calls) == 1


def test_an_edit_does_not_match_a_text_only_outcome_with_its_instruction(api, db, sources, edits):
    _uncertain(db, BRAND_ID, OWNER, kind=None)

    resp = _send(api, "edit", "edit", prompt=INSTRUCTION)

    assert resp.status_code == 200, resp.text


def test_a_variation_and_an_edit_sending_the_same_image_and_instruction_match(api, db, sources, edits):
    _uncertain(db, BRAND_ID, OWNER, kind="variation", prompt=VARIATION_INSTRUCTION)

    resp = _send(api, "same-request", "edit", prompt=VARIATION_INSTRUCTION)

    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "CONFIRMATION_REQUIRED"


def test_a_reuse_still_matches_a_text_only_outcome(api, db, sources, provider_calls):
    _uncertain(db, BRAND_ID, OWNER, kind=None, prompt="A sunrise")

    resp = _send(api, "reuse", "reuse", prompt="A sunrise")

    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "CONFIRMATION_REQUIRED"


# --- MCP --------------------------------------------------------------------


@pytest.fixture
def agent(transport, monkeypatch, edits):
    """An approved Agent Connection whose worker runs with faked providers."""
    client, fake = transport
    monkeypatch.setattr(settings, "MCP_GENERATION_WAIT_SECONDS", 0)
    fake.tables["provider_keys"] = [
        {"id": "k", "brand_id": B, "provider": "openai", "is_active": True, "vault_secret_id": "s"}
    ]
    fake.secrets["s"] = "sk-test"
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
    fake.tables["generations"] = []
    # Unwatermarked, so its original is its clean image and today's Brand needs no logo.
    _source(fake, B, clean_copy=False, platform_preset="facebook_post", width=1200, height=630)
    fake.tables["generations"].append(_generation(id=REUSE_ONLY_ID, brand_id=B, clean_image_available=False))
    return client, fake


def _agent(client, key, **args):
    return call(
        client, "generate_image", "generations:read,generations:write", brand_id=B, idempotency_key=key,
        **{"based_on_generation_id": SOURCE_ID, **args},
    ).json()["result"]["structuredContent"]


def _made(fake, key):
    request = next(r for r in fake.tables["generation_requests"] if r["idempotency_key"] == key)
    return next(g for g in fake.tables["generations"] if g["id"] == request["generation_id"])


def test_mcp_a_variation_copies_the_sources_inputs_but_not_its_prompt(agent, edits):
    client, fake = agent

    result = _agent(client, "variation", kind="variation")

    made = _made(fake, "variation")
    assert result["status"] == "succeeded", result
    assert (made["based_on_kind"], made["prompt"]) == ("variation", VARIATION_INSTRUCTION)
    assert (made["provider"], made["platform_preset"], made["logo_mode"]) == ("openai", "facebook_post", "none")
    [sent] = edits.calls
    assert sent["image_bytes"] == CLEAN and (sent["width"], sent["height"]) == (1200, 630)


def test_mcp_an_edit_sends_the_instruction_and_honours_overrides(agent, edits):
    client, fake = agent

    result = _agent(client, "edit", kind="edit", prompt=INSTRUCTION, platform_preset="instagram_post")

    made = _made(fake, "edit")
    assert result["status"] == "succeeded", result
    assert (made["based_on_kind"], made["prompt"], made["platform_preset"]) == ("edit", INSTRUCTION, "instagram_post")
    assert INSTRUCTION in edits.calls[0]["prompt"]


def test_mcp_an_edit_without_an_instruction_reserves_nothing(agent, edits):
    client, fake = agent

    error = _agent(client, "edit", kind="edit")

    assert error["code"] == "VALIDATION_ERROR"
    assert not fake.tables.get("generation_requests") and edits.calls == []


@pytest.mark.parametrize("kind", ["variation", "edit"])
def test_mcp_a_reuse_only_source_reserves_nothing_and_charges_no_allowance(agent, edits, kind):
    client, fake = agent

    error = _agent(client, "reuse-only", kind=kind, prompt=INSTRUCTION, based_on_generation_id=REUSE_ONLY_ID)

    assert error["code"] == "SOURCE_IMAGE_UNAVAILABLE"
    assert not fake.tables.get("generation_requests") and edits.calls == []


def test_mcp_options_say_which_kinds_each_provider_supports(agent):
    client, _ = agent

    options = call(client, "list_generation_options", "brands:read", brand_id=B).json()["result"]["structuredContent"]

    assert [(p["id"], p["based_on_kinds"]) for p in options["providers"]] == [
        ("openai", ["reuse", "variation", "edit"])]


def test_mcp_deleting_the_source_while_queued_cancels_and_refunds_before_dispatch(agent, edits, inline_generation_worker):
    client, fake = agent
    generation_queue.set_enqueue_listener(None)  # leave it queued

    queued = _agent(client, "edit", kind="edit", prompt=INSTRUCTION)
    fake.table("generations").delete().eq("id", SOURCE_ID).execute()
    asyncio.run(inline_generation_worker.run_until_idle())

    made = _made(fake, "edit")
    assert queued["status"] == "pending"
    assert (made["status"], made["error_code"], made["error_message"]) == (
        "failed", "CANCELLED_BEFORE_DISPATCH", "SOURCE_IMAGE_UNAVAILABLE")
    assert made.get("dispatched_at") is None and made["based_on_kind"] == "edit"
    assert fake.tables["generation_requests"][0]["refunded_at"] is not None
    assert edits.calls == []


def test_the_web_form_uses_the_same_note_limit():
    # frontend/lib/based-on.ts holds the same number.
    assert MAX_VARIATION_NOTE == 3865


REFUSED_NOTES = {"short": "ab", "blank": "   ", "long": "n" * (MAX_VARIATION_NOTE + 1)}


@pytest.mark.parametrize("note", REFUSED_NOTES.values(), ids=REFUSED_NOTES.keys())
def test_the_web_refuses_a_short_blank_or_long_variation_note(api, db, sources, edits, note):
    resp = _send(api, "web-note", "variation", prompt=note)

    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not db.tables.get("generation_requests") and edits.calls == []


@pytest.mark.parametrize("note", REFUSED_NOTES.values(), ids=REFUSED_NOTES.keys())
def test_mcp_refuses_the_same_variation_notes(agent, edits, note):
    client, fake = agent

    error = _agent(client, "mcp-note", kind="variation", prompt=note)

    assert error["code"] == "VALIDATION_ERROR"
    assert not fake.tables.get("generation_requests") and edits.calls == []


def test_mcp_a_variation_note_is_trimmed_and_may_use_the_whole_limit(agent, edits):
    client, fake = agent
    note = "n" * MAX_VARIATION_NOTE

    result = _agent(client, "long-note", kind="variation", prompt=f"  {note}  ")

    assert result["status"] == "succeeded", result
    assert _made(fake, "long-note")["prompt"] == f"{VARIATION_INSTRUCTION}\n\nNote: {note}"


def test_mcp_an_edit_repeating_an_uncertain_outcome_needs_confirmation(agent, edits):
    client, fake = agent
    _uncertain(fake, B, "mine", platform_preset="facebook_post")  # the inputs the Edit copies

    error = _agent(client, "repeat", kind="edit", prompt=INSTRUCTION)

    assert error["code"] == "CONFIRMATION_REQUIRED" and error["confirmation_url"]
    assert not fake.tables.get("generation_requests") and edits.calls == []


def test_mcp_a_variation_of_another_image_needs_no_confirmation(agent, edits):
    client, fake = agent
    _uncertain(fake, B, "mine", kind="variation", of=OTHER_SOURCE_ID, prompt=VARIATION_INSTRUCTION,
               platform_preset="facebook_post")

    result = _agent(client, "variation", kind="variation")

    assert result["status"] == "succeeded", result
    assert len(edits.calls) == 1
