"""Clean images for Variation and Edit: the private copy from before the watermark (#39, ADR 0006)."""
# ruff: noqa: F811

import io
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import settings
from app.core.auth import User, get_current_user
from app.main import app
from app.services import brands as brand_service
from app.services import generation_queue, generation_requests, generation_worker
from app.services import generations as generation_service
from app.services.generation_worker import clean_path_for
from app.services.preview import preview_path_for
from tests.fake_supabase import FakeStorageError
from tests.test_generation_worker import (  # noqa: F401
    BRAND_ID,
    OWNER,
    PRIVATE,
    _row,
    db,
    provider,
    worker,
)

LOGO_PATH = f"brands/{BRAND_ID}/logo.png"


def _logo() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (16, 16), (0, 0, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def logo(db):
    db.tables["brands"][0]["logo_path"] = LOGO_PATH
    db.bucket(settings.STORAGE_BUCKET)[LOGO_PATH] = _logo()


def _enqueue(logo_mode, key="key-1"):
    inputs = {"prompt": "A latte on a wooden table", "provider": "openai",
              "platform_preset": "instagram_post", "logo_mode": logo_mode}
    reservation = generation_requests.reserve(
        OWNER, key, generation_requests.fingerprint(brand_id=BRAND_ID, **inputs), brand_id=BRAND_ID,
        model="gpt-image-2", width=1080, height=1080, source="web", client_name=None, client_version=None,
        **inputs,
    )
    return reservation.generation_id


def _clean_objects(db):
    return {path for path in db.bucket(PRIVATE) if path.endswith(".clean.png")}


def _pixel(data: bytes, xy):
    with Image.open(io.BytesIO(data)) as img:
        return img.convert("RGB").getpixel(xy)


@pytest.mark.asyncio
@pytest.mark.parametrize("logo_mode", ["none", "prompt"])
async def test_an_unwatermarked_generation_uses_its_original_as_the_clean_image(db, provider, worker, logo, logo_mode):
    generation_id = _enqueue(logo_mode)

    await worker.run_once()

    row = _row(db, generation_id)
    assert row["status"] == "succeeded"
    assert (row["clean_image_available"], row["clean_image_path"]) == (True, None)
    assert _clean_objects(db) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("logo_mode", ["watermark", "both"])
async def test_a_watermarked_generation_keeps_a_private_copy_from_before_the_watermark(
    db, provider, worker, logo, logo_mode,
):
    generation_id = _enqueue(logo_mode)

    await worker.run_once()

    row = _row(db, generation_id)
    assert row["clean_image_path"] == clean_path_for(row["image_path"])
    assert row["clean_image_available"] is True
    stored = db.bucket(PRIVATE)
    corner = (1080 - 30, 1080 - 30)  # inside the watermark, at the bottom right
    assert _pixel(stored[row["image_path"]], corner) != (255, 0, 0)
    assert _pixel(stored[row["clean_image_path"]], corner) == (255, 0, 0)
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_a_failed_clean_copy_leaves_a_succeeded_reuse_only_generation(db, provider, worker, logo, caplog):
    caplog.set_level("INFO", logger="app.services.generation_worker")
    db.upload_errors_by_suffix[".clean.png"] = FakeStorageError("storage hiccup")
    generation_id = _enqueue("watermark")

    await worker.run_once()

    row = _row(db, generation_id)
    assert row["status"] == "succeeded"
    assert row["image_path"] in db.bucket(PRIVATE)
    assert (row["clean_image_available"], row["clean_image_path"]) == (False, None)
    assert _clean_objects(db) == set()
    assert provider.calls == 1
    assert "event=clean_copy_failed" in caplog.text


@pytest.mark.asyncio
async def test_deleting_the_generation_removes_its_clean_copy(db, provider, worker, logo):
    generation_id = _enqueue("watermark")
    await worker.run_once()

    generation_service.delete_generation(OWNER, BRAND_ID, generation_id)

    assert db.bucket(PRIVATE) == {}


@pytest.mark.asyncio
async def test_deleting_the_brand_removes_its_clean_copies(db, provider, worker, logo):
    _enqueue("watermark")
    await worker.run_once()

    brand_service.delete_brand(OWNER, BRAND_ID, "Acme Coffee")

    assert db.bucket(PRIVATE) == {}


def _age_cleanup(db):
    """Move every stamped cleanup entry past the wait before its second removal."""
    for entry in db.tables["generation_cleanup"]:
        if entry["files_removed_at"] is not None:
            entry["files_removed_at"] = (datetime.now(UTC) - timedelta(minutes=11)).isoformat()


@pytest.mark.asyncio
async def test_the_sweep_removes_clean_copies_left_by_deleted_generations(db, worker):
    generation_id = "20000000-0000-0000-0000-000000000001"
    leftover = f"brands/{BRAND_ID}/generations/{generation_id}"
    for suffix in (".png", ".preview.jpg", ".clean.png"):
        db.bucket(PRIVATE)[leftover + suffix] = b"x"
    db.tables["generation_cleanup"] = [
        {"generation_id": generation_id, "brand_id": BRAND_ID, "files_removed_at": None},
    ]

    await worker.sweep()

    assert db.bucket(PRIVATE) == {}
    assert db.tables["generation_cleanup"][0]["files_removed_at"] is not None
    await worker.sweep()
    assert len(db.tables["generation_cleanup"]) == 1  # kept until the wait has passed
    _age_cleanup(db)
    await worker.sweep()
    assert db.tables["generation_cleanup"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_after_upload", ["exits", "discard fails"])
async def test_a_clean_copy_landing_after_the_sweep_is_removed_by_a_later_sweep(
    db, provider, worker, logo, monkeypatch, worker_after_upload,
):
    generation_id = _enqueue("watermark")

    def deleted_while_uploading(bucket, path):
        if not path.endswith(".clean.png"):
            return
        # The upload is in flight: the Generation is deleted in its live Brand
        # and the sweep runs before the late write commits.
        generation_service.delete_generation(OWNER, BRAND_ID, generation_id)
        worker._sweep()
        assert _clean_objects(db) == set()
        if worker_after_upload == "discard fails":
            db.storage_remove_error = FakeStorageError("storage down")

    db.before_upload.append(deleted_while_uploading)
    discard = generation_worker._discard
    if worker_after_upload == "exits":
        monkeypatch.setattr(generation_worker, "_discard", lambda paths: None)

    await worker.run_once()

    assert _clean_objects(db) == {f"brands/{BRAND_ID}/generations/{generation_id}.clean.png"}
    db.storage_remove_error = None
    db.before_upload.clear()
    monkeypatch.setattr(generation_worker, "_discard", discard)
    _age_cleanup(db)
    await worker.sweep()

    assert db.bucket(PRIVATE) == {}
    assert db.tables["generation_cleanup"] == []


@pytest.mark.asyncio
async def test_a_generation_deleted_before_the_clean_upload_stores_no_copy(db, provider, worker, logo):
    generation_id = _enqueue("watermark")

    def deleted_after_the_original(bucket, path):
        if path.endswith(".preview.jpg"):
            generation_service.delete_generation(OWNER, BRAND_ID, generation_id)

    db.before_upload.append(deleted_after_the_original)

    await worker.run_once()

    assert _clean_objects(db) == set()
    assert db.bucket(PRIVATE) == {}


@pytest.mark.asyncio
async def test_the_sweep_removes_clean_copies_of_deleted_brands(db, worker):
    gone = "10000000-0000-0000-0000-0000000000ff"
    db.bucket(PRIVATE)[f"brands/{gone}/generations/g1.clean.png"] = b"x"
    kept = f"brands/{BRAND_ID}/generations/g2.clean.png"
    db.bucket(PRIVATE)[kept] = b"x"

    await worker.sweep()

    assert set(db.bucket(PRIVATE)) == {kept}


def _lose_the_lease_at_completion(db, monkeypatch, generation_id):
    """Another worker takes the lease just before this worker's completion arrives."""

    def lease_taken(*_args, **_kwargs):
        _row(db, generation_id)["lease_id"] = "30000000-0000-0000-0000-000000000099"
        return False

    monkeypatch.setattr(generation_queue, "complete", lease_taken)


async def _recover_and_sweep(db, worker, generation_id):
    """The other lease expires; recovery fails the dispatched Generation and the sweep runs."""
    _row(db, generation_id)["locked_until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    await worker.sweep()


@pytest.mark.asyncio
async def test_a_lost_lease_keeps_the_files_until_the_generation_is_final(db, provider, worker, logo, monkeypatch):
    generation_id = _enqueue("watermark")
    _lose_the_lease_at_completion(db, monkeypatch, generation_id)

    await worker.run_once()

    row = _row(db, generation_id)
    assert row["status"] == "processing"
    image_path = f"brands/{BRAND_ID}/generations/{generation_id}.png"
    assert {image_path, preview_path_for(image_path), clean_path_for(image_path)} <= set(db.bucket(PRIVATE))
    await _recover_and_sweep(db, worker, generation_id)
    assert _row(db, generation_id)["status"] == "failed"
    assert db.bucket(PRIVATE) == {}


@pytest.mark.asyncio
async def test_no_api_returns_or_signs_the_clean_copy(db, provider, worker, logo, monkeypatch):
    generation_id = _enqueue("watermark")
    await worker.run_once()
    clean_path = _row(db, generation_id)["clean_image_path"]
    monkeypatch.setitem(app.dependency_overrides, get_current_user,
                        lambda: User(id=OWNER, email="o@example.com"))
    client = TestClient(app)

    responses = [
        client.get(f"/brands/{BRAND_ID}/generations/{generation_id}"),
        client.get(f"/brands/{BRAND_ID}/generations"),
    ]

    for response in responses:
        assert response.status_code == 200
        assert "clean" not in response.text
    assert db.signed_urls
    assert all(path != clean_path and not path.endswith(".clean.png") for _bucket, path, _ in db.signed_urls)


@pytest.mark.asyncio
async def test_a_clean_copy_whose_reply_was_lost_is_removed_once_its_generation_is_final(
    db, provider, worker, logo, monkeypatch,
):
    generation_id = _enqueue("watermark")

    def stored_then_lost(bucket, path):
        if path.endswith(".clean.png"):
            db.bucket(bucket)[path] = b"stored before the reply was lost"
            raise FakeStorageError("timed out")

    db.before_upload.append(stored_then_lost)
    _lose_the_lease_at_completion(db, monkeypatch, generation_id)

    await worker.run_once()

    assert _row(db, generation_id)["status"] == "processing"
    assert len(_clean_objects(db)) == 1  # another lease holds the Generation
    await _recover_and_sweep(db, worker, generation_id)
    assert _row(db, generation_id)["status"] == "failed"
    assert db.bucket(PRIVATE) == {}


def _commit_then_lose_reply(monkeypatch):
    commit = generation_queue.complete

    def lost_reply(*args, **kwargs):
        assert commit(*args, **kwargs)
        raise ConnectionError("reply lost after commit")

    monkeypatch.setattr(generation_queue, "complete", lost_reply)


def _stored_files(db, row):
    return {row["image_path"], preview_path_for(row["image_path"]), row["clean_image_path"]}


@pytest.mark.asyncio
async def test_a_committed_completion_whose_reply_was_lost_keeps_its_files(db, provider, worker, logo, monkeypatch):
    _commit_then_lose_reply(monkeypatch)
    generation_id = _enqueue("watermark")

    await worker.run_once()

    row = _row(db, generation_id)
    assert row["status"] == "succeeded"
    assert row["clean_image_path"] == clean_path_for(row["image_path"])
    assert _stored_files(db, row) <= set(db.bucket(PRIVATE))
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_files_are_kept_while_a_sent_completion_s_outcome_cannot_be_read(
    db, provider, worker, logo, monkeypatch,
):
    _commit_then_lose_reply(monkeypatch)

    def unreadable(*_args):
        raise ConnectionError("database unreachable")

    monkeypatch.setattr(generation_worker, "_outcome", unreadable)
    generation_id = _enqueue("watermark")

    await worker.run_once()

    row = _row(db, generation_id)
    assert row["status"] == "succeeded"
    assert _stored_files(db, row) <= set(db.bucket(PRIVATE))
    assert provider.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("winner", ["completion", "failure"])
async def test_a_completion_still_running_when_its_retry_returns_false_keeps_its_files_until_settled(
    db, provider, worker, logo, monkeypatch, winner,
):
    commit = generation_queue.complete
    fail = generation_queue.fail
    pending = []

    def first_times_out_while_running(*args, **kwargs):
        if not pending:
            pending.append((args, kwargs))  # still running in the database
            raise TimeoutError("completion timed out")
        return False  # the retry finds the row held by the first completion

    def fail_waits_for_the_running_completion(*args, **kwargs):
        # The fenced failure updates the same row, so it runs after the
        # first completion settles.
        if winner == "completion" and pending:
            first_args, first_kwargs = pending.pop()
            assert commit(*first_args, **first_kwargs)
        return fail(*args, **kwargs)

    monkeypatch.setattr(generation_queue, "complete", first_times_out_while_running)
    monkeypatch.setattr(generation_queue, "fail", fail_waits_for_the_running_completion)
    generation_id = _enqueue("watermark")

    await worker.run_once()
    if winner == "completion" and pending:
        # Without settling first, the worker never sent the failure; the
        # first completion commits now anyway.
        first_args, first_kwargs = pending.pop()
        assert commit(*first_args, **first_kwargs)

    row = _row(db, generation_id)
    assert provider.calls == 1
    if winner == "completion":
        assert row["status"] == "succeeded"
        assert _stored_files(db, row) <= set(db.bucket(PRIVATE))
    else:
        assert row["status"] == "failed"
        assert db.bucket(PRIVATE) == {}
