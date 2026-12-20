"""Generation pipeline, history, detail and deletion, scoped to the owning user."""

import asyncio
import base64
import json
import logging
from binascii import Error as BinasciiError
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from storage3.exceptions import StorageException

from app.config import settings
from app.core.supabase import get_service_client
from app.core.vault import read_secret
from app.models.generation import (
    GenerationDetailResponse,
    GenerationHistoryItem,
    GenerationHistoryPage,
    GenerationHistoryStatusEnum,
    GenerationResponse,
    GenerationSourceEnum,
    LogoModeEnum,
    PlatformPresetEnum,
    ProviderEnum,
)
from app.services import generation_requests
from app.services.brands import get_owned_brand
from app.services.error_mapping import classify_provider_error, describe_provider_error
from app.services.errors import (
    InternalError,
    NotFoundError,
    UpstreamError,
    ValidationError,
)
from app.services.postprocess import resize_to_preset
from app.services.presets import (
    MODEL_FOR_PROVIDER,
    PLATFORM_PRESETS,
    PRESET_TO_ASPECT_RATIO,
    build_download_filename,
)
from app.services.preview import make_preview, preview_path_for
from app.services.prompt_composer import (
    BrandContext,
    build_platform_context,
    compose_full_prompt,
)
from app.services.providers.base import ProviderError, ProviderResult
from app.services.providers.gemini_image import gemini_generate
from app.services.providers.openai_image import openai_generate
from app.services.watermark import apply_watermark

logger = logging.getLogger(__name__)

HISTORY_PAGE_SIZE = 24
PROMPT_EXCERPT_LENGTH = 120
PROVIDER_TIMEOUT_SECONDS = 120.0

_LOGO_MODES_NEEDING_LOGO = (LogoModeEnum.watermark, LogoModeEnum.both)
_TERMINAL_STATUSES = {s.value for s in GenerationHistoryStatusEnum}
_PROVIDERS = {p.value for p in ProviderEnum}


def _generation_not_found() -> NotFoundError:
    return NotFoundError("GENERATION_NOT_FOUND", "Generation not found")


def _invalid_cursor() -> ValidationError:
    return ValidationError("VALIDATION_ERROR", "Invalid cursor")


# --- validation -------------------------------------------------------------


@dataclass(frozen=True)
class GenerationPlan:
    """A Generation Request that passed validation, with everything resolved."""

    provider: ProviderEnum
    platform_preset: PlatformPresetEnum
    logo_mode: LogoModeEnum
    width: int
    height: int
    aspect_ratio: str
    model: str
    active_key: dict
    brand_has_logo: bool


def _enum_value(enum_cls, value, label: str):
    try:
        return enum_cls(value)
    except ValueError:
        raise ValidationError("VALIDATION_ERROR", f"Invalid {label}: {value}") from None


def get_active_key(brand_id, provider: str) -> dict | None:
    result = (
        get_service_client()
        .table("provider_keys")
        .select("*")
        .eq("brand_id", str(brand_id))
        .eq("provider", provider)
        .eq("is_active", True)
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        return None
    return result.data


def validate_logo_mode(brand: dict, logo_mode: LogoModeEnum) -> None:
    if logo_mode in _LOGO_MODES_NEEDING_LOGO and not brand.get("logo_path"):
        raise ValidationError(
            "LOGO_REQUIRED",
            "This logo mode requires an uploaded brand logo. Please upload a logo on the Settings page.",
        )


def validate_generation_request(
    brand: dict, *, provider, platform_preset, logo_mode
) -> GenerationPlan:
    """Check a Generation Request against an owned brand before anything is stored.

    Raises ValidationError with ``LOGO_REQUIRED`` when the Logo Mode needs a logo
    the brand lacks, or ``NO_ACTIVE_KEY`` when the provider has no active key.
    """
    provider = _enum_value(ProviderEnum, provider, "provider")
    platform_preset = _enum_value(PlatformPresetEnum, platform_preset, "platform preset")
    logo_mode = _enum_value(LogoModeEnum, logo_mode, "logo mode")
    brand_has_logo = bool(brand.get("logo_path"))

    validate_logo_mode(brand, logo_mode)

    width, height, _label = PLATFORM_PRESETS[platform_preset.value]

    active_key = get_active_key(brand["id"], provider.value)
    if active_key is None:
        raise ValidationError(
            "NO_ACTIVE_KEY",
            f"No active {provider.value} key for this brand. Add or activate a key on the Keys page.",
        )

    return GenerationPlan(
        provider=provider,
        platform_preset=platform_preset,
        logo_mode=logo_mode,
        width=width,
        height=height,
        aspect_ratio=PRESET_TO_ASPECT_RATIO[platform_preset.value],
        model=MODEL_FOR_PROVIDER[provider.value],
        active_key=active_key,
        brand_has_logo=brand_has_logo,
    )


# --- response building ------------------------------------------------------


def _generations_bucket():
    return get_service_client().storage.from_(settings.GENERATIONS_BUCKET)


def sign_image_url(image_path: str | None) -> str | None:
    """A time-limited URL for an object in the private generations bucket.

    Callers must have checked access to the owning brand first. A missing
    object yields None rather than failing the whole response.
    """
    if not image_path:
        return None
    try:
        signed = _generations_bucket().create_signed_url(
            image_path, settings.SIGNED_URL_TTL_SECONDS
        )
    except StorageException as exc:
        logger.warning("signed url failed path=%s error=%s", image_path, exc)
        return None
    return signed.get("signedURL")


def sign_image_urls(image_paths: list[str]) -> dict[str, str]:
    """Signed URLs for many private objects in one call, keyed by path."""
    if not image_paths:
        return {}
    try:
        results = _generations_bucket().create_signed_urls(
            image_paths, settings.SIGNED_URL_TTL_SECONDS
        )
    except StorageException as exc:
        logger.warning("batch signed urls failed count=%d error=%s", len(image_paths), exc)
        return {}
    return {r["path"]: r["signedURL"] for r in results if r.get("signedURL")}


def store_preview(generation_id, image_path: str, image_bytes: bytes) -> str | None:
    """Create and store a Generation's preview; record its path on the row.

    Best effort: any failure is logged and yields None, so a preview problem
    never fails a Generation that already succeeded.
    """
    preview_path = preview_path_for(image_path)
    try:
        preview = make_preview(image_bytes)
        _generations_bucket().upload(
            preview_path,
            preview,
            {"content-type": "image/jpeg", "upsert": "true"},
        )
        get_service_client().table("generations").update(
            {"preview_path": preview_path}
        ).eq("id", str(generation_id)).execute()
    except Exception as exc:
        logger.warning(
            "preview failed generation_id=%s error=%s", generation_id, exc
        )
        return None
    return preview_path


def ensure_preview(row: dict) -> str | None:
    """The row's preview path, creating the preview first for older Generations."""
    if row.get("preview_path"):
        return row["preview_path"]
    image_path = row.get("image_path")
    if not image_path:
        return None
    try:
        original = _generations_bucket().download(image_path)
    except Exception as exc:
        logger.warning(
            "lazy preview download failed generation_id=%s error=%s", row.get("id"), exc
        )
        return None
    preview_path = store_preview(row["id"], image_path, original)
    if preview_path:
        row["preview_path"] = preview_path
    return preview_path


def build_prompt_excerpt(prompt: str) -> str:
    if len(prompt) <= PROMPT_EXCERPT_LENGTH:
        return prompt
    return prompt[: PROMPT_EXCERPT_LENGTH - 1].rstrip() + "…"


def _download_filename(image_url: str | None, row: dict, brand_name: str) -> str | None:
    if not image_url or not row.get("completed_at"):
        return None
    completed_at = row["completed_at"]
    if isinstance(completed_at, str):
        completed_at = datetime.fromisoformat(completed_at)
    return build_download_filename(
        brand_name=brand_name,
        preset_identifier=row["platform_preset"],
        completed_at=completed_at,
    )


def build_generation_response(row: dict, brand_name: str) -> GenerationResponse:
    image_url = sign_image_url(row.get("image_path"))
    return GenerationResponse(
        id=row["id"],
        prompt=row["prompt"],
        provider=row["provider"],
        model=row["model"],
        platform_preset=row["platform_preset"],
        width=row["width"],
        height=row["height"],
        logo_mode=row["logo_mode"],
        status=row["status"],
        image_url=image_url,
        download_filename=_download_filename(image_url, row, brand_name),
        error_code=row.get("error_code"),
        error_message=row.get("error_message"),
        created_at=row["created_at"],
        completed_at=row.get("completed_at"),
    )


def build_history_item(
    row: dict, image_url: str | None = None, preview_url: str | None = None
) -> GenerationHistoryItem:
    error_message = row.get("error_message") if row.get("status") == "failed" else None
    return GenerationHistoryItem(
        id=row["id"],
        prompt_excerpt=build_prompt_excerpt(row["prompt"]),
        provider=row["provider"],
        model=row["model"],
        platform_preset=row["platform_preset"],
        width=row["width"],
        height=row["height"],
        logo_mode=row["logo_mode"],
        status=row["status"],
        image_url=image_url,
        preview_url=preview_url,
        error_message=error_message,
        created_at=row["created_at"],
        completed_at=row.get("completed_at"),
    )


def build_detail_response(row: dict, brand_name: str) -> GenerationDetailResponse:
    image_url = sign_image_url(row.get("image_path"))
    return GenerationDetailResponse(
        id=row["id"],
        prompt=row["prompt"],
        provider=row["provider"],
        model=row["model"],
        platform_preset=row["platform_preset"],
        width=row["width"],
        height=row["height"],
        logo_mode=row["logo_mode"],
        status=row["status"],
        provider_request_id=row.get("provider_request_id"),
        image_url=image_url,
        preview_url=sign_image_url(row.get("preview_path")),
        download_filename=_download_filename(image_url, row, brand_name),
        error_code=row.get("error_code"),
        error_message=row.get("error_message"),
        created_at=row["created_at"],
        completed_at=row.get("completed_at"),
    )


# --- pipeline ---------------------------------------------------------------


def _brand_kit_context(brand_id, brand_name: str) -> BrandContext | None:
    """Raw Brand Kit fields for a complete kit, or None."""
    result = (
        get_service_client()
        .table("brand_kits")
        .select("tagline, tone, audience, colors, avoid_words, status")
        .eq("brand_id", str(brand_id))
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        return None
    row = result.data
    if row.get("status") != "complete":
        return None
    return BrandContext(
        name=brand_name,
        tagline=row.get("tagline"),
        tone=row.get("tone"),
        audience=row.get("audience"),
        colors=row.get("colors") or [],
        avoid_words=row.get("avoid_words"),
    )


def _mark_failed(generation_id: UUID, code: str, message: str) -> None:
    get_service_client().table("generations").update(
        {
            "status": "failed",
            "error_code": code,
            "error_message": (message or "")[:1000],
            "completed_at": datetime.now(UTC).isoformat(),
        }
    ).eq("id", str(generation_id)).execute()


async def _call_provider(plan: GenerationPlan, api_key: str, full_prompt: str, generation_id) -> ProviderResult:
    try:
        if plan.provider is ProviderEnum.openai:
            return await asyncio.wait_for(
                openai_generate(
                    api_key=api_key,
                    prompt=full_prompt,
                    width=plan.width,
                    height=plan.height,
                    model=plan.model,
                ),
                timeout=PROVIDER_TIMEOUT_SECONDS,
            )
        return await asyncio.wait_for(
            asyncio.to_thread(
                gemini_generate,
                api_key=api_key,
                prompt=full_prompt,
                aspect_ratio=plan.aspect_ratio,
                model=plan.model,
            ),
            timeout=PROVIDER_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise ProviderError(
            "TIMEOUT",
            "The request took too long to complete. Please try again.",
        ) from exc
    except ProviderError:
        raise
    except Exception as exc:
        code, user_msg = classify_provider_error(exc)
        # The user only sees a generic message; keep the provider's real
        # reason in the server log so failures can be diagnosed.
        logger.warning(
            "provider error mapped to %s generation_id=%s provider=%s: %s",
            code, generation_id, plan.provider.value, describe_provider_error(exc),
        )
        raise ProviderError(code, user_msg) from exc


def _replay(reservation: generation_requests.Reservation, brand_id, brand_name: str) -> GenerationResponse:
    """The existing outcome of a Generation Request, without starting new work."""
    generation_requests.raise_if_conflict(reservation)
    try:
        row = _find_generation(brand_id, reservation.generation_id)
    except NotFoundError:
        logger.info(
            "generate replay of deleted generation request_id=%s brand_id=%s",
            reservation.request_id, brand_id,
        )
        raise
    logger.info(
        "generate replay request_id=%s generation_id=%s brand_id=%s status=%s",
        reservation.request_id, row["id"], brand_id, row["status"],
    )
    if row["status"] == "failed":
        code = row.get("error_code") or "INTERNAL_ERROR"
        if code == "INTERNAL_ERROR":
            raise InternalError(code, "Something went wrong. Please try again.")
        raise UpstreamError(code, row.get("error_message") or "")
    return build_generation_response(row, brand_name)


def _finish_request(request_id: str, state: str) -> None:
    try:
        generation_requests.finish(request_id, state)
    except Exception:
        logger.exception("failed to finish generation request request_id=%s state=%s", request_id, state)


async def generate(
    user_id: str,
    brand_id,
    *,
    prompt: str,
    provider,
    platform_preset,
    logo_mode=LogoModeEnum.none,
    idempotency_key: str | None,
    source: GenerationSourceEnum,
    client_name: str | None = None,
    client_version: str | None = None,
) -> GenerationResponse:
    """Run one Generation Request for an owned brand and return its stored outcome.

    A request with an idempotency key already seen for this user returns the
    original outcome without new work, or IDEMPOTENCY_CONFLICT if the inputs
    differ. Without a key the request is treated as new. Provider failures are
    recorded on the Generation and raised as UpstreamError with the provider
    error code; anything else is recorded as INTERNAL_ERROR.
    """
    brand = get_owned_brand(user_id, brand_id)
    brand_name = brand["name"]
    key = (
        generation_requests.validate_key(idempotency_key)
        if idempotency_key is not None
        else str(uuid4())
    )
    fingerprint = generation_requests.fingerprint(
        brand_id=brand_id,
        prompt=prompt,
        provider=provider,
        platform_preset=platform_preset,
        logo_mode=logo_mode,
    )
    existing = generation_requests.find(user_id, key, fingerprint)
    if existing is not None:
        return _replay(existing, brand_id, brand_name)

    plan = validate_generation_request(
        brand, provider=provider, platform_preset=platform_preset, logo_mode=logo_mode
    )

    platform = build_platform_context(
        preset_id=plan.platform_preset.value,
        width=plan.width,
        height=plan.height,
        aspect_ratio=plan.aspect_ratio,
    )
    brand_context = _brand_kit_context(brand_id, brand_name)

    reservation = generation_requests.reserve(
        user_id,
        key,
        fingerprint,
        brand_id=brand_id,
        prompt=prompt,
        provider=plan.provider.value,
        model=plan.model,
        platform_preset=plan.platform_preset.value,
        width=plan.width,
        height=plan.height,
        logo_mode=plan.logo_mode.value,
        source=GenerationSourceEnum(source).value,
        client_name=client_name,
        client_version=client_version,
    )
    if reservation.outcome != generation_requests.RESERVED:
        return _replay(reservation, brand_id, brand_name)

    generation_id = reservation.generation_id
    client = get_service_client()

    logger.info(
        "generate start generation_id=%s request_id=%s brand_id=%s source=%s provider=%s preset=%s logo_mode=%s",
        generation_id, reservation.request_id, brand_id, GenerationSourceEnum(source).value,
        plan.provider.value, plan.platform_preset.value, plan.logo_mode.value,
    )

    try:
        client.table("generations").update({"status": "processing"}).eq(
            "id", str(generation_id)
        ).execute()

        full_prompt = compose_full_prompt(
            user_prompt=prompt,
            brand_context=brand_context,
            platform=platform,
            logo_mode=plan.logo_mode.value,
            brand_has_logo=plan.brand_has_logo,
        )
        api_key = read_secret(plan.active_key["vault_secret_id"])
        result = await _call_provider(plan, api_key, full_prompt, generation_id)

        image_bytes = resize_to_preset(result.image_bytes, plan.width, plan.height)
        if plan.logo_mode in _LOGO_MODES_NEEDING_LOGO and plan.brand_has_logo:
            logo = client.storage.from_(settings.STORAGE_BUCKET).download(brand["logo_path"])
            image_bytes = apply_watermark(image_bytes, logo)

        image_path = f"brands/{brand_id}/generations/{generation_id}.png"
        client.storage.from_(settings.GENERATIONS_BUCKET).upload(
            image_path,
            image_bytes,
            {"content-type": "image/png", "upsert": "false"},
        )

        now_iso = datetime.now(UTC).isoformat()
        updated = (
            client.table("generations")
            .update(
                {
                    "status": "succeeded",
                    "image_path": image_path,
                    "provider_request_id": result.request_id,
                    "completed_at": now_iso,
                }
            )
            .eq("id", str(generation_id))
            .execute()
        )

        store_preview(generation_id, image_path, image_bytes)

        try:
            client.table("provider_keys").update({"last_used_at": now_iso}).eq(
                "id", plan.active_key["id"]
            ).execute()
        except Exception:
            logger.warning(
                "Failed to update last_used_at for key %s (non-critical)",
                plan.active_key["id"],
            )

        row = updated.data[0] if updated.data else None
        if row is None:
            try:
                row = (
                    client.table("generations")
                    .select("*")
                    .eq("id", str(generation_id))
                    .single()
                    .execute()
                    .data
                )
            except Exception:
                logger.warning(
                    "Failed to re-fetch generation %s after success update",
                    generation_id,
                )
        if row is None:
            logger.error(
                "No row data for succeeded generation %s brand_id=%s; constructing minimal row",
                generation_id, brand_id,
            )
            row = {
                "id": str(generation_id),
                "prompt": prompt,
                "provider": plan.provider.value,
                "model": plan.model,
                "platform_preset": plan.platform_preset.value,
                "width": plan.width,
                "height": plan.height,
                "logo_mode": plan.logo_mode.value,
                "status": "succeeded",
                "image_path": image_path,
                "error_code": None,
                "error_message": None,
                "created_at": now_iso,
                "completed_at": now_iso,
            }
        _finish_request(reservation.request_id, "succeeded")
        logger.info(
            "generate success generation_id=%s brand_id=%s",
            generation_id, brand_id,
        )
        return build_generation_response(row, brand_name)

    except ProviderError as e:
        _mark_failed(generation_id, e.code, e.user_message)
        _finish_request(reservation.request_id, "failed")
        logger.warning(
            "generate failed code=%s generation_id=%s brand_id=%s",
            e.code, generation_id, brand_id,
        )
        raise UpstreamError(e.code, e.user_message) from e
    except Exception as e:
        logger.exception(
            "generate pipeline unexpected error generation_id=%s brand_id=%s",
            generation_id, brand_id,
        )
        _mark_failed(generation_id, "INTERNAL_ERROR", "Internal error")
        _finish_request(reservation.request_id, "failed")
        raise InternalError(
            "INTERNAL_ERROR",
            "Something went wrong. Please try again.",
        ) from e


# --- history, detail, delete ------------------------------------------------


def encode_cursor(created_at: str, row_id: str) -> str:
    payload = json.dumps({"c": created_at, "i": row_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode()


def decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        payload = json.loads(raw)
    except (BinasciiError, UnicodeDecodeError, json.JSONDecodeError):
        raise _invalid_cursor() from None
    if not isinstance(payload, dict) or "c" not in payload or "i" not in payload:
        raise _invalid_cursor()
    created_at = payload["c"]
    row_id = payload["i"]
    if not isinstance(created_at, str) or not isinstance(row_id, str):
        raise _invalid_cursor()
    try:
        parsed_created_at = datetime.fromisoformat(created_at)
        parsed_id = UUID(row_id)
    except ValueError:
        raise _invalid_cursor() from None
    return parsed_created_at.isoformat(), str(parsed_id)


def list_history(
    user_id: str,
    brand_id,
    *,
    provider: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    for_agent: bool = False,
) -> GenerationHistoryPage:
    """A page of an owned brand's finished Generations, newest first."""
    get_owned_brand(user_id, brand_id, for_agent=for_agent)

    if provider is not None and provider not in _PROVIDERS:
        raise ValidationError("VALIDATION_ERROR", f"Invalid provider filter: {provider}")
    if status is not None and status not in _TERMINAL_STATUSES:
        raise ValidationError("VALIDATION_ERROR", f"Invalid status filter: {status}")

    query = (
        get_service_client()
        .table("generations")
        .select("*")
        .eq("brand_id", str(brand_id))
        .in_("status", ["succeeded", "failed"])
    )
    if provider:
        query = query.eq("provider", provider)
    if status:
        query = query.eq("status", status)
    if cursor:
        cursor_created_at, cursor_id = decode_cursor(cursor)
        query = query.or_(
            f"created_at.lt.{cursor_created_at},"
            f"and(created_at.eq.{cursor_created_at},id.lt.{cursor_id})"
        )

    rows = (
        query.order("created_at", desc=True)
        .order("id", desc=True)
        .limit(HISTORY_PAGE_SIZE + 1)
        .execute()
        .data
        or []
    )

    has_next = len(rows) > HISTORY_PAGE_SIZE
    rows = rows[:HISTORY_PAGE_SIZE]
    next_cursor = None
    if has_next and rows:
        next_cursor = encode_cursor(rows[-1]["created_at"], rows[-1]["id"])

    signed = sign_image_urls(
        [row[key] for row in rows for key in ("image_path", "preview_path") if row.get(key)]
    )

    logger.info(
        "history list brand_id=%s provider=%s status=%s cursor=%s returned=%d has_next=%s",
        brand_id, provider, status, bool(cursor), len(rows), has_next,
    )
    return GenerationHistoryPage(
        items=[
            build_history_item(
                row, signed.get(row.get("image_path")), signed.get(row.get("preview_path"))
            )
            for row in rows
        ],
        next_cursor=next_cursor,
        page_size=HISTORY_PAGE_SIZE,
    )


def _find_generation(brand_id, generation_id) -> dict:
    result = (
        get_service_client()
        .table("generations")
        .select("*")
        .eq("id", str(generation_id))
        .eq("brand_id", str(brand_id))
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        raise _generation_not_found()
    return result.data


def get_generation(
    user_id: str, brand_id, generation_id, *, for_agent: bool = False
) -> GenerationDetailResponse:
    """A finished Generation of an owned brand; in-flight ones are not found."""
    brand = get_owned_brand(user_id, brand_id, for_agent=for_agent)
    row = _find_generation(brand_id, generation_id)
    if row["status"] not in _TERMINAL_STATUSES:
        raise _generation_not_found()
    ensure_preview(row)

    logger.info(
        "history detail brand_id=%s generation_id=%s status=%s",
        brand_id, generation_id, row.get("status"),
    )
    return build_detail_response(row, brand["name"])


def is_missing_object_error(exc: Exception) -> bool:
    status_code = str(getattr(exc, "status", ""))
    error_code = str(getattr(exc, "code", "")).lower()
    message = str(getattr(exc, "message", str(exc))).lower()
    return (
        status_code == "404"
        or error_code in {"not_found", "notfound", "object_not_found", "objectnotfound"}
        or "not found" in message
        or "does not exist" in message
    )


def delete_generation(user_id: str, brand_id, generation_id) -> None:
    """Delete a Generation of an owned brand and its stored image."""
    get_owned_brand(user_id, brand_id)
    client = get_service_client()
    row = _find_generation(brand_id, generation_id)

    image_path = row.get("image_path")
    private_paths = [p for p in (image_path, row.get("preview_path")) if p]
    # The public bucket may still hold an original that the private-storage
    # migration has not moved yet; remove it too so it never outlives the row.
    removals = [(settings.GENERATIONS_BUCKET, private_paths)]
    if image_path:
        removals.append((settings.STORAGE_BUCKET, [image_path]))
    for bucket_name, paths in removals:
        if not paths:
            continue
        try:
            client.storage.from_(bucket_name).remove(paths)
        except StorageException as exc:
            if not is_missing_object_error(exc):
                logger.warning(
                    "storage delete failed brand_id=%s generation_id=%s path=%s error=%s",
                    brand_id, generation_id, image_path, exc,
                )
                raise UpstreamError(
                    "STORAGE_DELETE_FAILED",
                    "Failed to delete stored image. Please try again.",
                ) from exc

    # Storage is removed first so a "deleted" image is never left publicly
    # reachable. If the DB delete then fails, a retry heals it: the storage
    # remove tolerates an already-missing object.
    try:
        client.table("generations").delete().eq("id", str(generation_id)).eq(
            "brand_id", str(brand_id)
        ).execute()
    except Exception as exc:
        logger.error(
            "db delete failed after storage removal brand_id=%s generation_id=%s path=%s error=%s",
            brand_id, generation_id, image_path, exc,
        )
        raise UpstreamError(
            "DELETE_FAILED",
            "Failed to delete the generation. Please try again.",
        ) from exc

    logger.info(
        "generation deleted brand_id=%s generation_id=%s",
        brand_id, generation_id,
    )
