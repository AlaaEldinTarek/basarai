"""Charge Confirmations the signed-in web user approves or declines (ADR 0005).

A confirmation is created by the reservation gate in the database when a
Generation Request may repeat an Uncertain Outcome's charge. Only the web
app's session can decide it; Agent Clients only receive its link.
"""

from datetime import UTC, datetime

from app.core.supabase import get_service_client
from app.services.errors import ConflictError, NotFoundError

_FIELDS = (
    "id,brand_id,agent_connection_id,state,pending_request,created_at,expires_at,decided_at"
)


def _not_found() -> NotFoundError:
    return NotFoundError("CONFIRMATION_NOT_FOUND", "Confirmation not found")


def _brand_names(brand_ids: set[str]) -> dict[str, str]:
    if not brand_ids:
        return {}
    rows = (
        get_service_client().table("brands").select("id,name").in_("id", sorted(brand_ids)).execute().data
    )
    return {row["id"]: row["name"] for row in rows or []}


def _view(row: dict, brand_names: dict[str, str]) -> dict:
    state = row["state"]
    expires_at = row["expires_at"]
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)
    if state in ("pending", "approved") and expires_at <= datetime.now(UTC):
        state = "expired"
    request = row.get("pending_request") if state == "pending" else None
    request = request or {}
    return {
        "id": row["id"],
        "state": state,
        "brand_id": row["brand_id"],
        "brand_name": brand_names.get(row["brand_id"]),
        "from_agent": row.get("agent_connection_id") is not None,
        "client_name": request.get("client_name"),
        "prompt": request.get("prompt"),
        "provider": request.get("provider"),
        "platform_preset": request.get("platform_preset"),
        "logo_mode": request.get("logo_mode"),
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "decided_at": row.get("decided_at"),
    }


def list_pending(user_id: str) -> list[dict]:
    """Requests waiting for the user's decision, newest first."""
    rows = (
        get_service_client()
        .table("charge_confirmations")
        .select(_FIELDS)
        .eq("user_id", str(user_id))
        .eq("state", "pending")
        .gt("expires_at", datetime.now(UTC).isoformat())
        .order("created_at", desc=True)
        .execute()
        .data
    ) or []
    names = _brand_names({row["brand_id"] for row in rows})
    return [_view(row, names) for row in rows]


def get(user_id: str, confirmation_id: str) -> dict:
    rows = (
        get_service_client()
        .table("charge_confirmations")
        .select(_FIELDS)
        .eq("id", str(confirmation_id))
        .eq("user_id", str(user_id))
        .execute()
        .data
    )
    if not rows or rows[0]["state"] == "cancelled":  # its Brand was deleted
        raise _not_found()
    row = rows[0]
    return _view(row, _brand_names({row["brand_id"]}))


def decide(user_id: str, confirmation_id: str, *, approve: bool) -> dict:
    """Approve or decline a pending confirmation. Deciding twice the same way is a no-op."""
    state = (
        get_service_client()
        .rpc(
            "decide_charge_confirmation",
            {"p_user": str(user_id), "p_confirmation": str(confirmation_id), "p_approve": approve},
        )
        .execute()
        .data
    )
    wanted = "approved" if approve else "declined"
    if state == "not_found":
        raise _not_found()
    if state == wanted or (approve and state == "consumed"):
        return {"id": str(confirmation_id), "state": state}
    raise ConflictError(
        f"CONFIRMATION_{state.upper()}",
        f"This confirmation is already {state} and can't be changed.",
    )
