"""Reserve agent work in the shared durable queue. Provider calls belong to the worker."""

import asyncio
from time import monotonic

from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.core.supabase import get_service_client
from app.models.generation import GenerateRequest
from app.services import based_on, brands, generation_queue, generations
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
    """The arguments as sent, normalised; omitted Reuse inputs stay null.

    An ordinary request needs prompt, provider and Platform Preset and
    defaults Logo Mode to none, exactly as before.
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
    kind = inputs.get("kind") or "reuse"
    if kind == "edit" and prompt is None:
        raise ValidationError("VALIDATION_ERROR", "An Edit needs prompt: the instruction for changing the image.")
    return {
        "prompt": prompt.strip() if prompt is not None else None,
        **{field: _value(inputs.get(field)) for field in INHERITED[1:]},
        "based_on_generation_id": str(inputs["based_on_generation_id"]),
        "kind": kind,
    }


def effective_inputs(brand_id, requested: dict) -> GenerateRequest | None:
    """The inputs to run: omitted ones come from the Based-On Generation.

    Only a Reuse copies its prompt; a Variation's or Edit's is its instruction.

    None when the Based-On Generation is not (or not yet) a final Generation
    of this Brand. Nothing may then be created or reserved.
    """
    if requested.get("based_on_generation_id") is None:
        return GenerateRequest(**requested)
    try:
        source = generations.find_generation(brand_id, requested["based_on_generation_id"])
    except NotFoundError:
        return None
    if source["status"] not in _FINAL:
        return None
    kind = requested["kind"]
    # A Variation or Edit sends the image with its own instruction, so only
    # a Reuse copies the earlier prompt.
    inherited = INHERITED if kind == "reuse" else INHERITED[1:]
    copied = {field: source[field] if requested[field] is None else requested[field] for field in inherited}
    if kind != "reuse":
        copied["prompt"] = based_on.instruction(kind, requested["prompt"])
    return GenerateRequest(
        **copied,
        based_on_generation_id=requested["based_on_generation_id"],
        kind=kind,
    )


def _not_found():
    return NotFoundError("GENERATION_NOT_FOUND", "Generation not found")


def recorded_outcome(conn, key, argument_fingerprint):
    """For a Reuse whose source can't be resolved: only what is already recorded.

    A replay or conflict of a Generation Request, or a recorded decline, expiry
    or conflict of a Charge Confirmation, answers. Otherwise the source is not
    found. This path reads only; it never creates a confirmation or request.
    """
    existing = requests.find(conn["user_id"], key, argument_fingerprint)
    if existing:
        requests.raise_if_conflict(existing)
        return existing.generation_id
    rows = (
        get_service_client()
        .rpc(
            "recorded_charge_confirmation_outcome",
            {
                "p_user": conn["user_id"],
                "p_key": key,
                "p_fingerprint": argument_fingerprint,
                "p_agent_connection_id": conn["id"],
            },
        )
        .execute()
        .data
    ) or []
    if rows and rows[0]["outcome"] == "conflict":
        raise ValidationError("IDEMPOTENCY_CONFLICT", "Key already used with different inputs.")
    if rows:
        requests.raise_if_confirmation_needed(requests.reservation_from_row(
            {**rows[0], "request_id": None, "generation_id": None, "state": None}
        ), key)
    raise _not_found()


def reserve(conn, brand_id, key, inputs):
    user = conn["user_id"]
    owned = brands.get_owned_brand(user, brand_id, for_agent=True)
    key = requests.validate_key(key)
    requested = requested_inputs(inputs)
    argument_fingerprint = None
    if requested.get("based_on_generation_id") is not None:
        argument_fingerprint = requests.fingerprint(brand_id=brand_id, **requested)
    body = effective_inputs(brand_id, requested)
    if body is None:
        return recorded_outcome(conn, key, argument_fingerprint), True
    effective = body.model_dump(mode="json")
    # The effective inputs after inheritance, plus the link and kind (none for
    # an ordinary request, whose fingerprint is unchanged).
    fingerprint = requests.fingerprint(brand_id=brand_id, **effective)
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
    run = {
        **effective,
        "model": plan.model,
        "width": plan.width,
        "height": plan.height,
        "argument_fingerprint": argument_fingerprint,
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
        raise _not_found()
    if outcome == requests.SOURCE_IMAGE_UNAVAILABLE:
        raise based_on.source_image_unavailable()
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
