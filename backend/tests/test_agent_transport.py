import asyncio
import io
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

from app import agent_server
from app.config import settings
from app.main import lifespan
from app.services import connections
from app.services.providers.base import ProviderResult
from tests.fake_supabase import (
    FIXED_TIMESTAMP,
    FakeSupabase,
    SimulatedCrash,
    patch_everywhere,
)

URL = "http://localhost:3000/mcp"
B = str(uuid4())


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(settings, "MCP_GENERATION_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_RESOURCE_URL", URL)
    monkeypatch.setattr(
        agent_server.agent_generations,
        "allowance",
        lambda user: {"retry_after_seconds": 0, "running": 0},
    )
    fake = FakeSupabase()
    fake.tables["brands"] = [
        {
            "id": B if owner == "mine" and enabled else str(uuid4()),
            "owner_user_id": owner,
            "name": "Basar",
            "agent_access_enabled": enabled,
            "created_at": FIXED_TIMESTAMP,
            "updated_at": FIXED_TIMESTAMP,
        }
        for owner, enabled in [("mine", True), ("mine", False), ("other", True)]
    ]
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)

    async def verify(token):
        if token == "outage":
            raise connections.Unavailable
        if token == "bad":
            return None
        return {"subject": "mine", "client_id": "test", "scopes": token.split(",")}

    monkeypatch.setattr(connections, "verify", verify)
    monkeypatch.setattr(
        connections,
        "touch",
        lambda data: (
            None
            if data["scopes"] == ["revoked"]
            else {"id": "test", "user_id": data["subject"], "scopes": data["scopes"]}
        ),
    )
    app = FastAPI(lifespan=lifespan)
    agent_server.install(app)
    with TestClient(app, base_url="http://localhost:3000") as client:
        yield client, fake


def call(client, name="list_brands", scope="brands:read", **args):
    headers = {"Accept": "application/json, text/event-stream"}
    if scope:
        headers["Authorization"] = "Bearer " + scope
    return client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
    )


@pytest.mark.asyncio
async def test_official_sdk_in_process(transport):
    app = FastAPI()
    agent_server.install(app)
    async with (
        app.state.mcp.session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": "Bearer brands:read,generations:read"},
        ) as http,
        streamable_http_client(URL, http_client=http) as (read, write, _),
        ClientSession(read, write) as sdk,
    ):
        await sdk.initialize()
        assert {t.name for t in (await sdk.list_tools()).tools} == set(
            agent_server.PERMISSIONS
        )
        response = await sdk.call_tool("list_brands", {})
        assert response.structuredContent["brands"][0]["id"] == B


def test_default_off(client):
    assert client.post("/mcp").status_code == 404
    assert client.get("/.well-known/oauth-protected-resource").status_code == 404


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "after_marker",
        "withdraw",
        "missing_key",
        "access_off",
        "logo_removed",
        "limited",
        "openai_rate_limit",
        "gemini_rate_limit",
        "infra",
        "upload_retry",
        "delete_during_call",
        "delete_during_upload",
    ],
)
def test_agent_worker_replay(transport, monkeypatch, fault, inline_generation_worker):
    worker = inline_generation_worker
    from app.services import generation_queue

    wakes = []

    async def wake():
        wakes.append(1)

    generation_queue.set_enqueue_listener(wake)
    approved = True
    client, fake = transport
    provider_name = "gemini" if fault == "gemini_rate_limit" else "openai"
    monkeypatch.setattr(settings, "MCP_GENERATION_WAIT_SECONDS", 0)
    monkeypatch.setattr(
        connections,
        "touch",
        lambda data: {
            "id": "test",
            "user_id": "mine",
            "scopes": data["scopes"],
            "spending_approved": approved,
        },
    )
    fake.tables["provider_keys"] = [
        {
            "id": "k",
            "brand_id": B,
            "provider": provider_name,
            "is_active": True,
            "vault_secret_id": "secret",
        }
    ]
    fake.secrets["secret"] = "fake"
    if fault == "logo_removed":
        fake.tables["brands"][0]["logo_path"] = "logo.png"

    fake.tables["agent_connections"] = [
        {
            "id": "test",
            "user_id": "mine",
            "spending_approved": True,
            "scopes": ["generations:read", "generations:write"],
            "client_name": "Registered client",
            "client_version": "2.0",
        }
    ]

    def reserve(**params):
        connection = next(
            c
            for c in fake.tables["agent_connections"]
            if c["id"] == params["p_connection"]
        )
        if fault == "limited":
            return {"outcome": "RATE_LIMITED", "retry_after_seconds": 42}
        row = fake._reserve_generation_request(
            {
                "p_user_id": "mine",
                "p_brand_id": B,
                "p_source": "mcp",
                "p_client_name": connection["client_name"],
                "p_client_version": connection["client_version"],
                "p_idempotency_key": params["p_key"],
                "p_fingerprint": params["p_fingerprint"],
                "p_agent_connection_id": params["p_connection"],
                **{"p_" + k: v for k, v in params["p_input"].items()},
            }
        )[0]
        fake.tables["generation_requests"][0]["agent_connection_id"] = "test"
        return row

    monkeypatch.setattr(fake, "_rpc_reserve_agent_generation", reserve, raising=False)

    def delete(*args):
        fake.table("brands").delete().eq("id", B).execute()

    def fail_once(*args):
        fake.before_upload.clear()
        raise RuntimeError("interrupted upload")

    if fault == "delete_during_upload":
        fake.before_upload.append(delete)
    if fault == "upload_retry":
        fake.before_upload.append(fail_once)
    calls = []

    async def provider(**kwargs):
        calls.append(1)
        if fault == "openai_rate_limit":
            response = httpx.Response(429, request=httpx.Request("POST", "https://provider.example"))
            response.raise_for_status()
        if fault == "after_marker":
            raise SimulatedCrash()
        if fault == "delete_during_call":
            delete()
        buf = io.BytesIO()
        Image.new("RGB", (16, 16)).save(buf, format="PNG")
        return ProviderResult(buf.getvalue(), "provider-id")

    patch_everywhere(monkeypatch, "openai_generate", provider)

    def gemini(**_kwargs):
        calls.append(1)
        response = httpx.Response(429, request=httpx.Request("POST", "https://provider.example"))
        raise genai_errors.ClientError(
            429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "private quota details"}},
            response,
        )

    if fault == "gemini_rate_limit":
        patch_everywhere(monkeypatch, "gemini_generate", gemini)

    def send(prompt="test the queue"):
        result = call(
            client,
            "generate_image",
            "generations:read,generations:write",
            brand_id=B,
            prompt=prompt,
            logo_mode="watermark" if fault == "logo_removed" else "none",
            provider=provider_name,
            platform_preset="instagram_post",
            idempotency_key="same",
        )
        return result.json()["result"]["structuredContent"]

    if fault == "limited":
        error = send()
        assert error["code"] == "RATE_LIMITED" and error["retryable"]
        assert error["retry_after_seconds"] == 42
        assert not wakes and not asyncio.run(worker.run_once()) and not calls
        return
    assert send()["status"] == "pending"
    [generation] = fake.tables["generations"]
    assert (
        generation["source"],
        generation["client_name"],
        generation["client_version"],
    ) == ("mcp", "Registered client", "2.0")
    assert send("changed prompt")["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(fake.tables["generation_requests"]) == 1
    assert send()["idempotency_replay"] and not calls
    assert wakes == [1]
    if fault in ("openai_rate_limit", "gemini_rate_limit"):
        assert asyncio.run(worker.run_once())
        expected = "PROVIDER_RATE_LIMITED" if fault == "gemini_rate_limit" else "PROVIDER_OUTCOME_UNKNOWN"
        result = send()
        assert result["code"] == expected and result["generation_id"] == generation["id"]
        assert result["idempotency_replay"] and not result["retryable"]
        assert "Agent Allowance" in result["message"] and "private quota details" not in result["message"]
        assert bool(result.get("requires_user_confirmation")) == (fault == "openai_rate_limit")
        assert generation["provider_rate_limited"]
        if fault == "openai_rate_limit":
            generation["error_message"] = "Reworded provider-limit message; you may have been charged."
        missing_preview = call(
            client, "get_generation", "generations:read",
            brand_id=B, generation_id=generation["id"],
        ).json()["result"]
        text_content = " ".join(item["text"] for item in missing_preview["content"] if item["type"] == "text")
        assert expected in text_content and generation["id"] in text_content
        assert generation["dispatched_at"]
        assert not asyncio.run(worker.run_once()) and len(calls) == 1
        assert not fake.tables["generation_requests"][0].get("refunded_at")
        return
    if fault in ("access_off", "logo_removed"):
        brand = fake.tables["brands"][0]
        if fault == "access_off":
            brand["agent_access_enabled"] = False
        else:
            brand["logo_path"] = None
        asyncio.run(worker.run_once())
        assert generation["error_code"] == "CANCELLED_BEFORE_DISPATCH"
        assert not generation.get("dispatched_at")
        assert fake.tables["generation_requests"][0]["refunded_at"]
        assert send()["code"] == (
            "NOT_FOUND" if fault == "access_off" else "CANCELLED_BEFORE_DISPATCH"
        )
        assert not asyncio.run(worker.run_once()) and not calls
        return
    if fault == "infra":
        # A transient error during the rechecks neither cancels nor refunds.
        dispatch = fake._rpc_mark_generation_dispatched

        def unavailable(**params):
            monkeypatch.setattr(fake, "_rpc_mark_generation_dispatched", dispatch)
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(fake, "_rpc_mark_generation_dispatched", unavailable)
        with pytest.raises(RuntimeError):
            asyncio.run(worker.run_once())
        assert not generation.get("error_code") and not generation.get("dispatched_at")
        assert not fake.tables["generation_requests"][0].get("refunded_at")
        assert send()["status"] in ("pending", "processing") and not calls
        generation["locked_until"] = "2000-01-01T00:00:00+00:00"
        asyncio.run(worker.sweep())
        assert generation["status"] == "pending"
        asyncio.run(worker.run_once())
        assert send()["status"] == "succeeded"
        assert not fake.tables["generation_requests"][0].get("refunded_at")
        assert not asyncio.run(worker.run_once()) and len(calls) == 1
        return
    if fault == "missing_key":
        fake.tables["provider_keys"].clear()
        asyncio.run(worker.run_once())
        assert send()["message"] == "NO_ACTIVE_KEY"
        assert fake.tables["generation_requests"][0]["refunded_at"] and not calls
        return
    if fault == "withdraw":
        approved = False
        fake.tables["agent_connections"][0]["spending_approved"] = False
        asyncio.run(worker.run_once())
        result = send()
        assert result["code"] == "CANCELLED_BEFORE_DISPATCH"
        assert result["message"] == "Agent permission withdrawn"
        assert result["idempotency_replay"] and not calls
        return
    if fault == "after_marker":
        with pytest.raises(SimulatedCrash):
            asyncio.run(worker.run_once())
        fake.tables["generations"][0]["locked_until"] = "2000-01-01T00:00:00+00:00"
        asyncio.run(worker.sweep())
        assert send()["requires_user_confirmation"]
    else:
        asyncio.run(worker.run_once())
        if fault.startswith("delete"):
            assert send()["code"] == "NOT_FOUND"
            assert not fake.bucket("brand-generations")
        else:
            assert send()["status"] == "succeeded"
    assert not asyncio.run(worker.run_once())
    assert len(calls) == 1


def test_paid_auth_and_poll(transport, monkeypatch, caplog):
    caplog.set_level("INFO", logger="app.agent_server")
    c, _ = transport
    inputs = {
        "brand_id": B,
        "prompt": "Coffee",
        "idempotency_key": "intent",
        "provider": "gemini",
        "platform_preset": "instagram_post",
    }
    assert call(c, "generate_image", "generations:write", **inputs).status_code == 403
    both = "generations:read,generations:write"
    assert (
        call(c, "generate_image", both, **inputs).json()["result"]["structuredContent"][
            "code"
        ]
        == "SPENDING_NOT_APPROVED"
    )
    monkeypatch.setattr(settings, "MCP_GENERATION_WAIT_SECONDS", 0)
    gid = str(uuid4())
    monkeypatch.setattr(
        agent_server.agent_generations, "reserve", lambda *a: (gid, True)
    )
    monkeypatch.setattr(
        agent_server.agent_generations,
        "poll",
        lambda *a: {
            "id": gid,
            "status": "processing",
            "image_url": "https://storage.example/signed?token=private-link",
        },
    )
    assert call(c, "generate_image", both, **inputs).json()["result"][
        "structuredContent"
    ]["idempotency_replay"]
    logs = [r.getMessage() for r in caplog.records if r.name == "app.agent_server"]
    entry = json.loads(logs[-1])
    assert set(entry) == {
        "event",
        "request_id",
        "connection_id",
        "user_id",
        "client_name",
        "tool",
        "brand_id",
        "generation_id",
        "source",
        "idempotency_replay",
        "outcome",
        "latency_ms",
    }
    assert entry["request_id"] and entry["latency_ms"] >= 0
    assert (
        entry["connection_id"],
        entry["user_id"],
        entry["brand_id"],
        entry["generation_id"],
    ) == ("test", "mine", B, gid)
    assert (entry["source"], entry["tool"], entry["outcome"]) == (
        "mcp",
        "generate_image",
        "processing",
    )
    assert entry["idempotency_replay"] is True
    assert all(
        value not in caplog.text
        for value in (both, "private-link", "storage.example", "Bearer ")
    )
    assert (
        "idempotency_replay" in logs[-1]
        and "Coffee" not in str(logs)
        and "intent" not in str(logs)
    )
    monkeypatch.setattr(
        agent_server.agent_generations,
        "poll",
        lambda *a: {
            "id": gid,
            "status": "failed",
            "error_code": "PROVIDER_OUTCOME_UNKNOWN",
        },
    )
    assert call(c, "get_generation", both, brand_id=B, generation_id=gid).json()[
        "result"
    ]["structuredContent"]["requires_user_confirmation"]


def test_auth_and_brands(transport):
    c, _ = transport
    assert c.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == URL
    for token in ("", "bad", "revoked"):
        resp = call(c, scope=token)
        assert (
            resp.status_code == 401
            and "resource_metadata" in resp.headers["www-authenticate"]
        )
    assert call(c, scope="outage").status_code == 503
    r = call(c, scope="generations:read")
    assert r.status_code == 403 and "brands:read" in r.headers["www-authenticate"]
    r = call(c)
    assert r.status_code == 200, r.text
    assert [b["id"] for b in r.json()["result"]["structuredContent"]["brands"]] == [
        B
    ], r.text


def test_options_and_kit(transport):
    c, fake = transport
    result = call(c, "get_brand", brand_id=B).json()["result"]
    assert result["structuredContent"]["kit"]["brand_id"] == B
    assert (
        call(c, "list_generation_options", brand_id=B).json()["result"][
            "structuredContent"
        ]["providers"]
        == []
    )
    fake.tables["provider_keys"] = [
        {
            "brand_id": B,
            "is_active": True,
            "provider": "gemini",
            "vault_secret_id": "do-not-include",
        }
    ]
    r = call(c, "list_generation_options", brand_id=B)
    assert "do-not-include" not in r.text
    data = r.json()["result"]["structuredContent"]
    assert data["providers"][0]["id"] == "gemini"
    assert {m["id"] for m in data["logo_modes"] if m["available"]} == {"none", "prompt"}
    assert len(data["platform_presets"]) == 13


@pytest.mark.parametrize(
    "tool",
    ["get_brand", "list_generation_options", "list_generations", "get_generation"],
)
def test_hidden(transport, tool):
    c, fake = transport
    history = tool in ("list_generations", "get_generation")
    extra = {"generation_id": str(uuid4())} if tool == "get_generation" else {}
    assert (
        call(
            c,
            tool,
            "brands:read" if history else "generations:read",
            brand_id=B,
            **extra,
        ).status_code
        == 403
    )
    for brand in [str(uuid4()), *(b["id"] for b in fake.tables["brands"][1:])]:
        r = call(
            c,
            tool,
            "generations:read" if history else "brands:read",
            brand_id=brand,
            **extra,
        )
        result = r.json()["result"]
        assert result["structuredContent"]["code"] == "NOT_FOUND", r.text
        assert result["content"][0]["text"] == "Not found"
        assert len(result["content"]) == 2
    assert not fake.signed_urls


def test_history(transport, monkeypatch):
    c, fake = transport
    rows = []
    for i in range(25):
        identifier = str(uuid4())
        stem = f"brands/{B}/generations/{identifier}"
        rows.append(
            {
                "brand_id": B,
                "id": identifier,
                "image_path": stem + ".png",
                "preview_path": stem + ".preview.jpg",
                "status": "succeeded",
                "created_at": FIXED_TIMESTAMP,
                "completed_at": FIXED_TIMESTAMP,
                "provider": "gemini",
                "platform_preset": "instagram_post",
                "model": "test",
                "prompt": "test",
                "logo_mode": "none",
                "width": 1080,
                "height": 1080,
            }
        )
        fake.bucket("brand-generations").update(
            {stem + ".png": b"original", stem + ".preview.jpg": b"jpeg"}
        )
    fake.tables["generations"] = rows

    def run(name="list_generations", **args):
        return call(c, name, "generations:read", brand_id=B, **args).json()["result"]

    page = run(provider="gemini")
    assert (
        len(page["content"]) == 1 and len(page["structuredContent"]["items"]) == 24
    ), page
    assert "preview_url" not in page["structuredContent"]["items"][0]
    assert (
        len(
            run(cursor=page["structuredContent"]["next_cursor"])["structuredContent"][
                "items"
            ]
        )
        == 1
    )
    assert (
        len([x for x in run(include_preview=True)["content"] if x["type"] == "image"])
        == 4
    )
    # Simulate the storage boundary, including rejection at the expiry instant.
    clock = 0
    expires = {}
    bucket_type = type(fake.storage.from_("brand-generations"))
    sign = bucket_type._signed_url

    def timed_sign(bucket, path, expires_in):
        url = sign(bucket, path, expires_in) + f"&issued={clock}"
        expires[url] = clock + expires_in
        return url

    monkeypatch.setattr(bucket_type, "_signed_url", timed_sign)
    result = run("get_generation", generation_id=identifier)
    first = result["structuredContent"]["image_url"]
    clock += 86399
    assert clock < expires[first]
    clock += 1
    assert clock >= expires[first]
    fresh = run("get_generation", generation_id=identifier)["structuredContent"][
        "image_url"
    ]
    assert fresh != first and expires[fresh] == clock + 86400
    assert result["content"][-1]["type"] == "image", result
    rows[-1]["preview_path"] = None
    image = io.BytesIO()
    Image.new("RGB", (20, 20)).save(image, format="PNG")
    bucket = fake.bucket("brand-generations")
    bucket[stem + ".png"] = image.getvalue()
    del bucket[stem + ".preview.jpg"]
    assert (
        run("get_generation", generation_id=identifier)["content"][-1]["type"]
        == "image"
    )
    assert rows[-1]["preview_path"] in bucket
    assert fake.signed_urls and all(ttl == 86400 for _, _, ttl in fake.signed_urls)


def test_unexpected_error_correlates_without_leaking(transport, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise TypeError("private contents")

    monkeypatch.setattr(agent_server.brands, "list_brands", fail)
    response = call(transport[0]).json()["result"]["structuredContent"]
    assert response["code"] == "INTERNAL_ERROR"
    assert response["request_id"] in caplog.text
    assert "private contents" not in caplog.text + str(response)


@pytest.mark.parametrize("active", [True, False])
def test_options_follow_rest_validation(transport, monkeypatch, active):
    from app.services import generations
    from app.services.errors import ValidationError

    client, fake = transport
    monkeypatch.setattr(
        connections,
        "touch",
        lambda d: {
            "id": "test",
            "user_id": "mine",
            "scopes": d["scopes"],
            "spending_approved": True,
        },
    )
    fake.tables["provider_keys"] = [
        {
            "brand_id": B,
            "is_active": active,
            "provider": "openai",
            "vault_secret_id": "key",
        }
    ]
    data = call(
        client,
        "list_generation_options",
        "brands:read,generations:read,generations:write",
        brand_id=B,
    ).json()["result"]["structuredContent"]
    for has_logo in (False, True):
        brand = fake.tables["brands"][0]
        brand["logo_path"] = "logo.png" if has_logo else None
        options = call(
            client,
            "list_generation_options",
            "brands:read,generations:read,generations:write",
            brand_id=B,
        ).json()["result"]["structuredContent"]
        assert options["can_generate"] == active
        for mode in options["logo_modes"]:
            try:
                generations.validate_generation_request(
                    brand,
                    provider="openai",
                    platform_preset="instagram_post",
                    logo_mode=mode["id"],
                )
            except ValidationError as error:
                if error.code == "LOGO_REQUIRED":
                    assert not mode["available"] and mode["reason"] == error.code
                else:
                    assert error.code in options["blocking_reasons"]
            else:
                assert (
                    mode["available"]
                    and mode["reason"] is None
                    and options["can_generate"]
                )
    try:
        generations.validate_generation_request(
            fake.tables["brands"][0],
            provider="openai",
            platform_preset="instagram_post",
            logo_mode="none",
        )
    except ValidationError as exc:
        assert exc.code in data["blocking_reasons"]
        assert not data["can_generate"] and not active
    else:
        assert data["can_generate"] and active
