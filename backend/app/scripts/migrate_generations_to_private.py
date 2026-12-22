"""Move generated originals from the public bucket into the private one (ADR 0003).

For every Generation with a stored image: copy the original into the private
bucket, read the copy back and compare size and SHA-256, and only then remove
the public copy. Safe to re-run at any point, including after an interrupted
run: an original is only removed from the public bucket once an identical
private copy is confirmed.

Usage (from backend/, with backend/.env pointing at the target project):

    python -m app.scripts.migrate_generations_to_private --copy-only   # before deploy
    python -m app.scripts.migrate_generations_to_private               # after deploy
"""

import argparse
import hashlib
import logging
import sys
from dataclasses import dataclass, field

from storage3.exceptions import StorageException

from app.services.generations import is_missing_object_error

logger = logging.getLogger(__name__)

PAGE_SIZE = 500


@dataclass
class MigrationReport:
    moved: int = 0
    copied_only: int = 0
    already_private: int = 0
    missing: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _digest(data: bytes) -> tuple[int, str]:
    return len(data), hashlib.sha256(data).hexdigest()


def _download_or_none(bucket, path: str) -> bytes | None:
    try:
        return bucket.download(path)
    except StorageException as exc:
        if is_missing_object_error(exc):
            return None
        raise


def _image_paths(client, page_size: int):
    last_id = ""
    while True:
        query = (
            client.table("generations")
            .select("id, image_path")
            .not_.is_("image_path", "null")
        )
        if last_id:
            query = query.gt("id", last_id)
        rows = query.order("id").limit(page_size).execute().data or []
        for row in rows:
            yield row["image_path"]
        if len(rows) < page_size:
            return
        last_id = rows[-1]["id"]


def _migrate_one(public, private, path: str, copy_only: bool, report: MigrationReport) -> None:
    original = _download_or_none(public, path)
    if original is None:
        if _download_or_none(private, path) is not None:
            report.already_private += 1
        else:
            logger.warning("original missing in both buckets path=%s", path)
            report.missing.append(path)
        return

    expected = _digest(original)
    existing = _download_or_none(private, path)
    if existing is None or _digest(existing) != expected:
        private.upload(path, original, {"content-type": "image/png", "upsert": "true"})
        copy = _download_or_none(private, path)
        if copy is None or _digest(copy) != expected:
            logger.error("private copy did not verify path=%s", path)
            report.failed.append(path)
            return

    if copy_only:
        report.copied_only += 1
        return
    public.remove([path])
    report.moved += 1


def migrate(
    client,
    *,
    public_bucket: str,
    private_bucket: str,
    copy_only: bool = False,
    page_size: int = PAGE_SIZE,
) -> MigrationReport:
    if not public_bucket.strip() or not private_bucket.strip() or public_bucket.strip() == private_bucket.strip():
        raise ValueError("Source and destination must be distinct, nonempty buckets")
    destination = client.storage.get_bucket(private_bucket)
    if destination.id != private_bucket or destination.public is not False:
        raise ValueError("Generation destination must be a verified private bucket")
    public = client.storage.from_(public_bucket)
    private = client.storage.from_(private_bucket)
    report = MigrationReport()
    for path in _image_paths(client, page_size):
        try:
            _migrate_one(public, private, path, copy_only, report)
        except StorageException as exc:
            logger.error("storage error path=%s error=%s", path, exc)
            report.failed.append(path)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--copy-only",
        action="store_true",
        help="copy and verify, but keep the public originals",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from app.config import settings
    from app.core.supabase import get_service_client

    report = migrate(
        get_service_client(),
        public_bucket=settings.STORAGE_BUCKET,
        private_bucket=settings.GENERATIONS_BUCKET,
        copy_only=args.copy_only,
    )
    logger.info(
        "done moved=%d copied_only=%d already_private=%d missing=%d failed=%d",
        report.moved, report.copied_only, report.already_private,
        len(report.missing), len(report.failed),
    )
    return 1 if report.failed or report.missing else 0


if __name__ == "__main__":
    sys.exit(main())
