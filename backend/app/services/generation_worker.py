"""The Generation worker: runs queued Generations inside the app process (ADR 0002).

A job is claimed under a lease, rechecked, marked dispatched (committed)
before the provider is called, then post-processed, stored and completed
under the same lease. Failures after the provider returned an image retry
only the local step and never call the provider again (ADR 0004).

Lifecycle events (claim, dispatch, complete, recover, cancel) are logged as
``worker event=...`` lines carrying ids only: never prompts, signed URLs or
provider response bodies.
"""

import asyncio
import dataclasses
import logging
import os
import socket
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from app.config import settings
from app.core.supabase import get_service_client
from app.core.vault import read_secret
from app.models.generation import LogoModeEnum, ProviderEnum
from app.services import generation_queue
from app.services.error_mapping import classify_dispatched_provider_error
from app.services.errors import ValidationError
from app.services.generation_queue import ClaimedGeneration
from app.services.generations import (
    GenerationPlan,
    generations_bucket,
    is_missing_object_error,
    store_preview,
    validate_generation_request,
)
from app.services.postprocess import resize_to_preset
from app.services.preview import preview_path_for
from app.services.prompt_composer import (
    BrandContext,
    build_platform_context,
    compose_full_prompt,
)
from app.services.providers.base import ProviderError, ProviderResult
from app.services.providers.gemini_image import (
    gemini_edit,
    gemini_edit_too_large,
    gemini_generate,
)
from app.services.providers.openai_image import (
    openai_edit,
    openai_edit_too_large,
    openai_generate,
)
from app.services.watermark import apply_watermark

logger = logging.getLogger(__name__)

PROVIDER_TIMEOUT_SECONDS = 120.0
LOCAL_STEP_ATTEMPTS = 3
LOCAL_STEP_DELAYS = (0.5, 2.0)
_LOGO_MODES_NEEDING_LOGO = (LogoModeEnum.watermark, LogoModeEnum.both)

# Variations and Edits send their Based-On Generation's clean image (ADR 0006).
_IMAGE_BASED_KINDS = ("variation", "edit")
SOURCE_IMAGE_UNAVAILABLE = ("SOURCE_IMAGE_UNAVAILABLE", "The earlier image is no longer available.")
REQUEST_TOO_LARGE = ("REQUEST_TOO_LARGE", "The image is too large to send to the provider.")


def _event(name: str, job_id: str, **fields) -> None:
    extra = "".join(f" {k}={v}" for k, v in fields.items())
    logger.info("worker event=%s generation_id=%s%s", name, job_id, extra)


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"


# --- pipeline steps ----------------------------------------------------------


def _load_brand(brand_id: str) -> dict | None:
    result = (
        get_service_client()
        .table("brands")
        .select("id, name, logo_path")
        .eq("id", brand_id)
        .maybe_single()
        .execute()
    )
    return None if result is None else result.data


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


async def _call_provider(
    run_blocking, plan: GenerationPlan, api_key: str, full_prompt: str, generation_id,
    source_image: bytes | None = None,
) -> ProviderResult:
    """One provider call. Provider SDK retries are off, so this is the only attempt.

    With a source image it is an edit of that image; otherwise a new image.
    """
    try:
        if plan.provider is ProviderEnum.openai:
            size = {"width": plan.width, "height": plan.height}
            call = (
                openai_generate(api_key=api_key, prompt=full_prompt, model=plan.model, **size)
                if source_image is None
                else openai_edit(api_key=api_key, prompt=full_prompt, image_bytes=source_image,
                                 model=plan.model, **size)
            )
            return await asyncio.wait_for(call, timeout=PROVIDER_TIMEOUT_SECONDS)
        gemini = partial(gemini_generate) if source_image is None else partial(gemini_edit, image_bytes=source_image)
        return await asyncio.wait_for(
            run_blocking(
                gemini,
                api_key=api_key,
                prompt=full_prompt,
                aspect_ratio=plan.aspect_ratio,
                model=plan.model,
            ),
            timeout=PROVIDER_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        code, user_msg, provider_rate_limited = classify_dispatched_provider_error(exc, plan.provider.value)
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        logger.warning(
            "provider error mapped to %s generation_id=%s provider=%s http_status=%s exception_type=%s",
            code, generation_id, plan.provider.value,
            status if isinstance(status, int) else "unknown",
            type(exc).__name__,
        )
        headers = getattr(response, "headers", {}) or {}
        request_id = headers.get("x-request-id") or getattr(exc, "request_id", None)
        raise ProviderError(
            code,
            user_msg,
            request_id if isinstance(request_id, str) else None,
            provider_rate_limited=provider_rate_limited,
        ) from exc


def clean_path_for(image_path: str) -> str:
    """Where a watermarked Generation's private clean copy lives, next to its original.

    It is never returned or signed for users (ADR 0006).
    """
    stem = image_path.rsplit(".", 1)[0]
    return f"{stem}.clean.png"


def _store_clean_copy(job: ClaimedGeneration, image_path: str, clean_bytes: bytes) -> str | None:
    """Store the image from before the watermark; None if that fails.

    A failure never fails the Generation or calls the provider again: the
    Generation succeeds and can only be reused (ADR 0004, ADR 0006).
    """
    clean_path = clean_path_for(image_path)
    try:
        generations_bucket().upload(clean_path, clean_bytes, {"content-type": "image/png", "upsert": "true"})
    except Exception as exc:
        _event("clean_copy_failed", job.id, error=type(exc).__name__)
        return None
    return clean_path


def _clean_source_image(brand_id: str, based_on_generation_id) -> bytes | None:
    """The Based-On Generation's clean image, or None if it has none any more.

    That is its private clean copy, or its original when no watermark was
    applied. A watermarked original is never sent (ADR 0006). Storage
    errors other than a missing object propagate as transient failures.
    """
    if based_on_generation_id is None:
        return None
    result = (
        get_service_client()
        .table("generations")
        .select("status, image_path, clean_image_path, clean_image_available")
        .eq("id", str(based_on_generation_id))
        .eq("brand_id", str(brand_id))
        .maybe_single()
        .execute()
    )
    source = None if result is None else result.data
    if not source or source["status"] != "succeeded" or not source.get("clean_image_available"):
        return None
    path = source.get("clean_image_path") or source.get("image_path")
    if not path:
        return None
    try:
        return generations_bucket().download(path)
    except Exception as exc:
        if is_missing_object_error(exc):
            return None
        raise


def _edit_too_large(plan: GenerationPlan, full_prompt: str, source_image: bytes) -> bool:
    """Whether the actual edit request exceeds the provider's documented limit."""
    if plan.provider is ProviderEnum.openai:
        return openai_edit_too_large(source_image)
    return gemini_edit_too_large(prompt=full_prompt, image_bytes=source_image, aspect_ratio=plan.aspect_ratio)


def _discard(paths: list[str]) -> None:
    if not paths:
        return
    try:
        generations_bucket().remove(paths)
    except Exception as exc:
        logger.warning("discard of stored files failed count=%d error=%s", len(paths), type(exc).__name__)


def _still_held(job: ClaimedGeneration) -> bool:
    """Whether the Generation still exists and this worker still holds its lease."""
    result = (
        get_service_client()
        .table("generations")
        .select("status, lease_id")
        .eq("id", job.id)
        .maybe_single()
        .execute()
    )
    row = None if result is None else result.data
    return bool(row) and row["status"] == "processing" and str(row.get("lease_id")) == job.lease_id


def _outcome(job: ClaimedGeneration, image_path: str) -> str:
    """"succeeded" if this result committed, "final" if the Generation ended without it, else "open"."""
    result = (
        get_service_client()
        .table("generations")
        .select("status, image_path")
        .eq("id", job.id)
        .maybe_single()
        .execute()
    )
    row = None if result is None else result.data
    if not row:
        return "final"
    if row["status"] == "succeeded" and row.get("image_path") == image_path:
        return "succeeded"
    return "final" if row["status"] in ("succeeded", "failed") else "open"


def _touch_key(key_id) -> None:
    try:
        get_service_client().table("provider_keys").update(
            {"last_used_at": datetime.now(UTC).isoformat()}
        ).eq("id", key_id).execute()
    except Exception:
        logger.warning("Failed to update last_used_at for key %s (non-critical)", key_id)


# --- the worker ----------------------------------------------------------------


class Worker:
    def __init__(
        self,
        worker_id: str | None = None,
        *,
        concurrency: int | None = None,
        web_reserved_slots: int | None = None,
        lease_seconds: int | None = None,
        heartbeat_seconds: int | None = None,
        agent_max_wait_seconds: int | None = None,
    ):
        self.worker_id = worker_id or default_worker_id()
        self.concurrency = concurrency or settings.GENERATION_WORKER_CONCURRENCY
        self.web_reserved_slots = (
            settings.WEB_RESERVED_SLOTS if web_reserved_slots is None else web_reserved_slots
        )
        self.lease_seconds = lease_seconds or settings.GENERATION_LEASE_SECONDS
        self.heartbeat_seconds = heartbeat_seconds or settings.GENERATION_HEARTBEAT_SECONDS
        self.agent_max_wait_seconds = (
            settings.AGENT_MAX_WAIT_SECONDS if agent_max_wait_seconds is None else agent_max_wait_seconds
        )
        self._running: set[asyncio.Task] = set()
        self._wake_event: asyncio.Event | None = None
        self._stopping = False
        # The SDK can keep a thread after an asyncio timeout. Lease renewal
        # must never queue behind provider calls, storage I/O or REST polls.
        self._work = ThreadPoolExecutor(
            max_workers=2 * self.concurrency, thread_name_prefix="generation-work"
        )
        self._renewals = ThreadPoolExecutor(
            max_workers=self.concurrency, thread_name_prefix="generation-lease"
        )

    async def _blocking(self, fn, *args, **kwargs):
        call = partial(fn, *args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(
            self._work, copy_context().run, call
        )

    def close(self) -> None:
        """Release executor resources without blocking the server on a slow SDK."""
        self._work.shutdown(wait=False, cancel_futures=True)
        self._renewals.shutdown(wait=False, cancel_futures=True)

    # -- stepping (also what tests drive) --

    def claim(self) -> ClaimedGeneration | None:
        job = generation_queue.claim(
            self.worker_id,
            lease_seconds=self.lease_seconds,
            concurrency=self.concurrency,
            web_reserved_slots=self.web_reserved_slots,
            agent_max_wait_seconds=self.agent_max_wait_seconds,
        )
        if job is not None:
            _event("claim", job.id, source=job.source, attempt=job.attempt_count, worker=self.worker_id)
        return job

    async def run_once(self) -> bool:
        """Claim and fully process one job; False when nothing could be claimed."""
        job = await self._blocking(self.claim)
        if job is None:
            return False
        await self.process(job)
        return True

    async def run_until_idle(self) -> None:
        while await self.run_once():
            pass

    async def process(self, job: ClaimedGeneration) -> None:
        heartbeat = asyncio.create_task(self._heartbeat(job))
        try:
            prepared = await self._blocking(self._prepare, job)
            if prepared is None:
                return
            brand, plan, api_key, full_prompt, source_image = prepared
            if not await self._blocking(self._dispatch, job, plan):
                return
            try:
                result = await _call_provider(self._blocking, plan, api_key, full_prompt, job.id, source_image)
            except ProviderError as exc:
                await self._blocking(
                    self._fail, job, exc.code, exc.user_message, exc.request_id,
                    provider_rate_limited=exc.provider_rate_limited,
                )
                return
            await self._blocking(self._finish, job, brand, plan, result)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    def _prepare(self, job: ClaimedGeneration):
        row = job.row
        brand = _load_brand(job.brand_id)
        if brand is None:
            _event("cancel", job.id, reason="brand_deleted")
            return
        try:
            plan = validate_generation_request(
                brand,
                provider=row["provider"],
                platform_preset=row["platform_preset"],
                logo_mode=row["logo_mode"],
            )
        except ValidationError as exc:
            self._cancel_before_dispatch(job, exc.code, exc.message)
            return
        # Dispatch the model this Generation recorded when it was queued, not
        # today's default, so a job queued before a model change keeps both
        # its label and its size rules (ADR 0007).
        plan = dataclasses.replace(plan, model=row["model"])

        try:
            full_prompt = compose_full_prompt(
                user_prompt=row["prompt"],
                brand_context=_brand_kit_context(job.brand_id, brand["name"]),
                platform=build_platform_context(
                    preset_id=plan.platform_preset.value,
                    width=plan.width,
                    height=plan.height,
                    aspect_ratio=plan.aspect_ratio,
                ),
                logo_mode=plan.logo_mode.value,
                brand_has_logo=plan.brand_has_logo,
            )
            api_key = read_secret(plan.active_key["vault_secret_id"])
            image_based = row.get("based_on_kind") in _IMAGE_BASED_KINDS
            source_image = (
                _clean_source_image(job.brand_id, row.get("based_on_generation_id")) if image_based else None
            )
        except Exception:
            logger.warning("worker preparation failed generation_id=%s", job.id)
            if job.source in ("mcp", "api"):
                return  # Leave transient failures for lease recovery.
            self._fail(job, "INTERNAL_ERROR", "Internal error")
            return

        if image_based:
            if source_image is None:
                self._cancel_before_dispatch(job, *SOURCE_IMAGE_UNAVAILABLE)
                return
            if _edit_too_large(plan, full_prompt, source_image):
                self._cancel_before_dispatch(job, *REQUEST_TOO_LARGE)
                return
        return brand, plan, api_key, full_prompt, source_image

    def _cancel_before_dispatch(self, job: ClaimedGeneration, code: str, message: str) -> None:
        """End an undispatched job; an agent's Agent Allowance charge is refunded."""
        if job.source in ("mcp", "api"):
            cancelled = get_service_client().rpc("cancel_agent_claim", {
                "p_generation_id": job.id, "p_lease_id": job.lease_id, "p_reason": code,
            }).execute()
            if cancelled.data:
                _event("cancel", job.id, reason=code)
        else:
            self._fail(job, code, message)

    def _dispatch(self, job: ClaimedGeneration, plan: GenerationPlan) -> bool:
        if not generation_queue.mark_dispatched(job, plan.active_key):
            outcome = generation_queue.fetch_generation(job.id)
            if outcome and outcome.get("error_code") == "CANCELLED_BEFORE_DISPATCH":
                _event("cancel", job.id, step="dispatch")
            else:
                _event("stale", job.id, step="dispatch")
            return False
        _event("dispatch", job.id, provider=plan.provider.value)
        return True

    def _finish(self, job: ClaimedGeneration, brand: dict, plan: GenerationPlan, result: ProviderResult) -> None:
        """Post-process, store and complete. Only these local steps are retried."""
        image_path = f"brands/{job.brand_id}/generations/{job.id}.png"
        stored: list[str] = []
        # Once a completion was sent it may still commit, even after its reply
        # was lost or a retry returned false: its files are kept until the
        # outcome is settled (see _settle_sent_completion).
        completion_sent = False

        def succeeded() -> None:
            _event("complete", job.id, outcome="succeeded")
            _touch_key(plan.active_key["id"])

        def stale(step: str) -> None:
            if completion_sent:
                self._settle_sent_completion(job, image_path, stored, step, succeeded)
                return
            _discard(stored)
            _event("stale", job.id, step=step)

        for attempt in range(LOCAL_STEP_ATTEMPTS):
            if attempt:
                time.sleep(LOCAL_STEP_DELAYS[min(attempt, len(LOCAL_STEP_DELAYS)) - 1])
            try:
                image_bytes = resize_to_preset(result.image_bytes, plan.width, plan.height)
                # Without a watermark the stored original is the clean image.
                clean_bytes = None
                if plan.logo_mode in _LOGO_MODES_NEEDING_LOGO and plan.brand_has_logo:
                    logo = get_service_client().storage.from_(settings.STORAGE_BUCKET).download(
                        brand["logo_path"]
                    )
                    clean_bytes = image_bytes
                    image_bytes = apply_watermark(image_bytes, logo)

                # Never recreate files for a Brand or Generation deleted meanwhile.
                if _load_brand(job.brand_id) is None:
                    _discard(stored)
                    _event("cancel", job.id, reason="brand_deleted", step="upload")
                    return
                if not _still_held(job):
                    stale("upload")
                    return
                generations_bucket().upload(
                    image_path, image_bytes, {"content-type": "image/png", "upsert": "true"}
                )
                if image_path not in stored:
                    stored.append(image_path)
                preview_path = store_preview(job.id, image_path, image_bytes, record_path=False)
                if preview_path and preview_path not in stored:
                    stored.append(preview_path)
                clean_path = None
                if clean_bytes is not None:
                    # Checked again right before the upload, since the
                    # Generation or Brand may have been deleted meanwhile. An
                    # upload already in flight can still land after the
                    # sweep; the sweep's second removal catches it (00029).
                    if _load_brand(job.brand_id) is None or not _still_held(job):
                        stale("clean_upload")
                        return
                    # Tracked before the upload: storage may keep the copy even
                    # when its reply is lost, and a stale result must remove it.
                    if clean_path_for(image_path) not in stored:
                        stored.append(clean_path_for(image_path))
                    clean_path = _store_clean_copy(job, image_path, clean_bytes)

                completion_sent = True
                if generation_queue.complete(
                    job,
                    image_path=image_path,
                    preview_path=preview_path,
                    provider_request_id=result.request_id,
                    clean_image_path=clean_path,
                    clean_image_available=clean_bytes is None or clean_path is not None,
                ):
                    succeeded()
                    return
                # The lease was lost, the Generation is gone, or an earlier
                # attempt committed or is still committing.
                stale("complete")
                return
            except Exception as exc:
                logger.warning(
                    "local step failed generation_id=%s attempt=%d error=%s",
                    job.id, attempt + 1, type(exc).__name__,
                )
        if not completion_sent:
            _discard(stored)
            self._fail(job, "INTERNAL_ERROR", "Internal error")
            return
        try:
            self._settle_sent_completion(job, image_path, stored, "complete", succeeded)
        except Exception as exc:
            logger.warning(
                "completion outcome unknown generation_id=%s error=%s; files kept", job.id, type(exc).__name__,
            )

    def _settle_sent_completion(
        self, job: ClaimedGeneration, image_path: str, stored: list[str], step: str,
        succeeded: Callable[[], None],
    ) -> None:
        """Settle a sent completion before dropping anything it may reference.

        The files are discarded only once the Generation is final without this
        result (deleted or failed, which queue cleanup, 00025), or once this
        worker's lease-fenced failure wins. That failure updates the same row,
        so it waits for a completion still running there and loses if the
        completion commits. If another lease holds the Generation, the files
        are kept.
        """
        outcome = _outcome(job, image_path)
        if outcome == "open":
            if generation_queue.fail(job, "INTERNAL_ERROR", "Internal error"):
                _discard(stored)
                _event("complete", job.id, outcome="failed", code="INTERNAL_ERROR")
                return
            outcome = _outcome(job, image_path)
        if outcome == "succeeded":
            succeeded()
        elif outcome == "final":
            _discard(stored)
            _event("stale", job.id, step=step)
        else:
            _event("stale", job.id, step=step, files="kept")

    def _fail(
        self, job: ClaimedGeneration, code: str, message: str, request_id: str | None = None,
        *, provider_rate_limited: bool = False,
    ) -> None:
        if generation_queue.fail(job, code, message, request_id, provider_rate_limited=provider_rate_limited):
            _event("complete", job.id, outcome="failed", code=code)
        else:
            _event("stale", job.id, step="fail")

    async def _heartbeat(self, job: ClaimedGeneration) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            try:
                renewed = await asyncio.get_running_loop().run_in_executor(
                    self._renewals, generation_queue.heartbeat, job, self.lease_seconds
                )
                if not renewed:
                    # Normal completion may race a renewal. Only the fenced
                    # completion RPC determines whether the lease was lost.
                    return
            except Exception as exc:
                logger.warning("heartbeat failed generation_id=%s error=%s", job.id, type(exc).__name__)

    # -- maintenance --

    async def sweep(self) -> None:
        await self._blocking(self._sweep)

    def _sweep(self) -> None:
        """Recover expired leases, close orphaned requests, purge, remove orphaned files."""
        try:
            for recovered in generation_queue.recover_expired():
                _event("recover", recovered["generation_id"], outcome=recovered["outcome"])
        except Exception:
            logger.error("sweep: lease recovery failed")
        try:
            closed = generation_queue.close_orphaned_requests()
            purged = generation_queue.purge_requests()
            confirmations = generation_queue.purge_charge_confirmations()
            if closed or purged or confirmations:
                logger.info(
                    "sweep requests closed=%d purged=%d confirmations_purged=%d",
                    closed, purged, confirmations,
                )
        except Exception:
            logger.error("sweep: generation request maintenance failed")
        try:
            self._remove_orphaned_files()
        except Exception:
            logger.error("sweep: orphaned file cleanup failed")

    def _remove_orphaned_files(self) -> None:
        bucket = generations_bucket()
        # Each entry's files are removed twice, the second time at least ten
        # minutes after the first, so an upload that was in flight during the
        # first removal is caught even if its worker never discards it (00029).
        for row in generation_queue.due_cleanup():
            path = f"brands/{row['brand_id']}/generations/{row['generation_id']}.png"
            try:
                bucket.remove([path, preview_path_for(path), clean_path_for(path)])
                generation_queue.record_cleanup(row["generation_id"])
            except Exception:
                _event("cleanup_error", row["generation_id"])
        folders = [e["name"] for e in bucket.list("brands", {"limit": 1000}) if e.get("id") is None]
        if not folders:
            return
        existing = {
            r["id"]
            for r in get_service_client().table("brands").select("id").in_("id", folders).execute().data or []
        }
        for brand_id in folders:
            if brand_id in existing:
                continue
            prefix = f"brands/{brand_id}/generations"
            paths = [
                f"{prefix}/{e['name']}"
                for e in bucket.list(prefix, {"limit": 1000})
                if e.get("id") is not None
            ]
            if paths:
                bucket.remove(paths)
                logger.info("sweep removed orphaned files brand_id=%s count=%d", brand_id, len(paths))

    # -- background loop --

    async def wake(self) -> None:
        if self._wake_event is not None:
            self._wake_event.set()

    async def _run_generation(self, job: ClaimedGeneration) -> None:
        try:
            await self.process(job)
        except Exception:
            # The lease expires and recovery decides what happens to the job.
            logger.error("worker job crashed generation_id=%s", job.id)

    async def run_forever(self) -> None:
        loop = asyncio.get_running_loop()
        self._wake_event = asyncio.Event()
        next_sweep = loop.time() + settings.GENERATION_SWEEP_SECONDS
        while not self._stopping:
            while len(self._running) < self.concurrency and not self._stopping:
                try:
                    job = await self._blocking(self.claim)
                except Exception:
                    logger.error("worker claim failed")
                    break
                if job is None or self._stopping:
                    break
                task = asyncio.create_task(self._run_generation(job))
                self._running.add(task)
                task.add_done_callback(self._job_done)
            if loop.time() >= next_sweep:
                await self.sweep()
                next_sweep = loop.time() + settings.GENERATION_SWEEP_SECONDS
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=settings.GENERATION_POLL_SECONDS)
            except TimeoutError:
                pass
            self._wake_event.clear()

    def _job_done(self, task: asyncio.Task) -> None:
        self._running.discard(task)
        if self._wake_event is not None:
            self._wake_event.set()

    async def stop(self, grace_seconds: float) -> None:
        """Stop claiming, let running jobs finish within the grace period, then cancel them."""
        self._stopping = True
        await self.wake()
        if self._running:
            _done, pending = await asyncio.wait(set(self._running), timeout=grace_seconds)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
