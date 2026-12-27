"""Seam 2: the real migrations applied to a throwaway PostgreSQL database.

Set ``TEST_DATABASE_URL`` to a superuser DSN (for example a ``postgres:17``
service container). The session creates a fresh database, applies
``supabase_stubs.sql`` and then every file in ``supabase/migrations`` in order,
and drops the database afterwards. Without the variable these tests skip.
"""

import os
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

DSN = os.environ.get("TEST_DATABASE_URL")
HERE = Path(__file__).parent
MIGRATIONS = HERE.parents[2] / "supabase" / "migrations"
STUBS = HERE / "supabase_stubs.sql"


def pytest_collection_modifyitems(config, items):
    if DSN:
        return
    skip = pytest.mark.skip(reason="TEST_DATABASE_URL not set")
    for item in items:
        if Path(str(item.path)).is_relative_to(HERE):
            item.add_marker(skip)


@contextmanager
def _migrated_database(before: str | None = None):
    import psycopg

    name = f"basar_test_{uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = psycopg.conninfo.make_conninfo(DSN, dbname=name)
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(STUBS.read_text())
            for migration in sorted(MIGRATIONS.glob("*.sql")):
                if before is not None and migration.name.startswith(before):
                    break
                with conn.transaction():
                    conn.execute(migration.read_text())
        yield url
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def database_url():
    with _migrated_database() as url:
        yield url


@pytest.fixture
def db_before_provider_rate_limit():
    import psycopg

    with _migrated_database(before="00026") as url, psycopg.connect(url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def db_before_clean_copies():
    import psycopg

    with _migrated_database(before="00029") as url, psycopg.connect(url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def db_before_image_fingerprints():
    import psycopg

    with _migrated_database(before="00031") as url, psycopg.connect(url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def connect(database_url):
    """Open independent autocommit connections, closed after the test."""
    import psycopg

    opened = []

    def _connect():
        conn = psycopg.connect(database_url, autocommit=True)
        opened.append(conn)
        return conn

    yield _connect
    for conn in opened:
        conn.close()


@pytest.fixture
def db(connect):
    return connect()
