"""Generation Requests: one idempotency record per intentional Generation (ADR 0004).

A request is keyed by (user, idempotency key) and holds a fingerprint of the
inputs, never the prompt. It outlives its Generation and that Generation's
Brand, so a replay can never recreate work. Final requests are kept for
``RETENTION_DAYS`` after they finish; unfinished ones are never purged.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

from app.config import settings
from app.core.supabase import get_service_client
from app.services.errors import ConflictError, ValidationError

RETENTION_DAYS = 30
MAX_KEY_LENGTH = 255

RESERVED = "reserved"
REPLAY = "replay"
CONFLICT = "conflict"
# Charge Confirmation outcomes (ADR 0005). None of them reserves anything.
CONFIRMATION_REQUIRED = "confirmation_required"
CONFIRMATION_DECLINED = "confirmation_declined"
CONFIRMATION_EXPIRED = "confirmation_expired"
# The Brand was deleted or changed hands after the caller's ownership check.
NOT_FOUND = "NOT_FOUND"
# The Based-On Generation is not a final Generation of the same Brand (ADR 0006).
BASED_ON_NOT_FOUND = "BASED_ON_NOT_FOUND"
# A Variation's or Edit's Based-On Generation has no clean image (ADR 0006).
SOURCE_IMAGE_UNAVAILABLE = "SOURCE_IMAGE_UNAVAILABLE"


@dataclass(frozen=True)
class Reservation:
    outcome: str
    request_id: str | None
    generation_id: str | None
    state: str | None
    confirmation_id: str | None = None


def _plain(value) -> str:
    return value.value if isinstance(value, Enum) else str(value)


def validate_key(key: str) -> str:
    if not key or len(key) > MAX_KEY_LENGTH or not key.isprintable():
        raise ValidationError(
            "VALIDATION_ERROR",
            f"Idempotency key must be 1 to {MAX_KEY_LENGTH} printable characters",
        )
    return key


def fingerprint(
    *, brand_id, prompt: str, provider, platform_preset, logo_mode,
    based_on_generation_id=None, kind=None,
) -> str:
    """SHA-256 of the canonical inputs that define one intentional Generation.

    The Based-On Generation and its kind are included only when present, so
    requests without one keep the fingerprints they always had.
    """
    inputs = {
        "brand_id": _plain(brand_id),
        "prompt": prompt,
        "provider": _plain(provider),
        "platform_preset": _plain(platform_preset),
        "logo_mode": _plain(logo_mode),
    }
    if based_on_generation_id is not None:
        inputs["based_on_generation_id"] = _plain(based_on_generation_id)
        inputs["kind"] = _plain(kind)
    canonical = json.dumps(
        inputs,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _within_window(row: dict) -> bool:
    finished_at = row.get("finished_at")
    if finished_at is None:
        return True
    if isinstance(finished_at, str):
        finished_at = datetime.fromisoformat(finished_at)
    return finished_at >= datetime.now(UTC) - timedelta(days=RETENTION_DAYS)


def find(user_id: str, key: str, fingerprint_: str) -> Reservation | None:
    """The live request for this key, as a replay or conflict; None if there is none.

    It replays when the fingerprint matches the recorded effective inputs or,
    for an MCP Reuse, any recorded arguments as sent: the reserving call's and
    those of the call that asked for the confirmation it used.
    """
    result = (
        get_service_client()
        .table("generation_requests")
        .select("id, fingerprint, argument_fingerprints, generation_id, state, finished_at")
        .eq("user_id", str(user_id))
        .eq("idempotency_key", key)
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None or not _within_window(result.data):
        return None
    row = result.data
    return Reservation(
        outcome=REPLAY if fingerprint_ in (row["fingerprint"], *(row.get("argument_fingerprints") or [])) else CONFLICT,
        request_id=row["id"],
        generation_id=row["generation_id"],
        state=row["state"],
    )


def reserve(
    user_id: str,
    key: str,
    fingerprint_: str,
    *,
    brand_id,
    prompt: str,
    provider: str,
    model: str,
    platform_preset: str,
    width: int,
    height: int,
    logo_mode: str,
    source: str,
    client_name: str | None,
    client_version: str | None,
    agent_connection_id: str | None = None,
    based_on_generation_id=None,
    based_on_kind: str | None = None,
    argument_fingerprint: str | None = None,
) -> Reservation:
    """Atomically reserve the key and create its pending Generation, or report the existing request."""
    rows = (
        get_service_client()
        .rpc(
            "reserve_generation_request",
            {
                "p_user_id": str(user_id),
                "p_idempotency_key": key,
                "p_fingerprint": fingerprint_,
                "p_brand_id": str(brand_id),
                "p_prompt": prompt,
                "p_provider": provider,
                "p_model": model,
                "p_platform_preset": platform_preset,
                "p_width": width,
                "p_height": height,
                "p_logo_mode": logo_mode,
                "p_source": source,
                "p_client_name": client_name,
                "p_client_version": client_version,
                "p_agent_connection_id": agent_connection_id,
                "p_based_on_generation_id": (
                    None if based_on_generation_id is None else str(based_on_generation_id)
                ),
                "p_based_on_kind": based_on_kind,
                "p_argument_fingerprint": argument_fingerprint,
            },
        )
        .execute()
        .data
    )
    row = rows[0]
    return reservation_from_row(row)


def reservation_from_row(row: dict) -> Reservation:
    return Reservation(
        outcome=row["outcome"],
        request_id=row.get("request_id"),
        generation_id=row.get("generation_id"),
        state=row.get("state"),
        confirmation_id=row.get("confirmation_id"),
    )


def confirmation_url(confirmation_id: str) -> str:
    return f"{settings.WEB_APP_URL.rstrip('/')}/account/confirmations/{confirmation_id}"


def raise_if_confirmation_needed(reservation: Reservation, key: str) -> None:
    """Raise when the Charge Confirmation gate stopped this request (ADR 0005).

    The key is returned with CONFIRMATION_REQUIRED because a REST caller that
    sent no Idempotency-Key needs the one Basar made up to resend after approval.
    """
    if reservation.outcome == CONFIRMATION_REQUIRED:
        raise ConflictError(
            "CONFIRMATION_REQUIRED",
            "This request may repeat a provider charge that Basar couldn't confirm. "
            "Ask the user to approve it in Basar, then send it again with the same "
            "idempotency key. The approval expires after 24 hours.",
            details={
                "confirmation_id": reservation.confirmation_id,
                "confirmation_url": confirmation_url(reservation.confirmation_id),
                "idempotency_key": key,
            },
        )
    if reservation.outcome == CONFIRMATION_DECLINED:
        raise ConflictError(
            "CONFIRMATION_DECLINED",
            "The user declined this paid attempt. Use a new idempotency key to ask again.",
            details={"confirmation_id": reservation.confirmation_id},
        )
    if reservation.outcome == CONFIRMATION_EXPIRED:
        raise ConflictError(
            "CONFIRMATION_EXPIRED",
            "The confirmation for this paid attempt expired. Use a new idempotency key to ask again.",
            details={"confirmation_id": reservation.confirmation_id},
        )


def raise_if_conflict(reservation: Reservation) -> None:
    if reservation.outcome == CONFLICT:
        raise ConflictError(
            "IDEMPOTENCY_CONFLICT",
            "This idempotency key was already used with different inputs. Use a new key for a new Generation.",
        )


def finish(request_id: str, state: str) -> None:
    """Mark a request final (``succeeded`` or ``failed``), starting its retention window."""
    get_service_client().table("generation_requests").update(
        {"state": state, "finished_at": datetime.now(UTC).isoformat()}
    ).eq("id", str(request_id)).execute()
