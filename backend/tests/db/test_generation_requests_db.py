"""Generation Requests in PostgreSQL: reservation, replay, conflict and retention."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

FINGERPRINT = "a" * 64
OTHER_FINGERPRINT = "b" * 64


def _user_and_brand(db):
    user_id = db.execute(
        "INSERT INTO profiles (clerk_user_id) VALUES (%s) RETURNING user_id",
        (f"user_{uuid4().hex}",),
    ).fetchone()[0]
    brand_id = db.execute(
        "INSERT INTO brands (owner_user_id, name) VALUES (%s, %s) RETURNING id",
        (user_id, f"Brand {uuid4().hex[:8]}"),
    ).fetchone()[0]
    return user_id, brand_id


def _reserve(conn, user_id, brand_id, key, fingerprint=FINGERPRINT, source="web"):
    return conn.execute(
        """
        SELECT outcome, request_id, generation_id, state
        FROM reserve_generation_request(
          p_user_id => %s, p_idempotency_key => %s, p_fingerprint => %s,
          p_brand_id => %s, p_prompt => %s, p_provider => %s, p_model => %s,
          p_platform_preset => %s, p_width => %s, p_height => %s, p_logo_mode => %s,
          p_source => %s, p_client_name => %s, p_client_version => %s)
        """,
        (
            user_id, key, fingerprint, brand_id, "A cosy coffee shop", "openai",
            "gpt-image-2", "instagram_post", 1080, 1080, "none", source, None, None,
        ),
    ).fetchone()


def _finish(db, request_id, state, finished_days_ago=0):
    db.execute(
        "UPDATE generation_requests SET state = %s,"
        " finished_at = now() - make_interval(days => %s) WHERE id = %s",
        (state, finished_days_ago, request_id),
    )


def _count(db, sql, *params):
    return db.execute(sql, params).fetchone()[0]


def test_concurrent_requests_with_the_same_key_create_exactly_one_generation(db, connect):
    user_id, brand_id = _user_and_brand(db)
    workers = 8
    barrier = Barrier(workers)

    def attempt(_):
        conn = connect()
        barrier.wait()
        return _reserve(conn, user_id, brand_id, "key-1")

    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(attempt, range(workers)))

    outcomes = sorted(r[0] for r in results)
    assert outcomes == ["replay"] * (workers - 1) + ["reserved"]
    assert len({r[2] for r in results}) == 1
    assert _count(db, "SELECT count(*) FROM generations WHERE brand_id = %s", brand_id) == 1
    assert _count(db, "SELECT count(*) FROM generation_requests WHERE user_id = %s", user_id) == 1


def test_reused_key_with_different_inputs_is_a_conflict_and_creates_nothing(db):
    user_id, brand_id = _user_and_brand(db)
    first = _reserve(db, user_id, brand_id, "key-1")

    second = _reserve(db, user_id, brand_id, "key-1", fingerprint=OTHER_FINGERPRINT)

    assert second[0] == "conflict"
    assert second[2] == first[2]
    assert _count(db, "SELECT count(*) FROM generations WHERE brand_id = %s", brand_id) == 1


def test_the_same_key_is_independent_per_user(db):
    user_a, brand_a = _user_and_brand(db)
    user_b, brand_b = _user_and_brand(db)

    assert _reserve(db, user_a, brand_a, "shared")[0] == "reserved"
    assert _reserve(db, user_b, brand_b, "shared")[0] == "reserved"


def test_reservation_records_the_generation_source_and_leaves_the_prompt_out(db):
    user_id, brand_id = _user_and_brand(db)
    _outcome, _request_id, generation_id, state = _reserve(db, user_id, brand_id, "key-1", source="mcp")

    source = db.execute("SELECT source FROM generations WHERE id = %s", (generation_id,)).fetchone()[0]
    columns = {
        r[0]
        for r in db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'generation_requests'"
        )
    }
    assert source == "mcp"
    assert state == "pending"
    assert "prompt" not in columns


def test_generations_without_a_source_default_to_unknown(db):
    _user_id, brand_id = _user_and_brand(db)

    source = db.execute(
        "INSERT INTO generations (brand_id, prompt, provider, model, platform_preset, width, height)"
        " VALUES (%s, 'Legacy row', 'openai', 'gpt-image-2', 'instagram_post', 1080, 1080)"
        " RETURNING source",
        (brand_id,),
    ).fetchone()[0]

    assert source == "unknown"


def test_replay_after_deleting_the_generation_creates_no_new_work(db):
    user_id, brand_id = _user_and_brand(db)
    _o, request_id, generation_id, _s = _reserve(db, user_id, brand_id, "key-1")
    _finish(db, request_id, "succeeded")
    db.execute("DELETE FROM generations WHERE id = %s", (generation_id,))

    replay = _reserve(db, user_id, brand_id, "key-1")

    assert replay[0] == "replay"
    assert replay[2] == generation_id
    assert _count(db, "SELECT count(*) FROM generations WHERE brand_id = %s", brand_id) == 0


def test_request_survives_deletion_of_its_brand(db):
    user_id, brand_id = _user_and_brand(db)
    _o, request_id, generation_id, _s = _reserve(db, user_id, brand_id, "key-1")
    db.execute("DELETE FROM brands WHERE id = %s", (brand_id,))

    replay = _reserve(db, user_id, brand_id, "key-1")

    assert replay[0] == "replay"
    assert replay[1] == request_id
    assert _count(db, "SELECT count(*) FROM generations WHERE id = %s", generation_id) == 0


def test_purge_removes_only_final_requests_older_than_thirty_days(db):
    user_id, brand_id = _user_and_brand(db)
    old_done = _reserve(db, user_id, brand_id, "old-done")[1]
    old_failed = _reserve(db, user_id, brand_id, "old-failed")[1]
    recent_done = _reserve(db, user_id, brand_id, "recent-done")[1]
    unfinished = _reserve(db, user_id, brand_id, "unfinished")[1]
    _finish(db, old_done, "succeeded", finished_days_ago=31)
    _finish(db, old_failed, "failed", finished_days_ago=31)
    _finish(db, recent_done, "succeeded", finished_days_ago=29)
    db.execute(
        "UPDATE generation_requests SET created_at = now() - interval '90 days' WHERE id = %s",
        (unfinished,),
    )

    purged = db.execute("SELECT purge_generation_requests()").fetchone()[0]

    remaining = {
        r[0] for r in db.execute("SELECT id FROM generation_requests WHERE user_id = %s", (user_id,))
    }
    assert purged >= 2
    assert remaining == {recent_done, unfinished}


def test_a_key_past_its_retention_window_starts_a_new_request(db):
    user_id, brand_id = _user_and_brand(db)
    first = _reserve(db, user_id, brand_id, "key-1")
    _finish(db, first[1], "succeeded", finished_days_ago=31)

    again = _reserve(db, user_id, brand_id, "key-1", fingerprint=OTHER_FINGERPRINT)

    assert again[0] == "reserved"
    assert again[2] != first[2]


def test_an_unfinished_request_keeps_its_key_however_old(db):
    user_id, brand_id = _user_and_brand(db)
    first = _reserve(db, user_id, brand_id, "key-1")
    db.execute(
        "UPDATE generation_requests SET created_at = now() - interval '90 days' WHERE id = %s",
        (first[1],),
    )

    assert _reserve(db, user_id, brand_id, "key-1")[0] == "replay"
