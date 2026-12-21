import asyncio
import io
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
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
            "provider": "openai",
            "is_active": True,
            "vault_secret_id": "secret",
        }
    ]
    fake.secrets["secret"] = "fake"

    fake.tables["agent_connections"] = [
        {
            "id": "test",
            "user_id": "mine",
            "spending_approved": True,
            "scopes": ["generations:read", "generations:write"],
        }
    ]

    def reserve(**params):
        row = fake._reserve_generation_request(
            {
                "p_user_id": "mine",
                "p_brand_id": B,
                "p_source": "mcp",
                "p_idempotency_key": params["p_key"],
                "p_fingerprint": params["p_fingerprint"],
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
        if fault == "after_marker":
            raise SimulatedCrash()
        if fault == "delete_during_call":
            delete()
        buf = io.BytesIO()
        Image.new("RGB", (16, 16)).save(buf, format="PNG")
        return ProviderResult(buf.getvalue(), "provider-id")

    patch_everywhere(monkeypatch, "openai_generate", provider)

    def send():
        result = call(
            client,
            "generate_image",
            "generations:read,generations:write",
            brand_id=B,
            prompt="test the queue",
            provider="openai",
            platform_preset="instagram_post",
            idempotency_key="same",
        )
        return result.json()["result"]["structuredContent"]

    assert send()["status"] == "pending"
    assert send()["idempotency_replay"] and not calls
    assert wakes == [1]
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
        lambda *a: {"id": gid, "status": "processing"},
    )
    assert call(c, "generate_image", both, **inputs).json()["result"][
        "structuredContent"
    ]["idempotency_replay"]
    logs = [r.getMessage() for r in caplog.records if r.name == "app.agent_server"]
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
        assert r.json()["result"]["structuredContent"]["code"] == "NOT_FOUND", r.text
    assert not fake.signed_urls


def test_history(transport):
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
    result = run("get_generation", generation_id=identifier)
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
