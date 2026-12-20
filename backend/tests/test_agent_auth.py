from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.config import settings
from app.core.auth import User, get_current_user
from app.services import connections
from tests.fake_supabase import FakeSupabase, patch_everywhere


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
    assert client.get(url).json() == []
