"""Charge Confirmation (ADR 0005) against the real migrations."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

PROMPT = "A latte  on a\twooden table"


@pytest.fixture
def account(db):
    return make_account(db)


def make_account(db):
    subject = "user_" + uuid4().hex
    user = db.execute(
        "insert into profiles(clerk_user_id) values (%s) returning user_id", (subject,)
    ).fetchone()[0]
    brand = db.execute(
        "insert into brands(owner_user_id,name,agent_access_enabled) values (%s,'Example',true) returning id",
        (user,),
    ).fetchone()[0]
    connection = db.execute(
        "select id from touch_agent_connection('issuer',%s,'test','test',array['generations:read','generations:write'])",
        (subject,),
    ).fetchone()[0]
    db.execute("update agent_connections set spending_approved=true where id=%s", (connection,))
    return user, connection, brand


def reserve(db, account, key, *, prompt=PROMPT, fingerprint="a" * 64, connection=None, preset="instagram_post"):
    """The web path (no Agent Connection) unless one is given."""
    user, _connection, brand = account
    row = db.execute(
        "select * from reserve_generation_request(%s,%s,%s,%s,%s,'openai','gpt-image-2.6-flare',%s,"
        "1080,1080,'none','web',null,null,%s)",
        (user, key, fingerprint, brand, prompt, preset, connection),
    ).fetchone()
    return dict(zip(("outcome", "request_id", "generation_id", "state", "confirmation_id", "retry_after_seconds"), row, strict=True))


def reserve_agent(db, account, key, *, prompt=PROMPT, fingerprint="a" * 64, hour=20, connection=None):
    user, own_connection, brand = account
    params = Jsonb({
        "prompt": prompt, "provider": "openai", "model": "gpt-image-2.6-flare",
        "platform_preset": "instagram_post", "width": 1080, "height": 1080, "logo_mode": "none",
    })
    return db.execute(
        "select reserve_agent_generation(%s,%s,%s,%s,%s,%s,10,%s,100)",
        (user, connection or own_connection, key, fingerprint, brand, params, hour),
    ).fetchone()[0]


def make_uncertain(db, generation_id, completed_at="now()"):
    db.execute(
        "update generations set status='failed', error_code='PROVIDER_OUTCOME_UNKNOWN',"
        f" error_message='Uncertain', dispatched_at=now(), completed_at={completed_at} where id=%s",
        (generation_id,),
    )


def uncertain_outcome(db, account, key="first"):
    generation_id = reserve(db, account, key)["generation_id"]
    make_uncertain(db, generation_id)
    return generation_id


def count(db, table, **where):
    clause = " and ".join(f"{column}=%s" for column in where)
    return db.execute(f"select count(*) from {table} where {clause}", tuple(where.values())).fetchone()[0]


def decide(db, account, confirmation_id, approve=True):
    return db.execute(
        "select decide_charge_confirmation(%s,%s,%s)", (account[0], confirmation_id, approve)
    ).fetchone()[0]


def test_an_uncertain_outcome_records_a_fingerprint_without_its_prompt(db, account):
    generation_id = uncertain_outcome(db, account)

    row = db.execute(
        "select user_id, brand_id, fingerprint from duplicate_charge_fingerprints where generation_id=%s",
        (generation_id,),
    ).fetchone()
    assert row[:2] == (account[0], account[2])
    assert PROMPT not in row[2] and len(row[2]) == 64


def test_matching_inputs_need_confirmation_and_reserve_nothing(db, account):
    uncertain_outcome(db, account)
    generations_before = count(db, "generations", brand_id=account[2])

    # Whitespace is collapsed, so this matches; case is kept, so the next doesn't.
    gated = reserve(db, account, "second", prompt=" A latte on a wooden   table ", fingerprint="b" * 64)
    different = reserve(db, account, "third", prompt="A Latte on a wooden table", fingerprint="c" * 64)

    assert gated["outcome"] == "confirmation_required"
    assert gated["generation_id"] is None
    assert count(db, "generation_requests", idempotency_key="second") == 0
    assert different["outcome"] == "reserved"
    assert count(db, "generations", brand_id=account[2]) == generations_before + 1
    assert reserve(db, account, "fourth", preset="instagram_story", fingerprint="d" * 64)["outcome"] == "reserved"


def test_an_agent_waiting_for_confirmation_uses_no_allowance(db, account):
    uncertain_outcome(db, account)

    result = reserve_agent(db, account, "agent-key", fingerprint="b" * 64)

    assert result["outcome"] == "confirmation_required"
    assert count(db, "generation_requests", agent_connection_id=account[1]) == 0
    stored = db.execute(
        "select agent_connection_id, pending_request->>'prompt' from charge_confirmations where id=%s",
        (result["confirmation_id"],),
    ).fetchone()
    assert stored == (account[1], PROMPT)


def test_an_approval_is_consumed_once_by_concurrent_reservations(connect, db, account):
    uncertain_outcome(db, account)
    confirmation = reserve(db, account, "retry", fingerprint="b" * 64)["confirmation_id"]
    assert decide(db, account, confirmation) == "approved"
    assert db.execute(
        "select pending_request from charge_confirmations where id=%s", (confirmation,)
    ).fetchone()[0] is None  # the prompt is purged once decided

    barrier = Barrier(2)

    def start(_):
        conn = connect()
        barrier.wait(timeout=10)
        return reserve(conn, account, "retry", fingerprint="b" * 64)["outcome"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(start, range(2)))

    assert outcomes == ["replay", "reserved"]
    assert db.execute(
        "select state, consumed_at is not null from charge_confirmations where id=%s", (confirmation,)
    ).fetchone() == ("consumed", True)
    # The approval belonged to that key only.
    assert reserve(db, account, "another", fingerprint="b" * 64)["outcome"] == "confirmation_required"


@pytest.mark.parametrize("mismatch", ["connection", "fingerprint"])
def test_a_confirmation_is_bound_to_its_connection_and_inputs(db, account, mismatch):
    uncertain_outcome(db, account)
    confirmation = reserve_agent(db, account, "bound", fingerprint="b" * 64)["confirmation_id"]
    decide(db, account, confirmation)

    if mismatch == "connection":
        result = reserve(db, account, "bound", fingerprint="b" * 64)  # the web app, not the agent
    else:
        result = reserve_agent(db, account, "bound", fingerprint="e" * 64)

    assert result["outcome"] == "conflict"
    assert count(db, "generation_requests", idempotency_key="bound") == 0


def test_only_the_owner_can_decide(db, account):
    uncertain_outcome(db, account)
    confirmation = reserve(db, account, "retry", fingerprint="b" * 64)["confirmation_id"]
    stranger = db.execute(
        "insert into profiles(clerk_user_id) values (%s) returning user_id", ("user_" + uuid4().hex,)
    ).fetchone()[0]

    assert db.execute(
        "select decide_charge_confirmation(%s,%s,true)", (stranger, confirmation)
    ).fetchone()[0] == "not_found"


def test_declined_and_expired_keys_stay_spent(db, account):
    uncertain_outcome(db, account)
    declined = reserve(db, account, "declined", fingerprint="b" * 64)["confirmation_id"]
    expired = reserve(db, account, "expired", fingerprint="b" * 64)["confirmation_id"]
    decide(db, account, declined, approve=False)
    db.execute("update charge_confirmations set expires_at=now()-interval '1 second' where id=%s", (expired,))

    assert reserve(db, account, "declined", fingerprint="b" * 64)["outcome"] == "confirmation_declined"
    assert reserve(db, account, "expired", fingerprint="b" * 64)["outcome"] == "confirmation_expired"
    assert decide(db, account, expired) == "expired"
    assert db.execute(
        "select pending_request from charge_confirmations where id=%s", (expired,)
    ).fetchone()[0] is None


def test_deleting_the_uncertain_outcome_keeps_the_requirement(db, account):
    generation_id = uncertain_outcome(db, account)
    db.execute("delete from generations where id=%s", (generation_id,))

    assert reserve(db, account, "after-delete", fingerprint="b" * 64)["outcome"] == "confirmation_required"


def test_backfill_covers_the_last_30_days(db, account):
    recent = uncertain_outcome(db, account, "recent")
    old = reserve(db, account, "old", prompt="Old prompt", fingerprint="f" * 64)["generation_id"]
    make_uncertain(db, old, "now() - interval '31 days'")
    db.execute("delete from duplicate_charge_fingerprints where generation_id in (%s,%s)", (recent, old))

    db.execute("select backfill_duplicate_charge_fingerprints()")

    assert count(db, "duplicate_charge_fingerprints", generation_id=recent) == 1
    assert count(db, "duplicate_charge_fingerprints", generation_id=old) == 0


def test_the_sweep_expires_undecided_confirmations_and_purges_old_records(db, account):
    generation_id = uncertain_outcome(db, account)
    confirmation = reserve(db, account, "retry", fingerprint="b" * 64)["confirmation_id"]
    db.execute("update charge_confirmations set expires_at=now()-interval '1 second' where id=%s", (confirmation,))

    db.execute("select purge_charge_confirmations()")
    assert db.execute(
        "select state, pending_request from charge_confirmations where id=%s", (confirmation,)
    ).fetchone() == ("expired", None)

    db.execute(
        "update charge_confirmations set decided_at=now()-interval '31 days' where id=%s", (confirmation,)
    )
    db.execute(
        "update duplicate_charge_fingerprints set recorded_at=now()-interval '31 days' where generation_id=%s",
        (generation_id,),
    )
    db.execute("select purge_charge_confirmations()")
    assert count(db, "charge_confirmations", id=confirmation) == 0
    assert count(db, "duplicate_charge_fingerprints", generation_id=generation_id) == 0


def confirmation(db, confirmation_id):
    row = db.execute(
        "select state, pending_request, decided_at, expires_at, consumed_at from charge_confirmations where id=%s",
        (confirmation_id,),
    ).fetchone()
    return dict(zip(("state", "pending_request", "decided_at", "expires_at", "consumed_at"), row, strict=True))


def test_deleting_the_brand_cancels_confirmations_and_drops_their_prompts(db, account):
    generation_id = uncertain_outcome(db, account)
    pending = reserve(db, account, "pending", fingerprint="b" * 64)["confirmation_id"]
    approved = reserve(db, account, "approved", fingerprint="b" * 64)["confirmation_id"]
    declined = reserve(db, account, "declined", fingerprint="b" * 64)["confirmation_id"]
    decide(db, account, approved)
    decide(db, account, declined, approve=False)

    db.execute("delete from brands where id=%s", (account[2],))

    for confirmation_id in (pending, approved):
        row = confirmation(db, confirmation_id)
        assert (row["state"], row["pending_request"]) == ("cancelled", None)
        assert decide(db, account, confirmation_id) == "not_found"
    assert confirmation(db, declined)["state"] == "declined"
    assert count(db, "duplicate_charge_fingerprints", generation_id=generation_id) == 1
    assert reserve(db, account, "pending", fingerprint="b" * 64)["outcome"] == "NOT_FOUND"
    assert count(db, "charge_confirmations", idempotency_key="pending") == 1  # the key's tombstone


def test_confirmation_outcomes_are_reported_when_agent_allowance_is_full(db, account):
    uncertain_outcome(db, account)
    assert reserve_agent(db, account, "uses-the-hour", prompt="Something else", hour=1)["outcome"] == "reserved"
    declined = reserve_agent(db, account, "declined", fingerprint="b" * 64)["confirmation_id"]
    expired = reserve_agent(db, account, "expired", fingerprint="b" * 64)["confirmation_id"]
    approved = reserve_agent(db, account, "approved", fingerprint="b" * 64)["confirmation_id"]
    decide(db, account, declined, approve=False)
    decide(db, account, approved)
    db.execute("update charge_confirmations set expires_at=now()-interval '1 second' where id=%s", (expired,))

    def at_cap(key):
        return reserve_agent(db, account, key, fingerprint="b" * 64, hour=1)

    assert at_cap("new")["outcome"] == "confirmation_required"
    assert at_cap("declined")["outcome"] == "confirmation_declined"
    assert at_cap("expired")["outcome"] == "confirmation_expired"
    assert reserve_agent(db, account, "uses-the-hour", prompt="Something else", hour=1)["outcome"] == "replay"
    limited = at_cap("approved")
    assert limited["outcome"] == "RATE_LIMITED" and limited["retry_after_seconds"] > 0
    assert confirmation(db, approved)["state"] == "approved"  # still usable
    assert count(db, "generation_requests", idempotency_key="approved") == 0

    assert reserve_agent(db, account, "approved", fingerprint="b" * 64, hour=20)["outcome"] == "reserved"
    assert confirmation(db, approved)["state"] == "consumed"


def test_a_second_agent_connection_cannot_use_another_connections_approval(db, account):
    uncertain_outcome(db, account)
    subject = db.execute("select clerk_user_id from profiles where user_id=%s", (account[0],)).fetchone()[0]
    other = db.execute(
        "select id from touch_agent_connection('issuer',%s,'other','other',array['generations:read','generations:write'])",
        (subject,),
    ).fetchone()[0]
    db.execute("update agent_connections set spending_approved=true where id=%s", (other,))
    approved = reserve_agent(db, account, "bound", fingerprint="b" * 64)["confirmation_id"]
    decide(db, account, approved)

    assert reserve_agent(db, account, "bound", fingerprint="b" * 64, connection=other)["outcome"] == "conflict"
    assert confirmation(db, approved)["state"] == "approved"


def test_expiry_counts_from_when_it_expired_not_when_it_was_swept(db, account):
    uncertain_outcome(db, account)
    pending = reserve(db, account, "pending", fingerprint="b" * 64)["confirmation_id"]
    approved = reserve(db, account, "approved", fingerprint="b" * 64)["confirmation_id"]
    declined = reserve(db, account, "declined", fingerprint="b" * 64)["confirmation_id"]
    decide(db, account, approved)
    decide(db, account, declined, approve=False)
    declined_at = confirmation(db, declined)["decided_at"]
    # The worker was down: both expired ten days ago and nothing marked them.
    db.execute(
        "update charge_confirmations set expires_at=now()-interval '10 days' where id in (%s,%s)",
        (pending, approved),
    )

    assert decide(db, account, approved) == "expired"  # a repeated approval can't succeed after expiry
    db.execute("select purge_charge_confirmations()")

    for confirmation_id in (pending, approved):
        row = confirmation(db, confirmation_id)
        assert row["state"] == "expired"
        assert row["decided_at"] == row["expires_at"]
    assert confirmation(db, declined)["decided_at"] == declined_at


def test_an_unswept_confirmation_stops_holding_its_key_after_30_days(db, account):
    uncertain_outcome(db, account)
    old = reserve(db, account, "retry", fingerprint="b" * 64)["confirmation_id"]
    # The worker never swept it, and it expired 31 days ago.
    db.execute(
        "update charge_confirmations set created_at=now()-interval '32 days',"
        " expires_at=now()-interval '31 days' where id=%s",
        (old,),
    )

    again = reserve(db, account, "retry", fingerprint="b" * 64)

    assert again["outcome"] == "confirmation_required"  # a fresh request, not a spent key
    assert again["confirmation_id"] != old
    assert count(db, "charge_confirmations", id=old) == 0


def test_a_request_after_the_brand_was_deleted_creates_no_confirmation(db, account):
    generation_id = uncertain_outcome(db, account)
    db.execute("delete from brands where id=%s", (account[2],))

    result = reserve(db, account, "fresh", fingerprint="b" * 64)

    assert result["outcome"] == "NOT_FOUND"
    assert count(db, "charge_confirmations", user_id=account[0]) == 0
    assert count(db, "duplicate_charge_fingerprints", generation_id=generation_id) == 1


def wait_for_lock_wait(db, timeout=10):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        waiting = db.execute(
            "select count(*) from pg_stat_activity where wait_event_type='Lock' and datname=current_database()"
        ).fetchone()[0]
        if waiting:
            return
        sleep(0.05)
    raise AssertionError("the other transaction never waited")


def test_a_brand_deletion_waits_for_a_reservation_and_then_cancels_it(connect, db, account):
    uncertain_outcome(db, account)
    reserving = connect()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with reserving.transaction():
            confirmation_id = reserve(reserving, account, "racing", fingerprint="b" * 64)["confirmation_id"]
            deletion = pool.submit(lambda: connect().execute("delete from brands where id=%s", (account[2],)))
            wait_for_lock_wait(db)
            assert not deletion.done()
        deletion.result(timeout=10)

    row = confirmation(db, confirmation_id)
    assert (row["state"], row["pending_request"]) == ("cancelled", None)


def test_a_reservation_waits_for_a_brand_deletion_and_then_finds_no_brand(connect, db, account):
    uncertain_outcome(db, account)
    deleting = connect()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with deleting.transaction():
            deleting.execute("delete from brands where id=%s", (account[2],))
            reservation = pool.submit(lambda: reserve(connect(), account, "racing", fingerprint="b" * 64))
            wait_for_lock_wait(db)
            assert not reservation.done()
        result = reservation.result(timeout=10)

    assert result["outcome"] == "NOT_FOUND"
    assert count(db, "charge_confirmations", user_id=account[0], idempotency_key="racing") == 0


def test_deleting_a_brand_keeps_the_expiry_of_overdue_confirmations(db, account):
    uncertain_outcome(db, account)
    pending = reserve(db, account, "pending", fingerprint="b" * 64)["confirmation_id"]
    approved = reserve(db, account, "approved", fingerprint="b" * 64)["confirmation_id"]
    decide(db, account, approved)
    # Never swept: both expired 31 days ago.
    db.execute(
        "update charge_confirmations set expires_at=now()-interval '31 days' where id in (%s,%s)",
        (pending, approved),
    )

    db.execute("delete from brands where id=%s", (account[2],))
    for confirmation_id in (pending, approved):
        row = confirmation(db, confirmation_id)
        assert row["state"] == "cancelled"
        assert row["decided_at"] == row["expires_at"]
        assert row["pending_request"] is None

    db.execute("select purge_charge_confirmations()")
    assert count(db, "charge_confirmations", user_id=account[0]) == 0
