from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import agent_server
from app.config import settings
from app.main import lifespan
from app.services import connections
from tests.fake_supabase import FIXED_TIMESTAMP, FakeSupabase, patch_everywhere

URL = "http://localhost:3000/mcp"
B = str(uuid4())


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(settings, "MCP_GENERATION_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_RESOURCE_URL", URL)
    monkeypatch.setattr(
        agent_server.agent_jobs,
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


def test_default_off(client):
    assert client.post("/mcp").status_code == 404
    assert client.get("/.well-known/oauth-protected-resource").status_code == 404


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
    monkeypatch.setattr(agent_server.agent_jobs, "reserve", lambda *a: (gid, True))
    monkeypatch.setattr(
        agent_server.agent_jobs, "poll", lambda *a: {"id": gid, "status": "processing"}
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
        agent_server.agent_jobs,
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
    assert all(ttl == 86400 for _, _, ttl in fake.signed_urls)
