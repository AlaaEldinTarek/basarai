"""Brand Kit reads and writes, scoped to the owning user."""

from datetime import UTC, datetime

from app.core.supabase import get_service_client
from app.models.kit import KitAnswers, KitResponse, KitStatusEnum
from app.services.brands import get_owned_brand
from app.services.kit_summary import derive_status, derive_summary


def _empty_answers() -> KitAnswers:
    return KitAnswers(tagline=None, tone=None, audience=None, colors=[], avoid_words=None)


def _to_response(brand: dict, row: dict | None) -> KitResponse:
    if row is None:
        return KitResponse(
            brand_id=brand["id"],
            brand_name=brand["name"],
            answers=_empty_answers(),
            summary=None,
            status=KitStatusEnum.not_started,
            completed_at=None,
            updated_at=None,
        )
    answers = KitAnswers(
        tagline=row.get("tagline"),
        tone=row.get("tone"),
        audience=row.get("audience"),
        colors=row.get("colors") or [],
        avoid_words=row.get("avoid_words"),
    )
    return KitResponse(
        brand_id=brand["id"],
        brand_name=brand["name"],
        answers=answers,
        summary=row.get("summary"),
        status=row.get("status", KitStatusEnum.not_started),
        completed_at=row.get("completed_at"),
        updated_at=row.get("updated_at"),
    )


def _kit_row(brand_id, columns: str) -> dict | None:
    result = (
        get_service_client()
        .table("brand_kits")
        .select(columns)
        .eq("brand_id", str(brand_id))
        .maybe_single()
        .execute()
    )
    return result.data if result is not None else None


def get_kit(user_id: str, brand_id, *, for_agent: bool = False) -> KitResponse:
    brand = get_owned_brand(user_id, brand_id, for_agent=for_agent)
    return _to_response(brand, _kit_row(brand_id, "*"))


def save_kit(user_id: str, brand_id, answers: KitAnswers) -> KitResponse:
    brand = get_owned_brand(user_id, brand_id)
    existing = _kit_row(brand_id, "status, completed_at")

    tone = answers.tone.value if answers.tone else None
    new_status = derive_status(
        tagline=answers.tagline,
        tone=tone,
        audience=answers.audience,
        colors=answers.colors,
        avoid_words=answers.avoid_words,
    )
    summary = derive_summary(
        brand_name=brand["name"],
        tagline=answers.tagline,
        tone=tone,
        audience=answers.audience,
        colors=answers.colors,
        avoid_words=answers.avoid_words,
    )
    if new_status == KitStatusEnum.complete:
        if (
            existing
            and existing.get("status") == KitStatusEnum.complete.value
            and existing.get("completed_at") is not None
        ):
            completed_at = existing["completed_at"]
        else:
            completed_at = datetime.now(UTC).isoformat()
    else:
        completed_at = None

    payload = {
        "brand_id": str(brand_id),
        "tagline": answers.tagline,
        "tone": tone,
        "audience": answers.audience,
        "colors": answers.colors,
        "avoid_words": answers.avoid_words,
        "summary": summary,
        "status": new_status.value,
        "completed_at": completed_at,
    }
    result = (
        get_service_client()
        .table("brand_kits")
        .upsert(payload, on_conflict="brand_id")
        .execute()
    )
    return _to_response(brand, result.data[0] if result.data else None)
