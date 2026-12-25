"""Clean images for Variation and Edit in PostgreSQL (#39, ADR 0006)."""

import pytest

from tests.db.conftest import MIGRATIONS
from tests.db.test_generation_queue_db import (
    _claim,
    _clear_queue,
    _complete,
    _dispatch,
    _enqueue,
    _fail,
    _generation,
    _request_state,
    _user_and_brand,
)


def _finished_job(db, user, brand, logo_mode="none"):
    generation_id = _enqueue(db, user, brand)
    db.execute("update generations set logo_mode = %s where id = %s", (logo_mode, generation_id))
    job = _claim(db)
    assert job["id"] == generation_id and _dispatch(db, job)
    return job


def _complete_with(db, job, clean_path=None, available=False):
    image_path = f"brands/{job['brand_id']}/generations/{job['id']}.png"
    return db.execute(
        "select complete_generation(%s, %s, %s, null, 'req_1', %s, %s)",
        (job["id"], job["lease_id"], image_path, clean_path, available),
    ).fetchone()[0]


def _clean_path(job):
    return f"brands/{job['brand_id']}/generations/{job['id']}.clean.png"


def test_completion_records_the_clean_copy(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand, "watermark")

    assert _complete_with(db, job, _clean_path(job), True)

    row = _generation(db, job["id"])
    assert (row["status"], row["clean_image_path"], row["clean_image_available"]) == (
        "succeeded", _clean_path(job), True)
    assert _request_state(db, job["id"]) == "succeeded"


def test_completion_records_an_unwatermarked_original_as_clean(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand)

    assert _complete_with(db, job, None, True)

    row = _generation(db, job["id"])
    assert (row["clean_image_path"], row["clean_image_available"]) == (None, True)


@pytest.mark.parametrize("complete", ["failed copy", "legacy call"])
def test_a_completion_without_a_clean_image_is_reuse_only(db, complete):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand, "watermark")

    assert _complete_with(db, job) if complete == "failed copy" else _complete(db, job)

    row = _generation(db, job["id"])
    assert (row["status"], row["clean_image_path"], row["clean_image_available"]) == ("succeeded", None, False)


def test_the_clean_copy_must_be_the_generation_s_own_path(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand, "watermark")

    with pytest.raises(Exception, match="chk_generations_clean_image_path_format"):
        _complete_with(db, job, f"brands/{brand}/logo.png", True)


def test_only_a_succeeded_generation_has_a_clean_image(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand)
    assert _fail(db, job)

    with pytest.raises(Exception, match="chk_generations_clean_image"):
        db.execute("update generations set clean_image_available = true where id = %s", (job["id"],))


def test_deleting_the_brand_schedules_cleanup_of_its_clean_copies(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand, "watermark")
    _complete_with(db, job, _clean_path(job), True)

    db.execute("delete from brands where id = %s", (brand,))

    assert db.execute(
        "select brand_id from generation_cleanup where generation_id = %s", (job["id"],)
    ).fetchone() == (brand,)


def test_generations_made_before_the_migration_keep_their_images_and_get_no_copy(db_before_clean_copies):
    db = db_before_clean_copies
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    made = {}
    for logo_mode in ("none", "prompt", "watermark", "both"):
        job = _finished_job(db, user, brand, logo_mode)
        assert _complete(db, job)
        made[logo_mode] = job["id"]
    failed = _finished_job(db, user, brand)
    assert _fail(db, failed)
    queued = _enqueue(db, user, brand)
    before = {gid: _generation(db, gid) for gid in [*made.values(), failed["id"], queued]}

    with db.transaction():
        db.execute((MIGRATIONS / "00029_clean_copies.sql").read_text())

    available = {mode: _generation(db, gid)["clean_image_available"] for mode, gid in made.items()}
    assert available == {"none": True, "prompt": True, "watermark": False, "both": False}
    for gid, old in before.items():
        row = _generation(db, gid)
        assert row["clean_image_path"] is None
        for field in ("status", "image_path", "preview_path", "logo_mode", "completed_at"):
            assert row[field] == old[field]
    assert not _generation(db, failed["id"])["clean_image_available"]
    assert not _generation(db, queued)["clean_image_available"]


@pytest.mark.parametrize("logo_mode", ["none", "prompt"])
def test_an_old_worker_s_unwatermarked_completion_stays_clean(db, logo_mode):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand, logo_mode)

    assert _complete(db, job)

    assert _generation(db, job["id"])["clean_image_available"] is True


def test_a_new_worker_s_explicit_reuse_only_completion_is_kept(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand, "none")

    assert _complete_with(db, job, None, False)

    assert _generation(db, job["id"])["clean_image_available"] is False


def _cleanup_entry(db, generation_id):
    return db.execute(
        "select files_removed_at from generation_cleanup where generation_id = %s", (generation_id,)
    ).fetchone()


def _due(db):
    return [row[0] for row in db.execute("select generation_id from due_generation_cleanup(100)").fetchall()]


def test_a_cleanup_entry_is_cleared_only_by_a_second_removal_after_the_wait(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    job = _finished_job(db, user, brand, "watermark")
    _complete_with(db, job, _clean_path(job), True)
    db.execute("delete from generations where id = %s", (job["id"],))
    assert _cleanup_entry(db, job["id"]) == (None,)
    assert job["id"] in _due(db)

    db.execute("select record_generation_cleanup(%s)", (job["id"],))
    stamped = _cleanup_entry(db, job["id"])[0]
    assert stamped is not None
    assert job["id"] not in _due(db)

    db.execute("select record_generation_cleanup(%s)", (job["id"],))
    assert _cleanup_entry(db, job["id"]) == (stamped,)  # too soon: kept, stamp unchanged

    db.execute(
        "update generation_cleanup set files_removed_at = now() - interval '11 minutes' where generation_id = %s",
        (job["id"],),
    )
    assert job["id"] in _due(db)
    db.execute("select record_generation_cleanup(%s)", (job["id"],))
    assert _cleanup_entry(db, job["id"]) is None


def test_only_the_service_role_runs_the_cleanup_functions(db):
    for function in ("due_generation_cleanup(integer)", "record_generation_cleanup(uuid)"):
        for role in ("anon", "authenticated", "service_role"):
            allowed = db.execute("select has_function_privilege(%s, %s, 'execute')", (role, function)).fetchone()[0]
            assert allowed is (role == "service_role")
