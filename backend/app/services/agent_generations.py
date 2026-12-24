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


# Inputs a Reuse copies from its Based-On Generation when the caller omits them.
INHERITED = ("prompt", "provider", "platform_preset", "logo_mode")
_FINAL = ("succeeded", "failed")


def _value(value):
    return getattr(value, "value", value)


def requested_inputs(inputs: dict) -> dict:
    """What the caller asked for, which the idempotency fingerprint covers.

    An ordinary request needs prompt, provider and Platform Preset, defaults
    Logo Mode to none and keeps the fingerprint it always had. A Reuse keeps
    omitted inputs as null, so a retry with the same arguments matches even
    after its Based-On Generation is deleted.
    """
    if inputs.get("based_on_generation_id") is None:
        if any(inputs.get(field) is None for field in ("prompt", "provider", "platform_preset")):
            raise ValidationError(
                "VALIDATION_ERROR",
                "prompt, provider and platform_preset are required without based_on_generation_id",
            )
        given = {k: v for k, v in inputs.items() if v is not None}
        return GenerateRequest(**given).model_dump(mode="json")
    prompt = inputs.get("prompt")
    return {
        "prompt": prompt.strip() if prompt is not None else None,
        **{field: _value(inputs.get(field)) for field in INHERITED[1:]},
        "based_on_generation_id": str(inputs["based_on_generation_id"]),
        "kind": inputs.get("kind") or "reuse",
    }


def effective_inputs(brand_id, requested: dict) -> GenerateRequest | None:
    """The inputs to run: a Reuse's omitted ones come from its Based-On Generation.

    None when the Based-On Generation is not a final Generation of this Brand.
    The reservation then reports it as not found, unless a recorded outcome for
    this key answers first.
    """
    if requested.get("based_on_generation_id") is None:
        return GenerateRequest(**requested)
    try:
        source = generations.find_generation(brand_id, requested["based_on_generation_id"])
    except NotFoundError:
        return None
    if source["status"] not in _FINAL:
        return None
    return GenerateRequest(
        **{field: source[field] if requested[field] is None else requested[field] for field in INHERITED},
        based_on_generation_id=requested["based_on_generation_id"],
        kind=requested["kind"],
    )


def reserve(conn, brand_id, key, inputs):
    user = conn["user_id"]
    owned = brands.get_owned_brand(user, brand_id, for_agent=True)
    key = requests.validate_key(key)
    requested = requested_inputs(inputs)
    fingerprint = requests.fingerprint(brand_id=brand_id, **requested)
    existing = requests.find(user, key, fingerprint)
    if existing:
        requests.raise_if_conflict(existing)
        return existing.generation_id, True
    reasons = blockers(conn)
    if reasons:
        raise ValidationError(
            reasons[0], "Enable generation permissions in Connected agents."
        )
    body = effective_inputs(brand_id, requested)
    if body is None:
        # Let the reservation answer: a recorded decline, expiry or conflict
        # for this key still wins; otherwise the source is not found.
        run = {**requested, "model": None, "width": None, "height": None}
    else:
        plan = generations.validate_generation_request(
            owned,
            provider=body.provider,
            platform_preset=body.platform_preset,
            logo_mode=body.logo_mode,
        )
        run = {
            **body.model_dump(mode="json"),
            "model": plan.model,
            "width": plan.width,
            "height": plan.height,
        }
    run["based_on_kind"] = run.pop("kind")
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
                "p_input": run,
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
    gid, replay = await run_in_threadpool(
        reserve, conn, brand_id, idempotency_key, inputs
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
