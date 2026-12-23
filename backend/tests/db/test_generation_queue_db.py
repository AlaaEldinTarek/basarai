"""The Generation queue in PostgreSQL: claim, lease, dispatch, completion, recovery."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from tests.db.conftest import MIGRATIONS

LEASE_SECONDS = 60


def test_legacy_provider_rate_limit_records_become_uncertain(db_before_provider_rate_limit):
    db = db_before_provider_rate_limit
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    legacy_id = _enqueue(db, user, brand)
    job = _claim(db)
    assert job["id"] == legacy_id and _dispatch(db, job)
    assert _fail(db, job, "RATE_LIMITED")
    unrelated_id = _enqueue(db, user, brand)
    job = _claim(db)
    assert job["id"] == unrelated_id and _dispatch(db, job)
    assert _fail(db, job, "CONTENT_POLICY")
    undispatched_id = _enqueue(db, user, brand)
    job = _claim(db)
    assert job["id"] == undispatched_id and _fail(db, job, "RATE_LIMITED")
    before = _generation(db, legacy_id)
    request_before = _request_state(db, legacy_id)
    migration = MIGRATIONS / "00026_provider_rate_limit.sql"
    with db.transaction():
        db.execute(migration.read_text())
    after = _generation(db, legacy_id)
    assert after["error_code"] == "PROVIDER_OUTCOME_UNKNOWN"
    assert after["provider_rate_limited"] is True
    assert "Agent Allowance" in after["error_message"] and "may have been charged" in after["error_message"]
    for field in ("status", "prompt", "image_path", "dispatched_at", "completed_at"):
        assert after[field] == before[field]
    assert _request_state(db, legacy_id) == request_before
    assert _generation(db, unrelated_id)["error_code"] == "CONTENT_POLICY"
    assert _generation(db, undispatched_id)["error_code"] == "RATE_LIMITED"
    assert not _generation(db, unrelated_id)["provider_rate_limited"]
    assert not _generation(db, undispatched_id)["provider_rate_limited"]


def test_provider_rate_limit_cause_is_stored_atomically_with_failure(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    gid = _enqueue(db, user, brand)
    job = _claim(db)
    assert job["id"] == gid and _dispatch(db, job)
    assert db.execute(
        "select fail_generation(%s, %s, %s, %s, null, true)",
        (gid, job["lease_id"], "PROVIDER_OUTCOME_UNKNOWN", "Reworded message"),
    ).fetchone()[0]
    row = _generation(db, gid)
    assert row["status"] == "failed" and row["provider_rate_limited"]
    assert row["error_message"] == "Reworded message"
    assert _request_state(db, gid) == "failed"


def _user_and_brand(db):
    user_id = db.execute(
        "INSERT INTO profiles (clerk_user_id) VALUES (%s) RETURNING user_id",
        (f"user_{uuid4().hex}",),
    ).fetchone()[0]
    brand_id = db.execute(
        "INSERT INTO brands (owner_user_id, name) VALUES (%s, %s) RETURNING id",
        (user_id, f"Brand {uuid4().hex[:8]}"),
    ).fetchone()[0]
    db.execute(
        "insert into provider_keys(brand_id,provider,vault_secret_id) values (%s,'openai',gen_random_uuid())",
        (brand_id,),
    )
    return user_id, brand_id


def _enqueue(db, user_id, brand_id, source="web", waited_seconds=0):
    """A queued Generation, reserved the way the app reserves one."""
    row = db.execute(
        """
        SELECT request_id, generation_id FROM reserve_generation_request(
          p_user_id => %s, p_idempotency_key => %s, p_fingerprint => %s,
          p_brand_id => %s, p_prompt => 'A cosy coffee shop', p_provider => 'openai',
          p_model => 'gpt-image-2', p_platform_preset => 'instagram_post', p_width => 1080,
          p_height => 1080, p_logo_mode => 'none', p_source => %s)
        """,
        (user_id, uuid4().hex, "a" * 64, brand_id, source),
    ).fetchone()
    if waited_seconds:
        db.execute(
            "UPDATE generations SET created_at = now() - make_interval(secs => %s) WHERE id = %s",
            (waited_seconds, row[1]),
        )
    return row[1]


def _claim(conn, worker="w1", concurrency=6, reserved=2, agent_max_wait=60):
    """Claimed job as a dict, or None when nothing can be claimed."""
    cur = conn.execute(
        """
        SELECT * FROM claim_generation(
          p_worker_id => %s, p_lease_seconds => %s, p_concurrency => %s,
          p_web_reserved_slots => %s, p_agent_max_wait_seconds => %s)
        """,
        (worker, LEASE_SECONDS, concurrency, reserved, agent_max_wait),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return dict(zip([c.name for c in cur.description], row, strict=True))


def _generation(db, generation_id):
    cur = db.execute("SELECT * FROM generations WHERE id = %s", (generation_id,))
    row = cur.fetchone()
    if row is None:
        return None
    return dict(zip([c.name for c in cur.description], row, strict=True))


def _request_state(db, generation_id):
    return db.execute(
        "SELECT state FROM generation_requests WHERE generation_id = %s", (generation_id,)
    ).fetchone()[0]


def _dispatch(conn, job):
    key = conn.execute(
        "SELECT id,vault_secret_id FROM provider_keys WHERE brand_id=%s AND is_active", (job["brand_id"],)
    ).fetchone() or (None,None)
    return conn.execute(
        "SELECT mark_generation_dispatched(%s, %s, %s, %s)", (job["id"], job["lease_id"], *key)
    ).fetchone()[0]


def _complete(conn, job, provider_request_id="req_1"):
    image_path = f"brands/{job['brand_id']}/generations/{job['id']}.png"
    return conn.execute(
        "SELECT complete_generation(%s, %s, %s, %s, %s)",
        (job["id"], job["lease_id"], image_path, None, provider_request_id),
    ).fetchone()[0]


def _fail(conn, job, code="CONTENT_POLICY"):
    return conn.execute(
        "SELECT fail_generation(%s, %s, %s, %s)",
        (job["id"], job["lease_id"], code, "Refused by policy"),
    ).fetchone()[0]


def _expire_lease(db, generation_id):
    db.execute(
        "UPDATE generations SET locked_until = now() - interval '1 second' WHERE id = %s",
        (generation_id,),
    )


def _recover(db):
    cur = db.execute("SELECT * FROM recover_expired_generations()")
    return [dict(zip([c.name for c in cur.description], r, strict=True)) for r in cur.fetchall()]


def _clear_queue(db):
    """Other tests share the database; start each capacity test with an empty queue."""
    db.execute("DELETE FROM generations WHERE status IN ('pending', 'processing')")


# --- claim ---------------------------------------------------------------


def test_claim_moves_a_pending_job_to_processing_under_a_new_lease(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)

    job = _claim(db)

    row = _generation(db, generation_id)
    assert job["id"] == generation_id
    assert job["prompt"] == "A cosy coffee shop"
    assert row["status"] == "processing"
    assert row["lease_id"] == job["lease_id"] is not None
    assert row["attempt_count"] == 1
    assert row["dispatched_at"] is None
    assert row["locked_until"] is not None
    assert _claim(db) is None


def test_competing_workers_never_claim_the_same_job(db, connect):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    queued = {_enqueue(db, user_id, brand_id) for _ in range(5)}
    workers = 8
    barrier = Barrier(workers)

    def attempt(i):
        conn = connect()
        barrier.wait()
        return _claim(conn, worker=f"container-{i}")

    with ThreadPoolExecutor(workers) as pool:
        claimed = [job for job in pool.map(attempt, range(workers)) if job]

    assert sorted(job["id"] for job in claimed) == sorted(queued)
    assert len({job["lease_id"] for job in claimed}) == 5


def test_each_claim_of_the_same_job_gets_a_fresh_lease(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    first = _claim(db)
    _expire_lease(db, generation_id)
    _recover(db)

    second = _claim(db)

    assert second["id"] == first["id"]
    assert second["lease_id"] != first["lease_id"]
    assert _generation(db, generation_id)["attempt_count"] == 2


# --- capacity and priority ---------------------------------------------------


def test_waiting_web_jobs_are_claimed_before_older_agent_jobs(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    agent_job = _enqueue(db, user_id, brand_id, source="mcp", waited_seconds=10)
    web_job = _enqueue(db, user_id, brand_id, source="web")

    assert _claim(db)["id"] == web_job
    assert _claim(db)["id"] == agent_job


def test_a_worker_never_runs_more_jobs_than_its_concurrency(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    for _ in range(4):
        _enqueue(db, user_id, brand_id, source="web")

    claimed = [_claim(db, worker="w1", concurrency=3, reserved=1) for _ in range(4)]

    assert [job is not None for job in claimed] == [True, True, True, False]
    # The limit is per worker container: another container can still claim.
    assert _claim(db, worker="w2", concurrency=3, reserved=1) is not None


def test_agent_jobs_never_take_the_slots_reserved_for_web(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    for _ in range(6):
        _enqueue(db, user_id, brand_id, source="mcp")

    claimed = [_claim(db, concurrency=6, reserved=2) for _ in range(6)]
    assert [job is not None for job in claimed] == [True] * 4 + [False] * 2

    web_job = _enqueue(db, user_id, brand_id, source="web")
    assert _claim(db, concurrency=6, reserved=2)["id"] == web_job


def test_agent_jobs_may_use_every_slot_web_is_not_using(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    for _ in range(2):
        _enqueue(db, user_id, brand_id, source="web")
    for _ in range(3):
        _enqueue(db, user_id, brand_id, source="mcp")

    sources = [_claim(db, concurrency=6, reserved=2)["source"] for _ in range(4)]

    assert sources == ["web", "web", "mcp", "mcp"]
    assert _claim(db, concurrency=6, reserved=2) is None


def test_a_long_waiting_agent_job_is_not_starved_by_a_steady_web_load(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    running_web = []
    for _ in range(6):
        _enqueue(db, user_id, brand_id, source="web")
        running_web.append(_claim(db, concurrency=6, reserved=2))
    agent_job = _enqueue(db, user_id, brand_id, source="mcp", waited_seconds=120)

    # Web keeps arriving; each finished web job frees one slot.
    for job in running_web:
        _enqueue(db, user_id, brand_id, source="web")
        _dispatch(db, job)
        _complete(db, job)
        claimed = _claim(db, concurrency=6, reserved=2, agent_max_wait=60)
        if claimed is not None and claimed["id"] == agent_job:
            break
    else:
        raise AssertionError("agent job was starved by web jobs")


# --- lease, dispatch and completion -----------------------------------------


def test_dispatch_marker_is_committed_under_the_current_lease(db, connect):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    job = _claim(db)

    assert _dispatch(db, job) is True

    # Visible to an independent connection, i.e. committed.
    assert _generation(connect(), generation_id)["dispatched_at"] is not None
    assert _dispatch(db, job) is False


def test_a_stale_lease_can_neither_dispatch_nor_complete(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    stale = _claim(db)
    _expire_lease(db, generation_id)
    _recover(db)
    current = _claim(db)

    assert _dispatch(db, stale) is False
    assert _dispatch(db, current) is True
    assert _complete(db, stale) is False
    assert _fail(db, stale) is False
    assert _generation(db, generation_id)["status"] == "processing"
    assert _complete(db, current) is True


def test_an_expired_lease_cannot_dispatch(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    job = _claim(db)
    _expire_lease(db, generation_id)

    assert _dispatch(db, job) is False


def test_heartbeat_extends_only_the_current_lease(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    job = _claim(db)
    _expire_lease(db, generation_id)

    renewed = db.execute(
        "SELECT heartbeat_generation(%s, %s, %s)", (job["id"], job["lease_id"], LEASE_SECONDS)
    ).fetchone()[0]
    stale = db.execute(
        "SELECT heartbeat_generation(%s, %s, %s)", (job["id"], uuid4(), LEASE_SECONDS)
    ).fetchone()[0]

    assert (renewed, stale) == (True, False)
    assert _dispatch(db, job) is True


def test_completion_succeeds_the_generation_and_finishes_its_request(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    job = _claim(db)
    _dispatch(db, job)

    assert _complete(db, job, provider_request_id="req_42") is True

    row = _generation(db, generation_id)
    assert row["status"] == "succeeded"
    assert row["provider_request_id"] == "req_42"
    assert row["image_path"].endswith(f"{generation_id}.png")
    assert row["lease_id"] is None
    assert _request_state(db, generation_id) == "succeeded"


def test_failure_records_the_code_and_finishes_its_request(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    job = _claim(db)

    assert _fail(db, job, code="NO_ACTIVE_KEY") is True

    row = _generation(db, generation_id)
    assert (row["status"], row["error_code"]) == ("failed", "NO_ACTIVE_KEY")
    assert _request_state(db, generation_id) == "failed"


# --- recovery ------------------------------------------------------------


def test_expired_job_without_a_marker_goes_back_to_pending(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    _claim(db)
    _expire_lease(db, generation_id)

    recovered = _recover(db)

    assert recovered == [{"generation_id": generation_id, "outcome": "requeued"}]
    row = _generation(db, generation_id)
    assert (row["status"], row["lease_id"]) == ("pending", None)
    assert _request_state(db, generation_id) == "pending"


def test_expired_job_without_a_marker_fails_after_three_attempts(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    outcomes = []
    for _ in range(3):
        assert _claim(db) is not None
        _expire_lease(db, generation_id)
        outcomes += [r["outcome"] for r in _recover(db)]

    assert outcomes == ["requeued", "requeued", "failed"]
    row = _generation(db, generation_id)
    assert (row["status"], row["error_code"]) == ("failed", "WORKER_INTERRUPTED")
    assert _request_state(db, generation_id) == "failed"
    assert _claim(db) is None


def test_expired_job_with_a_marker_is_an_uncertain_outcome_and_never_retried(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    job = _claim(db)
    _dispatch(db, job)
    _expire_lease(db, generation_id)

    recovered = _recover(db)

    assert recovered == [{"generation_id": generation_id, "outcome": "uncertain"}]
    row = _generation(db, generation_id)
    assert (row["status"], row["error_code"]) == ("failed", "PROVIDER_OUTCOME_UNKNOWN")
    assert _request_state(db, generation_id) == "failed"
    assert _claim(db) is None
    assert _complete(db, job) is False


def test_live_leases_are_left_alone_by_recovery(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    _claim(db)

    assert _recover(db) == []
    assert _generation(db, generation_id)["status"] == "processing"


# --- brand deletion ------------------------------------------------------


def test_deleting_a_brand_cancels_its_queued_and_undispatched_jobs(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    for _ in range(3):
        _enqueue(db, user_id, brand_id)
    dispatched = _claim(db)
    claimed = _claim(db)
    _dispatch(db, dispatched)

    cancelled = db.execute("SELECT cancel_brand_generations(%s)", (brand_id,)).fetchone()[0]

    assert cancelled == 2
    assert _dispatch(db, claimed) is False
    assert _claim(db) is None
    assert _generation(db, dispatched["id"])["status"] == "processing"
    assert _generation(db, claimed["id"]) is None
    assert _request_state(db, claimed["id"]) == "failed"


def test_completing_a_job_whose_brand_was_deleted_is_discarded(db):
    _clear_queue(db)
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    job = _claim(db)
    _dispatch(db, job)
    db.execute("DELETE FROM brands WHERE id = %s", (brand_id,))

    assert _complete(db, job) is False
    assert _generation(db, generation_id) is None
    assert _request_state(db, generation_id) == "failed"


def test_requests_whose_generation_vanished_are_finished_by_the_sweep(db):
    user_id, brand_id = _user_and_brand(db)
    generation_id = _enqueue(db, user_id, brand_id)
    db.execute("DELETE FROM generations WHERE id = %s", (generation_id,))

    closed = db.execute("SELECT close_orphaned_generation_requests()").fetchone()[0]

    assert closed >= 1
    assert _request_state(db, generation_id) == "failed"


def test_web_requests_exempt_from_agent_allowance(db):
    user, brand = _user_and_brand(db)
    _enqueue(db, user, brand)
    usage = db.execute("select agent_allowance(%s,2,20,100)", (user,)).fetchone()[0]
    assert (usage["running"], usage["hourly_remaining"], usage["daily_remaining"]) == (0, 20, 100)


def test_legacy_pending_row_is_never_dispatched_by_queue(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    legacy = _enqueue(db, user, brand)
    db.execute("delete from generation_requests where generation_id=%s", (legacy,))
    db.execute("update generations set source='unknown' where id=%s", (legacy,))
    queued = _enqueue(db, user, brand)
    assert _claim(db)["id"] == queued
    assert _claim(db) is None
    assert _generation(db, legacy)["status"] == "pending"


def test_rotation_between_preparation_and_dispatch_requires_fresh_claim(db):
    _clear_queue(db)
    user, brand = _user_and_brand(db)
    gid = _enqueue(db, user, brand)
    claim = _claim(db)
    key, old_secret = db.execute(
        "select id,vault_secret_id from provider_keys where brand_id=%s", (brand,)
    ).fetchone()
    db.execute("update provider_keys set vault_secret_id=gen_random_uuid() where id=%s", (key,))
    assert not db.execute(
        "select mark_generation_dispatched(%s,%s,%s,%s)", (gid,claim["lease_id"],key,old_secret)
    ).fetchone()[0]
    assert _generation(db,gid)["dispatched_at"] is None
    fresh = _claim(db)
    assert fresh["id"] == gid and fresh["lease_id"] != claim["lease_id"]
    assert _dispatch(db,fresh)
