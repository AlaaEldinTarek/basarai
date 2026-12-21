"""Clerk OAuth verification and Basar's persistent disconnect boundary."""

import httpx
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.core.auth import resolve_profile
from app.core.supabase import get_service_client
from app.services.errors import Unavailable

SCOPES = ("brands:read", "generations:read", "generations:write")
API = "https://api.clerk.com/v1/oauth_applications"


async def verify(token: str):
    if not token or token.count(".") == 2:
        return None
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            response = await client.post(
                API + "/access_tokens/verify",
                headers={
                    "Authorization": "Bearer "
                    + settings.CLERK_SECRET_KEY.get_secret_value()
                },
                json={"access_token": token},
            )
            if response.status_code in (400, 401, 403, 404, 422):
                return None
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise Unavailable from exc
    if not isinstance(data, dict):
        raise Unavailable
    aud = data.get("aud")
    if isinstance(aud, str):
        aud = [aud]
    if (
        data.get("revoked") is not False
        or data.get("expired") is not False
        or not isinstance(aud, list)
        or settings.MCP_RESOURCE_URL not in aud
        or not isinstance(data.get("scopes"), list)
        or not all(
            isinstance(data.get(k), str) and data[k] for k in ("subject", "client_id")
        )
    ):
        return None
    return data


def touch(data: dict):
    resolve_profile(data["subject"])
    result = (
        get_service_client()
        .rpc(
            "touch_agent_connection",
            {
                "p_issuer": settings.CLERK_ISSUER.rstrip("/"),
                "p_user": data["subject"],
                "p_client": data["client_id"],
                "p_name": data.get("client_name") or data["client_id"],
                "p_scopes": [s for s in SCOPES if s in data["scopes"]],
            },
        )
        .execute()
    )
    return result.data[0] if result.data else None


def record_client_version(connection, info):
    # Handshake metadata is display-only. Authorization always uses Clerk's ID.
    if not isinstance(info, dict) or not isinstance(info.get("name"), str):
        return
    name = info["name"].strip()[:200]
    version = info.get("version")
    if not name or not name.isprintable():
        return
    get_service_client().table("agent_connections").update(
        {
            "client_version": version[:100]
            if isinstance(version, str) and version.isprintable()
            else None,
        }
    ).eq("id", connection["id"]).is_("revoked_at", "null").execute()


async def authenticate(token: str):
    data = await verify(token)
    if not data:
        return None
    try:
        return await run_in_threadpool(touch, data)
    except Exception as exc:
        raise Unavailable from exc
