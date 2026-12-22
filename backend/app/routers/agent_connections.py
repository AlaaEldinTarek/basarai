"""Web controls for the current user's Agent Connections."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends

from app.config import settings
from app.core.auth import User, get_current_user
from app.core.supabase import get_service_client
from app.services.errors import ForbiddenError, NotFoundError

router = APIRouter(prefix="/me/agent-connections")


@router.get("")
def connected(user: User = Depends(get_current_user)):
    return (
        get_service_client()
        .table("agent_connections")
        .select(
            "id,client_name,client_id,scopes,first_used_at,last_used_at,spending_approved,revoked_at"
        )
        .eq("issuer", settings.CLERK_ISSUER.rstrip("/"))
        .eq("user_id", user.id)
        .order("last_used_at", desc=True)
        .execute()
        .data
    )


@router.put("/{connection_id}/spending")
def spending(
    connection_id: UUID, enabled: bool, user: User = Depends(get_current_user)
):
    query = (
        get_service_client()
        .table("agent_connections")
        .update({"spending_approved": enabled})
        .eq("id", str(connection_id))
        .eq("issuer", settings.CLERK_ISSUER.rstrip("/"))
        .eq("user_id", user.id)
        .is_("revoked_at", "null")
    )
    if enabled:
        if not settings.MCP_GENERATION_ENABLED:
            raise ForbiddenError("SPENDING_DISABLED", "Agent spending disabled")
        query = query.contains("scopes", ["generations:read", "generations:write"])
    if not query.execute().data:
        raise NotFoundError("CONNECTION_NOT_FOUND", "Eligible connection not found")
    return {"spending_approved": enabled}


@router.delete("/{connection_id}")
def disconnect(connection_id: UUID, user: User = Depends(get_current_user)):
    # This endpoint only has a web session. It must never send that session
    # to Clerk's OAuth grant revocation endpoint or persist an agent token.
    rows = (
        get_service_client()
        .table("agent_connections")
        .update(
            {"revoked_at": datetime.now(UTC).isoformat(), "spending_approved": False}
        )
        .eq("id", str(connection_id))
        .eq("issuer", settings.CLERK_ISSUER.rstrip("/"))
        .eq("user_id", user.id)
        .is_("revoked_at", "null")
        .execute()
        .data
    )
    if not rows:
        raise NotFoundError("CONNECTION_NOT_FOUND", "Connection not found")
    return {"disconnected": True}
