"""Build agent-facing responses from the same services used by the web app."""

import base64
import logging

from app.models.generation import LogoModeEnum, ProviderEnum
from app.services import agent_generations, based_on, brands, generations, kit
from app.services.errors import ValidationError
from app.services.presets import PLATFORM_PRESETS, PRESET_TO_ASPECT_RATIO

MAX_PREVIEWS = 4
MAX_ENCODED_BYTES = 1024 * 1024


def brand(user, brand_id):
    return {
        "brand": brands.get_brand(user, brand_id, for_agent=True),
        "kit": kit.get_kit(user, brand_id, for_agent=True),
    }


def options(user, brand_id, connection):
    owned = brands.get_owned_brand(user, brand_id, for_agent=True)
    providers = []
    for provider in ProviderEnum:
        try:
            plan = generations.validate_generation_request(
                owned,
                provider=provider,
                platform_preset="instagram_post",
                logo_mode="none",
            )
        except ValidationError as e:
            if e.code != "NO_ACTIVE_KEY":
                raise
        else:
            providers.append({"id": provider.value, "model": plan.model, "based_on_kinds": based_on.kinds_for(provider.value)})
    modes = []
    for mode in LogoModeEnum:
        reason = None
        try:
            generations.validate_logo_mode(owned, mode)
        except ValidationError as e:
            reason = e.code
        modes.append({"id": mode.value, "available": reason is None, "reason": reason})
    reasons = [] if providers else ["NO_ACTIVE_KEY"]
    reasons.extend(agent_generations.blockers(connection))
    usage = agent_generations.allowance(user)
    if usage["retry_after_seconds"]:
        reasons.append("RATE_LIMITED")
    return {
        "allowance": usage,
        "providers": providers,
        "logo_modes": modes,
        "platform_presets": [
            {
                "id": key,
                "width": w,
                "height": h,
                "label": label,
                "aspect_ratio": PRESET_TO_ASPECT_RATIO[key],
            }
            for key, (w, h, label) in PLATFORM_PRESETS.items()
        ],
        "can_generate": not reasons,
        "blocking_reasons": reasons,
    }


# MCP listings carry no prompt text at all, not even the web app's excerpt;
# get_generation returns the full prompt for one Generation.
_AGENT_HISTORY_EXCLUDE = {"items": {"__all__": {"preview_url", "prompt_excerpt"}}}


def history(user, brand_id, include_preview, **filters):
    page = generations.list_history(user, brand_id, for_agent=True, **filters)
    return page.model_dump(mode="json", exclude=_AGENT_HISTORY_EXCLUDE)


def detail(user, brand_id, generation_id, include_preview):
    return agent_generations.poll(user, brand_id, generation_id)


def previews(brand_id, body):
    # IDs are drawn only from the authorized result. Never fetch caller-supplied URLs.
    remaining = MAX_ENCODED_BYTES
    for item in body.get("items", [body])[:MAX_PREVIEWS]:
        if not item.get("image_url"):
            continue
        try:
            row = generations.find_generation(brand_id, item["id"])
            path = generations.ensure_preview(row)
            if not path:
                continue
            data = base64.b64encode(
                generations.generations_bucket().download(path)
            ).decode("ascii")
        except Exception:
            logging.getLogger(__name__).warning(
                "Preview unavailable for %s", item["id"]
            )
            continue
        if len(data) > remaining:
            continue
        remaining -= len(data)
        yield item["id"], data
