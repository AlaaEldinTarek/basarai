"""Web-only routes for Charge Confirmations (ADR 0005).

These take the web session (`get_current_user` rejects Agent Client tokens by
their authorized party), so an agent can never approve its own paid attempt.
"""

from uuid import UUID

from fastapi import APIRouter, Depends

from app.core.auth import User, get_current_user
from app.services import charge_confirmations

router = APIRouter(prefix="/me/charge-confirmations", tags=["account"])


@router.get("")
def pending(user: User = Depends(get_current_user)):
    return charge_confirmations.list_pending(user.id)


@router.get("/{confirmation_id}")
def detail(confirmation_id: UUID, user: User = Depends(get_current_user)):
    return charge_confirmations.get(user.id, str(confirmation_id))


@router.post("/{confirmation_id}/approve")
def approve(confirmation_id: UUID, user: User = Depends(get_current_user)):
    return charge_confirmations.decide(user.id, str(confirmation_id), approve=True)


@router.post("/{confirmation_id}/decline")
def decline(confirmation_id: UUID, user: User = Depends(get_current_user)):
    return charge_confirmations.decide(user.id, str(confirmation_id), approve=False)
