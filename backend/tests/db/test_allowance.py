from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from psycopg.types.json import Jsonb


@pytest.mark.parametrize(
    "reason", ["key", "scope", "disconnect", "logo", "stale", "ok"]
)
def test_dispatch_checks_and_uncertain_outcome(db, account, reason):
    _user, client, brand = account
    db.execute(
        "update brands set logo_path='brands/'||id||'/logo.png' where id=%s", (brand,)
    )
    job = UUID(reserve(db, account, "test", logo_mode="watermark")["generation_id"])
    lease = uuid4()
    db.execute(
        "update generations set status='processing',lease_id=%s,locked_until=now()+interval '1 minute' where id=%s",
        (lease, job),
    )
    if reason != "key":
        db.execute(
            "insert into provider_keys(brand_id,provider,vault_secret_id) values (%s,'openai',gen_random_uuid())",
            (brand,),
        )
    if reason == "scope":
        db.execute(
            "update agent_connections set scopes=array['brands:read'] where id=%s",
            (client,),
        )
    if reason == "disconnect":
        db.execute(
            "update agent_connections set revoked_at=now() where id=%s", (client,)
        )
    if reason == "logo":
        db.execute("update brands set logo_path=null where id=%s", (brand,))
    key = db.execute(
        "select id,vault_secret_id from provider_keys where brand_id=%s", (brand,)
    ).fetchone() or (None,None)
    actual = db.execute(
        "select mark_generation_dispatched(%s,%s,%s,%s)",
        (job, uuid4() if reason == "stale" else lease, *key),
    ).fetchone()[0]
    assert actual == (reason == "ok")
    if actual:
        db.execute(
            "update generations set locked_until=now()-interval '1 minute' where id=%s",
            (job,),
        )
        db.execute("select * from recover_expired_generations()")
        assert (
            db.execute(
                "select error_code from generations where id=%s", (job,)
            ).fetchone()[0]
            == "PROVIDER_OUTCOME_UNKNOWN"
        )
        db.execute("delete from brands where id=%s", (brand,))
    refunded = db.execute(
        "select refunded_at is not null from generation_requests where generation_id=%s",
        (job,),
    ).fetchone()[0]
    assert refunded == (reason not in ("ok", "stale"))


@pytest.fixture
def account(db):
    subject = "user_" + uuid4().hex
    user = db.execute(
        "insert into profiles(clerk_user_id) values (%s) returning user_id", (subject,)
    ).fetchone()[0]
    brand = db.execute(
        "insert into brands(owner_user_id,name,agent_access_enabled) values (%s,'Example',true) returning id",
        (user,),
    ).fetchone()[0]
    client = db.execute(
        "select id from touch_agent_connection('issuer',%s,'test','test',array['generations:read','generations:write'])",
        (subject,),
    ).fetchone()[0]
    db.execute(
        "update agent_connections set spending_approved=true where id=%s", (client,)
    )
    return user, client, brand


def reserve(db, account, key, limits=(2, 20, 100), logo_mode="none"):
    user, client, brand = account
    params = Jsonb(
        {
            "prompt": "coffee",
            "provider": "openai",
            "model": "gpt-image-2",
            "platform_preset": "instagram_post",
            "width": 1080,
            "height": 1080,
            "logo_mode": logo_mode,
        }
    )
    return db.execute(
        "select reserve_agent_generation(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (user, client, key, "a" * 64, brand, params, *limits),
    ).fetchone()[0]


@pytest.mark.parametrize("limits", [(1, 20, 100), (2, 1, 100), (2, 20, 1)])
def test_concurrent_agent_reservations(connect, db, account, limits):
    barrier = Barrier(2)

    def start(i):
        conn = connect()
        barrier.wait(timeout=10)
        return reserve(conn, account, str(i), limits)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, range(2)))
    assert sorted(r["outcome"] for r in results) == ["RATE_LIMITED", "reserved"]
    winner = next(i for i, r in enumerate(results) if r["outcome"] == "reserved")
    assert reserve(db, account, str(winner), limits)["outcome"] == "replay"
    for expected in [True, False]:
        assert (
            db.execute(
                "select cancel_agent_generation(%s,'permission withdrawn')",
                (results[winner]["generation_id"],),
            ).fetchone()[0]
            is expected
        )
    assert reserve(db, account, "again", limits)["outcome"] == "reserved"


def test_rollback_and_permission_withdrawal(db, account):
    with db.transaction(force_rollback=True):
        reserve(db, account, "rollback")
    assert reserve(db, account, "rollback")["outcome"] == "reserved"
    db.execute(
        "update brands set agent_access_enabled=false where id=%s", (account[2],)
    )
    assert reserve(db, account, "again")["outcome"] == "NOT_FOUND"
    db.execute("update brands set agent_access_enabled=true where id=%s", (account[2],))
    assert reserve(db, account, "rollback")["state"] == "failed"
    assert (
        db.execute("select agent_allowance(%s,2,20,100)", (account[0],)).fetchone()[0][
            "hourly_remaining"
        ]
        == 20
    )


def test_deletion_preserves_usage_and_windows_expire(db, account):
    user = account[0]

    def usage():
        return db.execute("select agent_allowance(%s,2,1,1)", (user,)).fetchone()[0]

    gid = reserve(db, account, "delete")["generation_id"]
    db.execute("delete from generations where id=%s", (gid,))
    assert usage()["running"] == 0
    assert usage()["hourly_remaining"] == usage()["daily_remaining"] == 0
    db.execute(
        "update generation_requests set created_at=now()-interval '61 minutes' where generation_id=%s",
        (gid,),
    )
    assert usage()["hourly_remaining"] == 1
    assert usage()["daily_remaining"] == 0
    db.execute(
        "update generation_requests set created_at=now()-interval '25 hours' where generation_id=%s",
        (gid,),
    )
    assert usage()["daily_remaining"] == 1


def test_spending_withdrawal_allows_only_existing_outcome(db, account):
    original = reserve(db, account, "paid")
    db.execute(
        "update agent_connections set spending_approved=false where id=%s",
        (account[1],),
    )
    replay = reserve(db, account, "paid")
    assert replay["generation_id"] == original["generation_id"]
    assert replay["state"] == "failed"
    assert reserve(db, account, "new")["outcome"] == "SPENDING_NOT_APPROVED"


def test_reserved_generation_uses_registry_identity(db, account):
    db.execute(
        "update agent_connections set client_name='Clerk name',client_version='1.2' where id=%s",
        (account[1],),
    )
    gid = reserve(db, account, "identity")["generation_id"]
    row = db.execute(
        "select source,client_name,client_version from generations where id=%s", (gid,)
    ).fetchone()
    assert row == ("mcp", "Clerk name", "1.2")
