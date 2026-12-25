"""The Generation queue worker, stepped deterministically through its public interface."""

import io
import logging
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.auth import User, get_current_user
from app.main import app
from app.services import brands as brand_service
from app.services import generation_queue, generation_requests
from app.services.generation_worker import Worker
from app.services.providers.base import ProviderError, ProviderResult
from tests.fake_supabase import (
    FakeStorageError,
    FakeSupabase,
    SimulatedCrash,
    patch_everywhere,
)

OWNER = "user-1"
BRAND_ID = "10000000-0000-0000-0000-000000000001"
OTHER_BRAND_ID = "10000000-0000-0000-0000-000000000002"
PRIVATE = "brand-generations"


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "red").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def db(monkeypatch):
    fake = FakeSupabase()
    fake.tables["brands"] = [
        {"id": BRAND_ID, "owner_user_id": OWNER, "name": "Acme Coffee", "logo_path": None,
         "created_at": "2026-06-01T09:00:00+00:00", "updated_at": "2026-06-01T09:00:00+00:00"},
        {"id": OTHER_BRAND_ID, "owner_user_id": OWNER, "name": "Other", "logo_path": None,
         "created_at": "2026-06-01T09:00:00+00:00", "updated_at": "2026-06-01T09:00:00+00:00"},
    ]
    fake.tables["brand_kits"] = []
    fake.tables["provider_keys"] = [
        {"id": "k1", "brand_id": BRAND_ID, "provider": "openai", "is_active": True, "vault_secret_id": "s1"},
    ]
    fake.secrets["s1"] = "sk-test"
    patch_everywhere(monkeypatch, "get_service_client", lambda: fake)
    return fake


class Provider:
    """Scriptable fake image provider that counts every call."""

    def __init__(self):
        self.calls = 0
        self.during_call = None
        self.error = None

    async def __call__(self, **kwargs):
        self.calls += 1
        self.last_kwargs = kwargs
        if self.during_call is not None:
            self.during_call()
        if self.error is not None:
            raise self.error
        return ProviderResult(image_bytes=_png(), request_id=f"req_{self.calls}")


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    patch_everywhere(monkeypatch, "openai_generate", fake)
    return fake


@pytest.fixture
def worker(db):
    # Stepped by each test; nothing runs in the background.
    generation_queue.set_enqueue_listener(None)
    instance = Worker(worker_id="test-worker")
    try:
        yield instance
    finally:
        instance.close()


def _enqueue(key="key-1", brand_id=BRAND_ID, source="web", model="gpt-image-2"):
    fingerprint = generation_requests.fingerprint(
        brand_id=brand_id, prompt="A latte on a wooden table", provider="openai",
        platform_preset="instagram_post", logo_mode="none",
    )
    reservation = generation_requests.reserve(
        OWNER, key, fingerprint, brand_id=brand_id, prompt="A latte on a wooden table",
        provider="openai", model=model, platform_preset="instagram_post",
        width=1080, height=1080, logo_mode="none", source=source,
        client_name=None, client_version=None,
    )
    return reservation.generation_id


def _row(db, generation_id):
    return next((g for g in db.tables["generations"] if g["id"] == generation_id), None)


def _request_state(db, generation_id):
    return next(r["state"] for r in db.tables["generation_requests"] if r["generation_id"] == generation_id)


def _expire_leases(db):
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    for g in db.tables["generations"]:
        if g["status"] == "processing":
            g["locked_until"] = past


@pytest.mark.asyncio
async def test_a_queued_job_is_generated_stored_and_completed(db, provider, worker):
    generation_id = _enqueue()

    assert await worker.run_once() is True

    row = _row(db, generation_id)
    assert row["status"] == "succeeded"
    assert row["dispatched_at"] is not None
    assert row["image_path"] in db.bucket(PRIVATE)
    assert row["preview_path"] in db.bucket(PRIVATE)
    assert _request_state(db, generation_id) == "succeeded"
    assert provider.calls == 1
    assert await worker.run_once() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gpt-image-2", "gpt-image-2.6-flare"])
async def test_the_recorded_model_is_dispatched_and_kept(db, provider, worker, model):
    # A job queued before the switch to Flare still runs on, and stays
    # labelled with, the model it recorded (ADR 0007).
    generation_id = _enqueue(model=model)

    assert await worker.run_once() is True

    assert provider.last_kwargs["model"] == model
    assert _row(db, generation_id)["model"] == model
    assert _row(db, generation_id)["status"] == "succeeded"


@pytest.mark.asyncio
async def test_the_dispatch_marker_is_committed_before_the_provider_is_called(db, provider, worker):
    generation_id = _enqueue()
    seen = []
    provider.during_call = lambda: seen.append(_row(db, generation_id)["dispatched_at"])

    await worker.run_once()

    assert seen and seen[0] is not None


@pytest.mark.asyncio
async def test_a_crash_before_dispatch_is_retried_and_calls_the_provider_once(db, provider, worker, monkeypatch):
    generation_id = _enqueue()
    crashes = iter([True])

    def read_secret(_secret_id):
        if next(crashes, False):
            raise SimulatedCrash("killed before dispatch")
        return "sk-test"

    patch_everywhere(monkeypatch, "read_secret", read_secret)
    with pytest.raises(SimulatedCrash):
        await worker.run_once()
    assert _row(db, generation_id)["dispatched_at"] is None

    _expire_leases(db)
    await Worker(worker_id="restarted").sweep()
    await Worker(worker_id="restarted").run_once()

    assert _row(db, generation_id)["status"] == "succeeded"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_a_crash_after_dispatch_is_an_uncertain_outcome_never_retried(db, provider, worker):
    generation_id = _enqueue()

    def crash():
        raise SimulatedCrash("killed during the provider call")

    provider.during_call = crash
    with pytest.raises(SimulatedCrash):
        await worker.run_once()

    _expire_leases(db)
    restarted = Worker(worker_id="restarted")
    await restarted.sweep()
    assert await restarted.run_once() is False

    row = _row(db, generation_id)
    assert (row["status"], row["error_code"]) == ("failed", "PROVIDER_OUTCOME_UNKNOWN")
    assert provider.calls == 1


def test_a_replay_of_an_uncertain_outcome_reports_it_without_calling_again(db, provider, monkeypatch):
    generation_queue.set_enqueue_listener(None)
    generation_id = _enqueue(key="web-key")
    row = _row(db, generation_id)
    row.update(status="failed", error_code="PROVIDER_OUTCOME_UNKNOWN", error_message="May have been charged",
               completed_at="2026-06-07T12:00:00+00:00")
    app.dependency_overrides[get_current_user] = lambda: User(id=OWNER, email="o@example.com")
    try:
        resp = TestClient(app).post(
            f"/brands/{BRAND_ID}/generate",
            json={"prompt": "A latte on a wooden table", "provider": "openai", "platform_preset": "instagram_post"},
            headers={"Idempotency-Key": "web-key"},
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "PROVIDER_OUTCOME_UNKNOWN"
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_a_provider_error_fails_the_job_once(db, provider, worker):
    generation_id = _enqueue()
    provider.error = ProviderError("CONTENT_POLICY", "Refused by policy")

    await worker.run_once()

    row = _row(db, generation_id)
    assert (row["status"], row["error_code"]) == ("failed", "CONTENT_POLICY")
    assert _request_state(db, generation_id) == "failed"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_a_failed_upload_retries_only_the_local_step(db, provider, worker):
    generation_id = _enqueue()
    failures = iter([FakeStorageError("storage hiccup")])

    def flaky(_bucket, path):
        if path.endswith(".png"):
            error = next(failures, None)
            if error is not None:
                raise error

    db.before_upload.append(flaky)

    await worker.run_once()

    assert _row(db, generation_id)["status"] == "succeeded"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_a_local_step_that_keeps_failing_fails_without_re_dispatching(db, provider, worker):
    generation_id = _enqueue()
    db.storage_upload_error = FakeStorageError("storage down")

    await worker.run_once()
    _expire_leases(db)
    await worker.sweep()
    await worker.run_once()

    row = _row(db, generation_id)
    assert (row["status"], row["error_code"]) == ("failed", "INTERNAL_ERROR")
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_a_worker_whose_lease_was_lost_cannot_complete(db, provider, worker):
    generation_id = _enqueue()

    def lease_lost():
        # The lease expires mid-call and recovery takes the job over.
        _expire_leases(db)
        db.rpc("recover_expired_generations", {}).execute()

    provider.during_call = lease_lost

    await worker.run_once()

    row = _row(db, generation_id)
    assert (row["status"], row["error_code"]) == ("failed", "PROVIDER_OUTCOME_UNKNOWN")
    assert db.bucket(PRIVATE) == {}


# --- Brand deletion races -------------------------------------------------


@pytest.mark.asyncio
async def test_brand_deleted_while_queued_cancels_the_job_before_dispatch(db, provider, worker):
    generation_id = _enqueue()

    brand_service.delete_brand(OWNER, BRAND_ID, "Acme Coffee")
    assert await worker.run_once() is False
    await worker.sweep()

    assert _row(db, generation_id) is None
    assert _request_state(db, generation_id) == "failed"
    assert provider.calls == 0
    assert db.bucket(PRIVATE) == {}


@pytest.mark.asyncio
async def test_brand_deleted_during_the_provider_call_discards_the_result(db, provider, worker):
    generation_id = _enqueue()
    provider.during_call = lambda: brand_service.delete_brand(OWNER, BRAND_ID, "Acme Coffee")

    await worker.run_once()
    await worker.sweep()

    assert provider.calls == 1
    assert _row(db, generation_id) is None
    assert _request_state(db, generation_id) == "failed"
    assert db.bucket(PRIVATE) == {}


@pytest.mark.asyncio
async def test_brand_deleted_during_the_upload_leaves_no_files(db, provider, worker):
    generation_id = _enqueue()
    deleted = []

    def delete_first(_bucket, path):
        if not deleted and path.endswith(".png"):
            deleted.append(path)
            brand_service.delete_brand(OWNER, BRAND_ID, "Acme Coffee")

    db.before_upload.append(delete_first)

    await worker.run_once()
    await worker.sweep()

    assert deleted
    assert _row(db, generation_id) is None
    assert db.bucket(PRIVATE) == {}


@pytest.mark.asyncio
async def test_sweep_removes_files_of_deleted_brands_only(db, worker):
    gone = "10000000-0000-0000-0000-0000000000ff"
    db.bucket(PRIVATE)[f"brands/{gone}/generations/g1.png"] = b"x"
    db.bucket(PRIVATE)[f"brands/{gone}/generations/g1.preview.jpg"] = b"x"
    kept = f"brands/{BRAND_ID}/generations/g2.png"
    db.bucket(PRIVATE)[kept] = b"x"

    await worker.sweep()

    assert set(db.bucket(PRIVATE)) == {kept}


@pytest.mark.asyncio
async def test_sweep_purges_expired_generation_requests(db, worker):
    old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    db.tables["generation_requests"] = [
        {"id": "r1", "user_id": OWNER, "idempotency_key": "old", "fingerprint": "a" * 64,
         "brand_id": BRAND_ID, "generation_id": "g-old", "state": "succeeded",
         "created_at": old, "finished_at": old},
    ]

    await worker.sweep()

    assert db.tables["generation_requests"] == []


# --- observability ---------------------------------------------------------


@pytest.mark.asyncio
async def test_lifecycle_events_are_logged_without_urls_prompts_or_provider_bodies(db, provider, worker, caplog):
    generation_id = _enqueue()
    caplog.set_level(logging.INFO, logger="app.services.generation_worker")

    await worker.run_once()

    worker_lines = [r.getMessage() for r in caplog.records if r.name == "app.services.generation_worker"]
    events = [line.split("event=")[1].split()[0] for line in worker_lines if "event=" in line]
    assert events == ["claim", "dispatch", "complete"]
    assert all(generation_id in line for line in worker_lines if "event=" in line)
    text = "\n".join(worker_lines)
    assert "latte" not in text
    assert "token=" not in text and "http" not in text


@pytest.mark.asyncio
async def test_recovery_and_cancellation_are_logged(db, provider, worker, caplog):
    _enqueue(key="a")
    caplog.set_level(logging.INFO)
    brand_service.delete_brand(OWNER, BRAND_ID, "Acme Coffee")
    _enqueue(key="b", brand_id=OTHER_BRAND_ID)
    db.tables["provider_keys"].append(
        {"id": "k2", "brand_id": OTHER_BRAND_ID, "provider": "openai", "is_active": True, "vault_secret_id": "s1"}
    )
    provider.during_call = lambda: (_ for _ in ()).throw(SimulatedCrash("killed"))
    with pytest.raises(SimulatedCrash):
        await worker.run_once()
    _expire_leases(db)
    await worker.sweep()

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "event=cancel" in text
    assert "event=recover" in text


@pytest.mark.asyncio
async def test_blocking_stages_off_loop_and_uncertain_request_id(db, provider, worker, monkeypatch):
    from threading import get_ident

    main_thread = get_ident()
    stages = []
    for name in ("claim", "_prepare", "_finish", "_sweep"):
        original = getattr(worker, name)
        def checked(*args, fn=original, stage=name):
            stages.append((stage, get_ident()))
            return fn(*args)
        monkeypatch.setattr(worker, name, checked)
    _enqueue()
    await worker.run_once()
    await worker.sweep()
    assert [name for name, _ in stages] == ["claim","_prepare","_finish","_sweep"]
    assert all(thread != main_thread for _, thread in stages)
    provider.error = ProviderError("PROVIDER_SERVER_ERROR", "unavailable", "req_500")
    _enqueue(key="second")
    await worker.run_once()
    row = db.tables["generations"][-1]
    assert row["error_code"] == "PROVIDER_OUTCOME_UNKNOWN"
    assert row["provider_request_id"] == "req_500"


def test_web_wait_expiration_does_not_start_another_generation(db, worker, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "WEB_GENERATION_WAIT_SECONDS", 0.001)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User(id=OWNER, email="o@example.com"))
    client = TestClient(app)
    for _ in range(2):
        response = client.post(
            f"/brands/{BRAND_ID}/generate",
            json={"prompt": "coffee", "provider": "openai", "platform_preset": "instagram_post"},
            headers={"Idempotency-Key": "same-web-intent"},
        )
        assert response.json()["error"]["code"] == "GENERATION_PENDING"
    [row] = db.tables["generations"]
    assert row["status"] == "pending"


def test_renewals_survive_saturated_worker_and_default_pools(db, worker, monkeypatch):
    """Keep every blocking slot occupied until each paid call has renewed twice."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.services import generation_worker

    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = Event()
        count = 2
        pool = Worker(worker_id="busy", concurrency=count, web_reserved_slots=0, heartbeat_seconds=0.02)
        ids = [_enqueue(key=f"paid-{i}") for i in range(count)]
        db.tables["provider_keys"][0]["provider"] = "gemini"
        for gid in ids:
            _row(db, gid)["provider"] = "gemini"
        started = asyncio.Queue()
        renewed = asyncio.Queue()
        heartbeat = generation_queue.heartbeat

        def block(stage):
            loop.call_soon_threadsafe(started.put_nowait, stage)
            assert release.wait(10), "saturation test stalled"

        def slow_provider(**kwargs):
            block("provider")
            return ProviderResult(_png(), "req_busy")

        def renew(claim, seconds):
            ok = heartbeat(claim, seconds)
            if ok:
                loop.call_soon_threadsafe(renewed.put_nowait, claim.id)
            return ok

        monkeypatch.setattr(generation_worker, "gemini_generate", slow_provider)
        monkeypatch.setattr(generation_queue, "heartbeat", renew)
        tasks = [loop.run_in_executor(None, block, "default")]
        try:
            async with asyncio.timeout(5):
                assert await started.get() == "default"
                # Claim serially because the in-memory database has no row locks.
                claims = [pool.claim() for _ in ids]
                tasks.extend(asyncio.create_task(pool.process(c)) for c in claims)
                for _ in ids:
                    assert await started.get() == "provider"
                tasks.extend(asyncio.create_task(pool._blocking(block, "storage")) for _ in ids)
                for _ in ids:
                    assert await started.get() == "storage"
                while not renewed.empty():
                    renewed.get_nowait()
                for _ in range(2):
                    remaining = set(ids)
                    while remaining:
                        remaining.discard(await renewed.get())
        finally:
            release.set()
            try:
                await asyncio.gather(*tasks)
            finally:
                pool.close()
        assert all(_row(db, gid)["status"] == "succeeded" for gid in ids)

    asyncio.run(exercise())
