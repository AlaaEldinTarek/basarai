import pytest

from app.scripts.migrate_generations_to_private import migrate
from tests.fake_supabase import FakeStorageError, FakeSupabase, SimulatedCrash

PUBLIC = "brand-assets"
PRIVATE = "brand-generations"
BRAND = "10000000-0000-0000-0000-000000000001"
LOGO = f"brands/{BRAND}/logo.png"


def _path(n: int) -> str:
    return f"brands/{BRAND}/generations/20000000-0000-0000-0000-00000000000{n}.png"


@pytest.fixture
def fixture_buckets():
    """Three migrated-to-be originals, a failed generation and a logo."""
    db = FakeSupabase()
    db.tables["generations"] = [
        {"id": f"20000000-0000-0000-0000-00000000000{n}", "image_path": _path(n)}
        for n in (1, 2, 3)
    ] + [{"id": "20000000-0000-0000-0000-000000000009", "image_path": None}]
    for n in (1, 2, 3):
        db.bucket(PUBLIC)[_path(n)] = f"original-{n}".encode() * 100
    db.bucket(PUBLIC)[LOGO] = b"logo"
    return db


def _originals():
    return {_path(n): f"original-{n}".encode() * 100 for n in (1, 2, 3)}


def _run(db, **kwargs):
    return migrate(db, public_bucket=PUBLIC, private_bucket=PRIVATE, page_size=2, **kwargs)


def test_moves_every_original_to_the_private_bucket_and_keeps_logos_public(fixture_buckets):
    report = _run(fixture_buckets)

    assert fixture_buckets.bucket(PRIVATE) == _originals()
    assert fixture_buckets.bucket(PUBLIC) == {LOGO: b"logo"}
    assert (report.moved, report.already_private, report.failed) == (3, 0, [])


def test_copy_only_leaves_public_copies_in_place(fixture_buckets):
    _run(fixture_buckets, copy_only=True)

    assert fixture_buckets.bucket(PRIVATE) == _originals()
    assert set(fixture_buckets.bucket(PUBLIC)) == {LOGO, *_originals()}


def test_rerun_after_success_changes_nothing(fixture_buckets):
    _run(fixture_buckets)

    report = _run(fixture_buckets)

    assert fixture_buckets.bucket(PRIVATE) == _originals()
    assert fixture_buckets.bucket(PUBLIC) == {LOGO: b"logo"}
    assert (report.moved, report.already_private) == (0, 3)


def test_a_copy_that_does_not_verify_keeps_the_public_original(fixture_buckets, monkeypatch):
    real_upload = type(fixture_buckets.storage.from_(PRIVATE)).upload

    def truncating_upload(self, path, data, options=None):
        return real_upload(self, path, data[:-1], options)

    monkeypatch.setattr(type(fixture_buckets.storage.from_(PRIVATE)), "upload", truncating_upload)

    report = _run(fixture_buckets)

    assert set(report.failed) == set(_originals())
    assert set(fixture_buckets.bucket(PUBLIC)) == {LOGO, *_originals()}


def test_original_missing_everywhere_is_reported_not_fatal(fixture_buckets):
    del fixture_buckets.bucket(PUBLIC)[_path(2)]

    report = _run(fixture_buckets)

    assert report.missing == [_path(2)]
    assert set(fixture_buckets.bucket(PRIVATE)) == {_path(1), _path(3)}


def test_storage_error_on_one_original_does_not_stop_the_rest(fixture_buckets):
    fixture_buckets.upload_errors_by_suffix[_path(1)] = FakeStorageError("bucket busy")

    report = _run(fixture_buckets)

    assert report.failed == [_path(1)]
    assert _path(1) in fixture_buckets.bucket(PUBLIC)
    assert set(fixture_buckets.bucket(PRIVATE)) == {_path(2), _path(3)}


@pytest.mark.parametrize("crash_after", range(0, 40, 3))
def test_interrupted_run_then_rerun_loses_nothing(fixture_buckets, crash_after):
    fixture_buckets.storage_calls_until_crash = crash_after
    try:
        _run(fixture_buckets)
    except SimulatedCrash:
        pass

    # Nothing is ever lost mid-run: each original is in at least one bucket intact.
    for path, data in _originals().items():
        assert data in (
            fixture_buckets.bucket(PUBLIC).get(path),
            fixture_buckets.bucket(PRIVATE).get(path),
        )

    fixture_buckets.storage_calls_until_crash = None
    report = _run(fixture_buckets)

    assert fixture_buckets.bucket(PRIVATE) == _originals()
    assert fixture_buckets.bucket(PUBLIC) == {LOGO: b"logo"}
    assert report.failed == []


@pytest.mark.parametrize("target", [PUBLIC, "other-public", "", " " + PUBLIC])
def test_unsafe_destination_aborts_before_copy_or_removal(fixture_buckets, target):
    with pytest.raises(ValueError):
        migrate(fixture_buckets, public_bucket=PUBLIC, private_bucket=target)
    assert fixture_buckets.bucket(PUBLIC) == {**_originals(), LOGO: b"logo"}
    assert not fixture_buckets.bucket(PRIVATE)
