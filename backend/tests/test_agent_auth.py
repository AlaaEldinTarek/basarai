from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.config import settings
from app.core.auth import User, get_current_admin_user, get_current_user
from app.services import connections
from tests.fake_supabase import FakeSupabase, patch_everywhere


def test_admin_metrics(client, monkeypatch):
    fake = FakeSupabase()
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    values = dict.fromkeys(
        [
            "total_accounts",
            "total_brands",
            "total_generations",
            "generations_pending",
            "generations_processing",
            "generations_succeeded",
            "generations_failed",
            "generations_openai",
            "generations_gemini",
            "generations_last_7d",
            "generations_last_30d",
            "brand_kits_complete",
            "active_provider_keys",
        ],
        0,
    )
    fake.tables["admin_stats"] = [
        values
        | {
            "source_mcp": 4,
            "active_connections": 2,
            "failed_agent_generations": 1,
            "uncertain_outcomes": 1,
        }
    ]
    assert client.get("/admin/stats").status_code == 401
    monkeypatch.setitem(
        client.app.dependency_overrides,
        get_current_admin_user,
        lambda: User(id="one", email="a@example.com"),
    )
    result = client.get("/admin/stats").json()
    assert (
        result["generations_by_source"]["mcp"] == 4
        and result["active_connections"] == 2
    )
    assert result["failed_agent_generations"] == result["uncertain_outcomes"] == 1


@pytest.mark.asyncio
async def test_verify_each_request(monkeypatch):
    url = "https://basar.example/mcp"
    monkeypatch.setattr(settings, "CLERK_SECRET_KEY", SecretStr("test"))
    monkeypatch.setattr(settings, "MCP_RESOURCE_URL", url)
    claims = {
        "subject": "user_one",
        "client_id": "app",
        "aud": [url],
        "scopes": ["brands:read"],
        "expired": False,
        "revoked": False,
    }
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    for change in [{}, {"aud": ["different"]}, {"expired": True}, {"revoked": True}]:
        post.return_value = httpx.Response(
            200,
            json=claims | change,
            request=httpx.Request("POST", "https://example.test"),
        )
        assert bool(await connections.verify("opaque")) == (not change)
    assert post.await_count == 4
    post.side_effect = httpx.ConnectError("offline")
    with pytest.raises(connections.Unavailable):
        await connections.verify("opaque")


def test_account_scoping(client, monkeypatch):
    fake = FakeSupabase()
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    rows = [
        {
            "user_id": owner,
            "id": str(uuid4()),
            "issuer": settings.CLERK_ISSUER.rstrip("/"),
            "last_used_at": "2026-01-01",
        }
        for owner in ("one", "two")
    ]
    fake.tables["agent_connections"] = rows
    monkeypatch.setitem(
        client.app.dependency_overrides,
        get_current_user,
        lambda: User(id="one", email="a@example.com"),
    )
    url = "/me/agent-connections"
    assert [x["id"] for x in client.get(url).json()] == [rows[0]["id"]]
    assert client.delete(url + "/" + rows[1]["id"]).status_code == 404
    assert client.delete(url + "/" + rows[0]["id"]).status_code == 200
    [blocked] = client.get(url).json()
    assert blocked["id"] == rows[0]["id"] and blocked["revoked_at"]
    assert not blocked["spending_approved"]
    assert client.delete(url + "/" + rows[0]["id"]).json()["error"]["code"] == "CONNECTION_NOT_FOUND"
