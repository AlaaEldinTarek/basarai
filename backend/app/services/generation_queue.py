"""The durable Generation queue in PostgreSQL (ADR 0002).

Thin wrappers over the queue functions in
``supabase/migrations/00020_generation_queue.sql``, plus the in-process hook
that tells the local worker new work is waiting and the wait the web endpoint
uses for a job's outcome.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.core.supabase import get_service_client

TERMINAL_STATUSES = ("succeeded", "failed")
POLL_SECONDS = 0.5

_enqueue_listener: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True)
class ClaimedGeneration:
    """A claimed Generation and the lease the worker holds on it."""

    id: str
    lease_id: str
    brand_id: str
    source: str
    attempt_count: int
    row: dict


def _rpc(name: str, params: dict):
    return get_service_client().rpc(name, params).execute().data


def claim(
    worker_id: str,
    *,
    lease_seconds: int,
    concurrency: int,
    web_reserved_slots: int,
    agent_max_wait_seconds: int,
) -> ClaimedGeneration | None:
    rows = _rpc(
        "claim_generation",
        {
            "p_worker_id": worker_id,
            "p_lease_seconds": lease_seconds,
            "p_concurrency": concurrency,
            "p_web_reserved_slots": web_reserved_slots,
            "p_agent_max_wait_seconds": agent_max_wait_seconds,
        },
    )
    if not rows:
        return None
    row = rows[0]
    return ClaimedGeneration(
        id=str(row["id"]),
        lease_id=str(row["lease_id"]),
        brand_id=str(row["brand_id"]),
        source=row.get("source") or "unknown",
        attempt_count=row.get("attempt_count") or 1,
        row=row,
    )


def heartbeat(job: ClaimedGeneration, lease_seconds: int) -> bool:
    return bool(
        _rpc(
            "heartbeat_generation",
            {"p_generation_id": job.id, "p_lease_id": job.lease_id, "p_lease_seconds": lease_seconds},
        )
    )


def mark_dispatched(job: ClaimedGeneration, active_key: dict) -> bool:
    """Allow dispatch only for this live claim and prepared key version."""
    return bool(
        _rpc(
            "mark_generation_dispatched",
            {
                "p_generation_id": job.id,
                "p_lease_id": job.lease_id,
                "p_key_id": active_key["id"],
                "p_vault_secret_id": active_key["vault_secret_id"],
            },
        )
    )


def complete(
    job: ClaimedGeneration, *, image_path: str, preview_path: str | None, provider_request_id: str | None,
    clean_image_path: str | None = None, clean_image_available: bool = False,
) -> bool:
    """Succeed the job; False if the lease was lost or the Generation is gone.

    clean_image_available says whether Variation and Edit may use the image:
    the private clean copy when clean_image_path is set, else the original.
    """
    return bool(
        _rpc(
            "complete_generation",
            {
                "p_generation_id": job.id,
                "p_lease_id": job.lease_id,
                "p_image_path": image_path,
                "p_preview_path": preview_path,
                "p_provider_request_id": provider_request_id,
                "p_clean_image_path": clean_image_path,
                "p_clean_image_available": clean_image_available,
            },
        )
    )


def fail(
    job: ClaimedGeneration, code: str, message: str, request_id: str | None = None,
    *, provider_rate_limited: bool = False,
) -> bool:
    return bool(
        _rpc(
            "fail_generation",
            {
                "p_generation_id": job.id,
                "p_lease_id": job.lease_id,
                "p_error_code": code,
                "p_error_message": message,
                "p_provider_request_id": request_id,
                "p_provider_rate_limited": provider_rate_limited,
            },
        )
    )


def recover_expired() -> list[dict]:
    return _rpc("recover_expired_generations", {}) or []


def cancel_brand(brand_id) -> int:
    """Cancel a Brand's work that has not been dispatched; returns how many."""
    return int(_rpc("cancel_brand_generations", {"p_brand_id": str(brand_id)}) or 0)


def close_orphaned_requests() -> int:
    return int(_rpc("close_orphaned_generation_requests", {}) or 0)


def due_cleanup(limit: int = 100) -> list[dict]:
    """Cleanup entries whose files are due for removal: new ones, and those removed once long enough ago."""
    return _rpc("due_generation_cleanup", {"p_limit": limit}) or []


def record_cleanup(generation_id) -> None:
    """Record that a cleanup entry's files were removed; the second removal clears it."""
    _rpc("record_generation_cleanup", {"p_generation_id": str(generation_id)})


def purge_requests() -> int:
    return int(_rpc("purge_generation_requests", {}) or 0)


def purge_charge_confirmations() -> int:
    """Expire undecided Charge Confirmations and purge those past 30 days."""
    return int(_rpc("purge_charge_confirmations", {}) or 0)


# --- in-process signalling -------------------------------------------------


def set_enqueue_listener(listener: Callable[[], Awaitable[None]] | None) -> None:
    global _enqueue_listener
    _enqueue_listener = listener


async def notify_enqueued() -> None:
    """Tell the local worker that work is waiting (other containers poll)."""
    if _enqueue_listener is not None:
        await _enqueue_listener()


def fetch_generation(generation_id) -> dict | None:
    result = (
        get_service_client()
        .table("generations")
        .select("*")
        .eq("id", str(generation_id))
        .maybe_single()
        .execute()
    )
    return None if result is None else result.data


async def wait_for_outcome(generation_id, timeout: float) -> dict | None:
    """The Generation once it is final, or None if it no longer exists.

    Raises TimeoutError if it is still queued or running after ``timeout``.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        row = await asyncio.to_thread(fetch_generation, generation_id)
        if row is None or row["status"] in TERMINAL_STATUSES:
            return row
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError
        await asyncio.sleep(min(POLL_SECONDS, remaining))
