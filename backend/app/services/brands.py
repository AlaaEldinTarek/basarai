"""Brand reads and writes, always scoped to the owning user."""

import io
import logging
from urllib.parse import urlencode

from PIL import Image
from postgrest.exceptions import APIError

from app.config import settings
from app.core.supabase import get_service_client
from app.core.vault import delete_secret
from app.models.brand import BrandListItem, BrandResponse
from app.services import generation_queue
from app.services.errors import (
    ConflictError,
    NotFoundError,
    ValidationError,
    brand_not_found,
)

logger = logging.getLogger(__name__)

MAX_LOGO_BYTES = 5 * 1024 * 1024
_LOGO_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}


def get_owned_brand(user_id: str, brand_id, *, for_agent: bool = False) -> dict:
    """Return the brand row if ``user_id`` owns it, else raise BRAND_NOT_FOUND.

    With ``for_agent`` the brand must also have Agent Access on; a brand with it
    off is reported exactly like a missing one.
    """
    query = (
        get_service_client()
        .table("brands")
        .select("*")
        .eq("id", str(brand_id))
        .eq("owner_user_id", user_id)
    )
    if for_agent:
        query = query.eq("agent_access_enabled", True)
    result = query.maybe_single().execute()
    if result is None or result.data is None:
        raise brand_not_found()
    return result.data


def build_logo_url(logo_path: str | None, updated_at: str | None = None) -> str | None:
    if logo_path is None:
        return None
    logo_url = f"{settings.SUPABASE_URL}/storage/v1/object/public/{settings.STORAGE_BUCKET}/{logo_path}"
    if updated_at:
        return f"{logo_url}?{urlencode({'v': updated_at})}"
    return logo_url


def _kit_status(brand_id: str) -> str:
    result = (
        get_service_client()
        .table("brand_kits")
        .select("status")
        .eq("brand_id", brand_id)
        .maybe_single()
        .execute()
    )
    if result is None or result.data is None:
        return "not_started"
    return result.data["status"]


def _to_response(row: dict) -> BrandResponse:
    return BrandResponse(
        id=row["id"],
        name=row["name"],
        logo_url=build_logo_url(row.get("logo_path"), row.get("updated_at")),
        kit_status=_kit_status(row["id"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _raise_if_duplicate_name(error: APIError) -> None:
    if "uq_brands_owner_name_ci" in str(error) or "duplicate key" in str(error):
        raise ConflictError(
            "DUPLICATE_BRAND_NAME", "A brand with this name already exists"
        ) from error


def list_brands(user_id: str, *, for_agent: bool = False) -> list[BrandListItem]:
    """The user's brands, newest first; only those with Agent Access for agents."""
    client = get_service_client()
    query = client.table("brands").select("*").eq("owner_user_id", user_id)
    if for_agent:
        query = query.eq("agent_access_enabled", True)
    result = query.order("created_at", desc=True).execute()
    rows = result.data or []
    kit_statuses: dict[str, str] = {}
    if rows:
        kit_result = (
            client.table("brand_kits")
            .select("brand_id, status")
            .in_("brand_id", [row["id"] for row in rows])
            .execute()
        )
        kit_statuses = {k["brand_id"]: k["status"] for k in kit_result.data or []}

    return [
        BrandListItem(
            id=row["id"],
            name=row["name"],
            logo_url=build_logo_url(row.get("logo_path"), row.get("updated_at")),
            kit_status=kit_statuses.get(row["id"], "not_started"),
            created_at=row["created_at"],
        )
        for row in rows
    ]


def get_brand(user_id: str, brand_id, *, for_agent: bool = False) -> BrandResponse:
    return _to_response(get_owned_brand(user_id, brand_id, for_agent=for_agent))


def get_agent_access(user_id: str, brand_id) -> bool:
    """Whether an owned brand is open to Agent Connections."""
    return bool(get_owned_brand(user_id, brand_id).get("agent_access_enabled"))


def set_agent_access(user_id: str, brand_id, *, enabled: bool) -> bool:
    """Turn Agent Access on or off for an owned brand and return the new value.

    Turning it off never touches work already queued: the recheck right before
    Dispatch cancels any agent Generation of a brand whose access is off, and
    turning it back on never restarts what was cancelled.
    """
    get_owned_brand(user_id, brand_id)
    result = (
        get_service_client()
        .table("brands")
        .update({"agent_access_enabled": enabled})
        .eq("id", str(brand_id))
        .eq("owner_user_id", user_id)
        .execute()
    )
    if not result.data:
        raise brand_not_found()
    return bool(result.data[0]["agent_access_enabled"])


def create_brand(user_id: str, name: str) -> BrandResponse:
    try:
        result = (
            get_service_client()
            .table("brands")
            .insert({"owner_user_id": user_id, "name": name.strip()})
            .execute()
        )
    except APIError as e:
        _raise_if_duplicate_name(e)
        raise
    return _to_response(result.data[0])


def rename_brand(user_id: str, brand_id, name: str) -> BrandResponse:
    brand = get_owned_brand(user_id, brand_id)
    name = name.strip()
    if name == brand["name"]:
        return _to_response(brand)
    try:
        result = (
            get_service_client()
            .table("brands")
            .update({"name": name})
            .eq("id", str(brand_id))
            .execute()
        )
    except APIError as e:
        _raise_if_duplicate_name(e)
        raise
    return _to_response(result.data[0])


def delete_brand(user_id: str, brand_id, confirm_name: str) -> None:
    """Delete a brand with its stored images, logo and Provider Key secrets."""
    brand = get_owned_brand(user_id, brand_id)
    if confirm_name != brand["name"]:
        raise ValidationError(
            "NAME_MISMATCH", "Confirmation name does not match brand name"
        )
    # Cancel queued work before Dispatch. Dispatched work runs on, but the
    # worker discards its result once the Brand row is gone.
    cancelled = generation_queue.cancel_brand(brand_id)
    logger.info("worker event=cancel brand_id=%s cancelled=%d reason=brand_deleted", brand_id, cancelled)

    client = get_service_client()
    bucket = client.storage.from_(settings.STORAGE_BUCKET)

    gen_result = (
        client.table("generations")
        .select("image_path, preview_path, clean_image_path")
        .eq("brand_id", str(brand_id))
        .not_.is_("image_path", "null")
        .execute()
    )
    generations_bucket = client.storage.from_(settings.GENERATIONS_BUCKET)
    for gen in gen_result.data or []:
        try:
            generations_bucket.remove(
                [p for p in (gen["image_path"], gen.get("preview_path"), gen.get("clean_image_path")) if p]
            )
            # A not-yet-migrated public copy (see migrate_generations_to_private).
            bucket.remove([gen["image_path"]])
        except Exception as e:
            logger.warning(f"Failed to delete generation image {gen['image_path']}: {e}")

    if brand.get("logo_path"):
        try:
            bucket.remove([brand["logo_path"]])
        except Exception as e:
            logger.warning(f"Failed to delete logo {brand['logo_path']}: {e}")

    keys_result = (
        client.table("provider_keys")
        .select("vault_secret_id")
        .eq("brand_id", str(brand_id))
        .execute()
    )
    for key in keys_result.data or []:
        try:
            delete_secret(key["vault_secret_id"])
        except Exception as e:
            logger.warning(f"Failed to delete vault secret: {e}")

    # DB cascade removes related rows.
    client.table("brands").delete().eq("id", str(brand_id)).execute()


def upload_logo(user_id: str, brand_id, file_bytes: bytes) -> str:
    """Store a resized logo for the brand and return its public URL."""
    brand = get_owned_brand(user_id, brand_id)

    if len(file_bytes) > MAX_LOGO_BYTES:
        raise ValidationError("VALIDATION_ERROR", "File size exceeds 5 MB limit")

    try:
        img = Image.open(io.BytesIO(file_bytes))
        img.thumbnail((512, 512))
    except Exception as e:
        logger.warning(f"Image processing failed: {e}")
        raise ValidationError("VALIDATION_ERROR", "Invalid or corrupted image file") from e

    # Validate the decoded format; the client's content_type is not trusted.
    if img.format not in _LOGO_FORMATS:
        raise ValidationError(
            "INVALID_FILE_TYPE", "Only PNG, JPG, and WebP images are accepted"
        )
    ext, mime_type = _LOGO_FORMATS[img.format]

    output = io.BytesIO()
    img.save(output, format=img.format)
    storage_path = f"brands/{brand_id}/logo.{ext}"

    client = get_service_client()
    bucket = client.storage.from_(settings.STORAGE_BUCKET)
    old_logo_path = brand.get("logo_path")

    bucket.upload(storage_path, output.getvalue(), {"content-type": mime_type, "upsert": "true"})

    try:
        update_result = (
            client.table("brands")
            .update({"logo_path": storage_path})
            .eq("id", str(brand_id))
            .execute()
        )
    except Exception:
        if old_logo_path != storage_path:
            try:
                bucket.remove([storage_path])
            except Exception as cleanup_err:
                logger.warning(f"Failed to clean up uploaded logo after DB error: {cleanup_err}")
        raise

    if old_logo_path and old_logo_path != storage_path:
        try:
            bucket.remove([old_logo_path])
        except Exception as e:
            logger.warning(f"Failed to delete old logo {old_logo_path}: {e}")

    if not update_result.data:
        try:
            bucket.remove([storage_path])
        except Exception as cleanup_err:
            logger.warning(
                f"Failed to clean up uploaded logo after missing brand update: {cleanup_err}"
            )
        raise brand_not_found()

    return build_logo_url(storage_path, update_result.data[0].get("updated_at"))


def delete_logo(user_id: str, brand_id) -> None:
    brand = get_owned_brand(user_id, brand_id)
    if not brand.get("logo_path"):
        raise NotFoundError("LOGO_NOT_FOUND", "Brand has no logo to delete")

    client = get_service_client()
    try:
        client.storage.from_(settings.STORAGE_BUCKET).remove([brand["logo_path"]])
    except Exception as e:
        logger.warning(f"Failed to delete logo from storage: {e}")
    client.table("brands").update({"logo_path": None}).eq("id", str(brand_id)).execute()
