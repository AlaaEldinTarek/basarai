"""Reserve agent work in the shared durable queue. Provider calls belong to the worker."""

import asyncio
from time import monotonic

from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.core.supabase import get_service_client
from app.models.generation import GenerateRequest
from app.services import brands, generation_queue, generations
from app.services import generation_requests as requests
from app.services.errors import (
    NotFoundError,
    RateLimited,
    ValidationError,
    brand_not_found,
)


def limits():
    return {
        "p_running": settings.AGENT_MAX_CONCURRENT_GENERATIONS,
        "p_hour": settings.AGENT_MAX_GENERATIONS_PER_HOUR,
        "p_day": settings.AGENT_MAX_GENERATIONS_PER_DAY,
    }


def allowance(user):
    return (
        get_service_client()
        .rpc("agent_allowance", {"p_user": user, **limits()})
        .execute()
        .data
    )


def blockers(connection):
    reasons = []
    if not settings.MCP_GENERATION_ENABLED:
        reasons.append("GENERATION_DISABLED")
    if not {"generations:write", "generations:read"}.issubset(connection["scopes"]):
        reasons.append("INSUFFICIENT_SCOPE")
    if not connection.get("spending_approved"):
        reasons.append("SPENDING_NOT_APPROVED")
    return reasons


def reserve(conn, brand_id, key, body):
    user = conn["user_id"]
    owned = brands.get_owned_brand(user, brand_id, for_agent=True)
    key = requests.validate_key(key)
    inputs = body.model_dump(mode="json")
    fingerprint = requests.fingerprint(brand_id=brand_id, **inputs)
    based_on_kind = inputs.pop("kind")
    existing = requests.find(user, key, fingerprint)
    if existing:
        requests.raise_if_conflict(existing)
        return existing.generation_id, True
    reasons = blockers(conn)
    if reasons:
        raise ValidationError(
            reasons[0], "Enable generation permissions in Connected agents."
        )
    plan = generations.validate_generation_request(
        owned,
        provider=body.provider,
        platform_preset=body.platform_preset,
        logo_mode=body.logo_mode,
    )
    result = (
        get_service_client()
        .rpc(
            "reserve_agent_generation",
            {
                "p_user": user,
                "p_connection": conn["id"],
                "p_brand": str(brand_id),
                "p_key": key,
                "p_fingerprint": fingerprint,
                **limits(),
                "p_input": {
                    **inputs,
                    "based_on_kind": based_on_kind,
                    "model": plan.model,
                    "width": plan.width,
                    "height": plan.height,
                },
            },
        )
        .execute()
        .data
    )
    outcome = result["outcome"]
    if outcome.startswith("confirmation_"):
        requests.raise_if_confirmation_needed(requests.reservation_from_row(result), key)
    if outcome == "RATE_LIMITED":
        raise RateLimited(result["retry_after_seconds"])
    if outcome == "NOT_FOUND":
        raise brand_not_found()
    if outcome == requests.BASED_ON_NOT_FOUND:
        raise NotFoundError("GENERATION_NOT_FOUND", "Generation not found")
    if outcome == "conflict":
        raise ValidationError(
            "IDEMPOTENCY_CONFLICT", "Key already used with different inputs."
        )
    if outcome not in ("reserved", "replay"):
        raise ValidationError("SPENDING_NOT_APPROVED", "Spending permission required.")
    return result["generation_id"], outcome == "replay"


def poll(user, brand_id, generation_id):
    owned = brands.get_owned_brand(user, brand_id, for_agent=True)
    row = generations.find_generation(brand_id, generation_id)
    if row["status"] in ("pending", "processing"):
        return {
            "id": str(generation_id),
            "status": row["status"],
            "hint": "Poll get_generation in five seconds.",
        }
    result = generations.build_detail_response(row, owned["name"]).model_dump(
        mode="json", exclude={"preview_url"}
    )
    result["provider_rate_limited"] = row.get("provider_rate_limited", False)
    return result


async def enqueue(conn, brand_id, idempotency_key, include_preview, **inputs):
    body = GenerateRequest(**inputs)
    gid, replay = await run_in_threadpool(
        reserve, conn, brand_id, idempotency_key, body
    )
    if not replay:
        await generation_queue.notify_enqueued()
    deadline = monotonic() + settings.MCP_GENERATION_WAIT_SECONDS
    while True:
        result = await run_in_threadpool(poll, conn["user_id"], brand_id, gid)
        remaining = deadline - monotonic()
        if remaining <= 0 or result["status"] not in ("pending", "processing"):
            result["idempotency_replay"] = replay
            return result
        await asyncio.sleep(min(1, remaining))
