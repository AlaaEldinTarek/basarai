# ruff: noqa: F811  (pytest fixtures are imported and then requested by name)
"""Based-On Generations (ADR 0006), Reuse slice, against the real migrations."""

from hashlib import sha256
from uuid import uuid4

import pytest
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb

from tests.db.test_charge_confirmation_db import account, count, decide, make_uncertain  # noqa: F401

PROMPT = "A latte on a wooden table"


def fingerprint(*inputs):
    """A stable stand-in for the idempotency fingerprint the backend computes."""
    return sha256(repr(inputs).encode()).hexdigest()


def reserve(db, account, key, *, based_on=None, kind="reuse", prompt=PROMPT, preset="instagram_post", brand=None):
    user, _connection, own_brand = account
    row = db.execute(
        "select * from reserve_generation_request(%s,%s,%s,%s,%s,'openai','gpt-image-2.6-flare',%s,"
        "1080,1080,'none','web',null,null,null,null,null,null,%s,%s)",
        (user, key, fingerprint(key, prompt, preset, based_on), brand or own_brand, prompt, preset, based_on,
         kind if based_on else None),
    ).fetchone()
    return dict(zip(
        ("outcome", "request_id", "generation_id", "state", "confirmation_id", "retry_after_seconds"),
        row, strict=True,
    ))


def reserve_agent(db, account, key, *, based_on, prompt="Something new", preset="instagram_story"):
    user, connection, brand = account
    params = Jsonb({
        "prompt": prompt, "provider": "openai", "model": "gpt-image-2.6-flare", "platform_preset": preset,
        "width": 1080, "height": 1920, "logo_mode": "none",
        "based_on_generation_id": based_on, "based_on_kind": "reuse",
    })
    return db.execute(
        "select reserve_agent_generation(%s,%s,%s,%s,%s,%s,10,20,100)",
        (user, connection, key, fingerprint(key, prompt, preset, based_on), brand, params),
    ).fetchone()[0]


def finished(db, account, key="source", status="succeeded"):
    generation_id = reserve(db, account, key)["generation_id"]
    succeed_or_fail(db, generation_id, status)
    return generation_id


def succeed_or_fail(db, generation_id, status="succeeded"):
    if status == "succeeded":
        db.execute(
            "update generations set status='succeeded', completed_at=now(),"
            " image_path='brands/' || brand_id || '/generations/' || id || '.png' where id=%s",
            (generation_id,),
        )
    else:
        db.execute(
            "update generations set status='failed', error_code='PROVIDER_ERROR', error_message='Failed',"
            " completed_at=now() where id=%s",
            (generation_id,),
        )


def link(db, generation_id):
    return db.execute(
        "select based_on_generation_id, based_on_kind from generations where id=%s", (generation_id,)
    ).fetchone()


def test_a_reuse_records_its_based_on_generation(db, account):
    source = finished(db, account)

    result = reserve(db, account, "reuse", based_on=source, prompt="A latte at dusk")

    assert result["outcome"] == "reserved"
    assert link(db, result["generation_id"]) == (source, "reuse")


def test_any_final_generation_can_be_reused(db, account):
    failed = finished(db, account, status="failed")

    assert reserve(db, account, "reuse", based_on=failed)["outcome"] == "reserved"


def test_only_a_final_generation_of_the_same_brand_can_be_reused(db, account):
    pending = reserve(db, account, "pending")["generation_id"]
    other_brand = db.execute(
        "insert into brands(owner_user_id,name) values (%s,'Other') returning id", (account[0],)
    ).fetchone()[0]
    elsewhere = reserve(db, account, "elsewhere", brand=other_brand)["generation_id"]
    succeed_or_fail(db, elsewhere)

    for key, based_on in [("a", pending), ("b", elsewhere), ("c", uuid4())]:
        assert reserve(db, account, key, based_on=based_on)["outcome"] == "BASED_ON_NOT_FOUND"
        assert count(db, "generation_requests", user_id=account[0], idempotency_key=key) == 0


def test_another_users_generation_cannot_be_reused(db, account):
    stranger = db.execute(
        "insert into profiles(clerk_user_id) values (%s) returning user_id", ("user_" + uuid4().hex,)
    ).fetchone()[0]
    their_brand = db.execute(
        "insert into brands(owner_user_id,name) values (%s,'Theirs') returning id", (stranger,)
    ).fetchone()[0]
    theirs = finished(db, (stranger, None, their_brand))

    assert reserve(db, account, "steal", based_on=theirs)["outcome"] == "BASED_ON_NOT_FOUND"
    # Nor through their Brand, which this user doesn't own.
    assert reserve(db, account, "steal-2", based_on=theirs, brand=their_brand)["outcome"] == "NOT_FOUND"


def test_deleting_the_based_on_generation_keeps_its_descendants(db, account):
    source = finished(db, account)
    child = reserve(db, account, "child", based_on=source)["generation_id"]
    succeed_or_fail(db, child)
    grandchild = reserve(db, account, "grandchild", based_on=child)["generation_id"]

    db.execute("delete from generations where id=%s", (source,))

    assert link(db, child) == (None, "reuse")
    assert link(db, grandchild) == (child, "reuse")


def test_a_queued_reuse_keeps_its_saved_inputs_after_its_source_is_deleted(db, account):
    source = finished(db, account)
    queued = reserve(db, account, "queued", based_on=source, prompt="A latte at dusk")["generation_id"]

    db.execute("delete from generations where id=%s", (source,))

    row = db.execute(
        "select status, prompt, platform_preset, based_on_kind from generations where id=%s", (queued,)
    ).fetchone()
    assert row == ("pending", "A latte at dusk", "instagram_post", "reuse")
    # The worker can still claim it. Other tests' jobs share this queue, so drain it.
    claimed = set()
    while row := db.execute(
        "select id from claim_generation(p_worker_id => 'w', p_lease_seconds => 60, p_concurrency => 1000,"
        " p_web_reserved_slots => 0, p_agent_max_wait_seconds => 60)"
    ).fetchone():
        claimed.add(row[0])
    assert queued in claimed


def test_reusing_an_uncertain_outcome_needs_confirmation_even_with_changed_inputs(db, account):
    uncertain = reserve(db, account, "uncertain")["generation_id"]
    make_uncertain(db, uncertain)
    # Different prompt and preset: the duplicate-charge fingerprint doesn't match.
    gated = reserve(db, account, "reuse", based_on=uncertain, prompt="Something new", preset="instagram_story")

    assert gated["outcome"] == "confirmation_required"
    assert count(db, "generation_requests", user_id=account[0], idempotency_key="reuse") == 0
    stored = db.execute(
        "select uncertain_generation_id, pending_request->>'based_on_generation_id' from charge_confirmations"
        " where id=%s",
        (gated["confirmation_id"],),
    ).fetchone()
    assert stored == (uncertain, str(uncertain))

    decide(db, account, gated["confirmation_id"])
    approved = reserve(db, account, "reuse", based_on=uncertain, prompt="Something new", preset="instagram_story")

    assert approved["outcome"] == "reserved"
    assert link(db, approved["generation_id"]) == (uncertain, "reuse")


def test_an_agent_reusing_an_uncertain_outcome_needs_confirmation(db, account):
    uncertain = reserve(db, account, "uncertain")["generation_id"]
    make_uncertain(db, uncertain)

    gated = reserve_agent(db, account, "agent-reuse", based_on=str(uncertain))

    assert gated["outcome"] == "confirmation_required"
    assert count(db, "generation_requests", agent_connection_id=account[1]) == 0
    decide(db, account, gated["confirmation_id"])
    approved = reserve_agent(db, account, "agent-reuse", based_on=str(uncertain))
    assert approved["outcome"] == "reserved"
    assert link(db, approved["generation_id"]) == (uncertain, "reuse")


def test_a_link_needs_a_kind_and_the_kind_is_checked(db, account):
    source = finished(db, account)
    generation_id = reserve(db, account, "plain")["generation_id"]

    with pytest.raises(CheckViolation):
        db.execute("update generations set based_on_generation_id=%s where id=%s", (source, generation_id))
    with pytest.raises(CheckViolation):
        db.execute("update generations set based_on_kind='remix' where id=%s", (generation_id,))


# --- recorded outcomes after the source is deleted (Codex review of 5705f4e) --


def gated_reuse(db, account, key):
    uncertain = reserve(db, account, "uncertain-" + key)["generation_id"]
    make_uncertain(db, uncertain)
    confirmation = reserve(db, account, key, based_on=uncertain, prompt="Something new")["confirmation_id"]
    return uncertain, confirmation


def test_a_recorded_decline_survives_the_sources_deletion(db, account):
    uncertain, confirmation = gated_reuse(db, account, "declined")
    decide(db, account, confirmation, approve=False)
    db.execute("delete from generations where id=%s", (uncertain,))

    again = reserve(db, account, "declined", based_on=uncertain, prompt="Something new")

    assert again["outcome"] == "confirmation_declined"
    assert again["confirmation_id"] == confirmation


def test_a_recorded_expiry_survives_the_sources_deletion(db, account):
    uncertain, confirmation = gated_reuse(db, account, "expired")
    db.execute("update charge_confirmations set expires_at=now()-interval '1 second' where id=%s", (confirmation,))
    db.execute("delete from generations where id=%s", (uncertain,))

    assert reserve(db, account, "expired", based_on=uncertain, prompt="Something new")["outcome"] == (
        "confirmation_expired")


def test_a_fingerprint_conflict_survives_the_sources_deletion(db, account):
    uncertain, _confirmation = gated_reuse(db, account, "conflict")
    db.execute("delete from generations where id=%s", (uncertain,))

    assert reserve(db, account, "conflict", based_on=uncertain, prompt="Changed")["outcome"] == "conflict"


@pytest.mark.parametrize("approve", [False, True], ids=["pending", "approved"])
def test_a_live_confirmation_needs_its_source_to_still_exist(db, account, approve):
    uncertain, confirmation = gated_reuse(db, account, "live")
    if approve:
        decide(db, account, confirmation)
    db.execute("delete from generations where id=%s", (uncertain,))

    again = reserve(db, account, "live", based_on=uncertain, prompt="Something new")

    assert again["outcome"] == "BASED_ON_NOT_FOUND"
    assert count(db, "generation_requests", user_id=account[0], idempotency_key="live") == 0


# --- unresolved inputs and the read-only lookup (Codex re-review of 9c72b7f) --


def test_a_reservation_with_unresolved_inputs_is_refused(db, account):
    user, _connection, brand = account
    with pytest.raises(Exception, match="unresolved generation inputs"):
        db.execute(
            "select * from reserve_generation_request(%s,'k',%s,%s,null,'openai',null,'instagram_post',"
            "null,null,'none','mcp')",
            (user, "a" * 64, brand),
        )
    assert count(db, "generation_requests", user_id=user) == 0


def recorded(db, account, key, fingerprint, connection=None):
    return db.execute(
        "select outcome from recorded_charge_confirmation_outcome(%s,%s,%s,%s)",
        (account[0], key, fingerprint, connection),
    ).fetchone()


def test_the_recorded_outcome_lookup_only_reads(db, account):
    uncertain = reserve(db, account, "lookup-uncertain")["generation_id"]
    make_uncertain(db, uncertain)
    effective = fingerprint("lookup-declined", "Something new", "instagram_post", uncertain)
    db.execute(
        "select * from reserve_generation_request(%s,'lookup-declined',%s,%s,'Something new','openai',"
        "'gpt-image-2.6-flare','instagram_post',1080,1080,'none','mcp',null,null,null,null,null,null,%s,'reuse',%s)",
        (account[0], effective, account[2], uncertain, "b" * 64),
    )
    pending = reserve(db, account, "lookup-pending", based_on=uncertain, prompt="Other")["confirmation_id"]
    confirmation = db.execute(
        "select id from charge_confirmations where user_id=%s and idempotency_key='lookup-declined'", (account[0],)
    ).fetchone()[0]
    decide(db, account, confirmation, approve=False)
    before = db.execute("select count(*), max(decided_at) from charge_confirmations").fetchone()

    assert recorded(db, account, "lookup-declined", effective) == ("confirmation_declined",)
    assert recorded(db, account, "lookup-declined", "b" * 64) == ("confirmation_declined",)  # the arguments as sent
    assert recorded(db, account, "lookup-declined", "c" * 64) == ("conflict",)
    assert recorded(db, account, "lookup-pending", fingerprint("lookup-pending", "Other", "instagram_post", uncertain)) is None
    assert recorded(db, account, "lookup-nothing", "d" * 64) is None
    db.execute("update charge_confirmations set expires_at=now()-interval '1 second' where id=%s", (pending,))
    assert recorded(db, account, "lookup-pending", fingerprint("lookup-pending", "Other", "instagram_post", uncertain)) == (
        "confirmation_expired",)
    assert db.execute("select state from charge_confirmations where id=%s", (pending,)).fetchone() == ("pending",)
    assert db.execute("select count(*), max(decided_at) from charge_confirmations").fetchone() == before


def test_a_request_from_a_confirmation_keeps_both_argument_fingerprints(db, account):
    uncertain = reserve(db, account, "kept-uncertain")["generation_id"]
    make_uncertain(db, uncertain)
    effective = fingerprint("kept-both", "Something new", "instagram_post", uncertain)

    def call(arguments):
        return db.execute(
            "select * from reserve_generation_request(%s,'kept-both',%s,%s,'Something new','openai',"
            "'gpt-image-2.6-flare','instagram_post',1080,1080,'none','mcp',null,null,null,null,null,null,%s,"
            "'reuse',%s)",
            (account[0], effective, account[2], uncertain, arguments),
        ).fetchone()

    asked = call("a" * 64)
    decide(db, account, asked[4])
    call("b" * 64)

    row = db.execute(
        "select fingerprint, argument_fingerprints from generation_requests "
        "where user_id=%s and idempotency_key='kept-both'", (account[0],),
    ).fetchone()
    assert row == (effective, ["b" * 64, "a" * 64])
