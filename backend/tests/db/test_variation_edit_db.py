# ruff: noqa: F811  (pytest fixtures are imported and then requested by name)
"""Variation and Edit eligibility (00030, ADR 0006) against the real migrations."""

from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from tests.db.conftest import MIGRATIONS
from tests.db.test_based_on_db import fingerprint, finished, reserve
from tests.db.test_charge_confirmation_db import (  # noqa: F401
    account,
    count,
    decide,
    make_account,
    make_uncertain,
)

KINDS = ["variation", "edit"]


def with_clean_image(db, generation_id, available=True):
    db.execute("update generations set clean_image_available=%s where id=%s", (available, generation_id))
    return generation_id


def eligible(db, account, key="source"):
    return with_clean_image(db, finished(db, account, key))


@pytest.mark.parametrize("kind", KINDS)
def test_a_succeeded_source_with_a_clean_image_reserves(db, account, kind):
    source = eligible(db, account)

    result = reserve(db, account, kind, based_on=source, kind=kind)

    assert result["outcome"] == "reserved"
    assert db.execute(
        "select based_on_generation_id, based_on_kind from generations where id=%s", (result["generation_id"],)
    ).fetchone() == (source, kind)


def _reuse_only(db, account):
    return finished(db, account)


def _failed(db, account):
    return finished(db, account, status="failed")


def _uncertain(db, account):
    source = reserve(db, account, "source")["generation_id"]
    make_uncertain(db, source)
    return source


SOURCES = {"reuse-only": _reuse_only, "failed": _failed, "uncertain": _uncertain}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("make_source", SOURCES.values(), ids=SOURCES.keys())
def test_a_source_without_a_clean_image_reserves_nothing_and_asks_nothing(db, account, kind, make_source):
    source = make_source(db, account)
    user = account[0]
    requests_before = count(db, "generation_requests", user_id=user)

    result = reserve(db, account, "new", based_on=source, kind=kind)

    assert result["outcome"] == "SOURCE_IMAGE_UNAVAILABLE"
    assert (result["request_id"], result["generation_id"], result["confirmation_id"]) == (None, None, None)
    assert count(db, "generation_requests", user_id=user) == requests_before
    assert count(db, "charge_confirmations", user_id=user) == 0


def test_a_source_without_a_clean_image_can_still_be_reused(db, account):
    source = _reuse_only(db, account)

    assert reserve(db, account, "reuse", based_on=source, kind="reuse")["outcome"] == "reserved"


@pytest.mark.parametrize("kind", KINDS)
def test_another_brands_source_stays_not_found(db, account, kind):
    user, _connection, _brand = account
    other_brand = db.execute(
        "insert into brands(owner_user_id,name) values (%s,'Other') returning id", (user,)
    ).fetchone()[0]
    source = eligible(db, account)

    result = reserve(db, account, "elsewhere", based_on=source, kind=kind, brand=other_brand)

    assert result["outcome"] == "BASED_ON_NOT_FOUND"


def test_a_replay_answers_before_the_eligibility_check(db, account):
    source = eligible(db, account)
    first = reserve(db, account, "edit", based_on=source, kind="edit")
    with_clean_image(db, source, available=False)

    again = reserve(db, account, "edit", based_on=source, kind="edit")

    assert (again["outcome"], again["generation_id"]) == ("replay", first["generation_id"])


def test_the_agent_path_checks_eligibility_too(db, account):
    user, connection, brand = account
    source = _reuse_only(db, account)
    key, prompt = "agent-" + uuid4().hex, "Make it autumn"
    params = Jsonb({
        "prompt": prompt, "provider": "openai", "model": "gpt-image-2.6-flare", "platform_preset": "instagram_post",
        "width": 1080, "height": 1080, "logo_mode": "none",
        "based_on_generation_id": str(source), "based_on_kind": "edit",
    })

    result = db.execute(
        "select reserve_agent_generation(%s,%s,%s,%s,%s,%s,10,20,100)",
        (user, connection, key, fingerprint(key, prompt, source), brand, params),
    ).fetchone()[0]

    assert result["outcome"] == "SOURCE_IMAGE_UNAVAILABLE"
    assert count(db, "generation_requests", user_id=user, idempotency_key=key) == 0


def _decline(db, account, confirmation_id):
    decide(db, account, confirmation_id, approve=False)


def _expire(db, _account, confirmation_id):
    db.execute("update charge_confirmations set expires_at = now() - interval '1 second' where id=%s",
               (confirmation_id,))


ENDINGS = {"declined": (_decline, "confirmation_declined"), "expired": (_expire, "confirmation_expired")}


@pytest.mark.parametrize("ending", ENDINGS.values(), ids=ENDINGS.keys())
def test_a_recorded_confirmation_outcome_answers_before_the_eligibility_check(db, account, ending):
    end, outcome = ending
    source = eligible(db, account)
    make_uncertain(db, reserve(db, account, "uncertain", based_on=source, kind="edit")["generation_id"])
    asked = reserve(db, account, "edit", based_on=source, kind="edit")
    assert asked["outcome"] == "confirmation_required"
    end(db, account, asked["confirmation_id"])
    with_clean_image(db, source, available=False)

    again = reserve(db, account, "edit", based_on=source, kind="edit")

    assert again["outcome"] == outcome


def _reserve_agent_edit(db, account, key, source, running):
    user, connection, brand = account
    prompt = "Make it autumn"
    params = Jsonb({
        "prompt": prompt, "provider": "openai", "model": "gpt-image-2.6-flare", "platform_preset": "instagram_post",
        "width": 1080, "height": 1080, "logo_mode": "none",
        "based_on_generation_id": str(source), "based_on_kind": "edit",
    })
    return db.execute(
        "select reserve_agent_generation(%s,%s,%s,%s,%s,%s,%s,20,100)",
        (user, connection, key, fingerprint(key, prompt, source), brand, params, running),
    ).fetchone()[0]


def test_an_agent_edit_counts_against_the_agent_allowance(db, account):
    source = eligible(db, account)

    first = _reserve_agent_edit(db, account, "first-edit", source, running=1)
    second = _reserve_agent_edit(db, account, "second-edit", source, running=1)

    assert first["outcome"] == "reserved"
    assert second["outcome"] == "RATE_LIMITED"
    assert count(db, "generation_requests", user_id=account[0], idempotency_key="second-edit") == 0



# --- Duplicate-charge fingerprint (00031): a Variation's or Edit's covers its image


def _uncertain_image_request(db, account, source, kind="edit", prompt="Make it autumn"):
    made = reserve(db, account, "uncertain-" + kind, based_on=source, kind=kind, prompt=prompt)
    make_uncertain(db, made["generation_id"])


@pytest.mark.parametrize("kind", KINDS)
def test_repeating_an_uncertain_image_request_on_the_same_image_needs_confirmation(db, account, kind):
    source = eligible(db, account)
    _uncertain_image_request(db, account, source, kind)

    again = reserve(db, account, "again", based_on=source, kind=kind, prompt="Make it autumn")

    assert again["outcome"] == "confirmation_required"


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_instruction_on_another_image_needs_no_confirmation(db, account, kind):
    source, other = eligible(db, account), eligible(db, account, key="other")
    _uncertain_image_request(db, account, source, kind)

    result = reserve(db, account, "other-image", based_on=other, kind=kind, prompt="Make it autumn")

    assert result["outcome"] == "reserved"


def test_an_image_request_and_a_text_only_request_never_match(db, account):
    source = eligible(db, account)
    make_uncertain(db, reserve(db, account, "text-only", prompt="Make it autumn")["generation_id"])

    edit = reserve(db, account, "edit", based_on=source, kind="edit", prompt="Make it autumn")
    _uncertain_image_request(db, account, source)
    text = reserve(db, account, "text", prompt="Make it autumn")

    assert edit["outcome"] == "reserved"
    assert text["outcome"] == "confirmation_required"  # matches the first, text-only outcome only


def test_a_variation_and_an_edit_sending_the_same_image_and_instruction_match(db, account):
    source = eligible(db, account)
    _uncertain_image_request(db, account, source, "variation", prompt="Keep it close")

    edit = reserve(db, account, "edit", based_on=source, kind="edit", prompt="Keep it close")

    assert edit["outcome"] == "confirmation_required"


def test_a_reuse_fingerprint_is_unchanged(db, account):
    source = eligible(db, account)
    reused = reserve(db, account, "reuse", based_on=source, kind="reuse", prompt="A sunrise")["generation_id"]
    make_uncertain(db, reused)

    recorded = db.execute(
        "select fingerprint from duplicate_charge_fingerprints where generation_id=%s", (reused,)
    ).fetchone()[0]

    assert recorded == db.execute(
        "select duplicate_charge_fingerprint('A sunrise','openai','instagram_post','none')"
    ).fetchone()[0]


def _recorded_fingerprint(db, generation_id):
    return db.execute(
        "select fingerprint from duplicate_charge_fingerprints where generation_id=%s", (generation_id,)
    ).fetchone()[0]


def _fingerprint_without_image(db, prompt):
    return db.execute(
        "select duplicate_charge_fingerprint(%s,'openai','instagram_post','none')", (prompt,)
    ).fetchone()[0]


def test_an_edit_whose_source_was_deleted_records_the_fingerprint_without_it(db, account):
    source = eligible(db, account)
    edit = reserve(db, account, "edit", based_on=source, kind="edit", prompt="Make it autumn")["generation_id"]
    db.execute("delete from generations where id=%s", (source,))

    make_uncertain(db, edit)

    assert _recorded_fingerprint(db, edit) == _fingerprint_without_image(db, "Make it autumn")


def test_the_migration_recomputes_recorded_fingerprints_of_variations_and_edits(db_before_image_fingerprints):
    db = db_before_image_fingerprints
    account = make_account(db)
    source, gone = eligible(db, account), eligible(db, account, key="gone")
    kept = reserve(db, account, "kept", based_on=source, kind="edit", prompt="Make it autumn")["generation_id"]
    orphan = reserve(db, account, "orphan", based_on=gone, kind="edit", prompt="Make it autumn")["generation_id"]
    make_uncertain(db, kept)
    make_uncertain(db, orphan)
    db.execute("delete from generations where id=%s", (gone,))

    with db.transaction():
        db.execute((MIGRATIONS / "00031_image_charge_fingerprint.sql").read_text())

    assert _recorded_fingerprint(db, kept) == db.execute(
        "select duplicate_charge_fingerprint('Make it autumn','openai','instagram_post','none','edit',%s)", (source,)
    ).fetchone()[0]
    assert _recorded_fingerprint(db, kept) != _fingerprint_without_image(db, "Make it autumn")
    assert _recorded_fingerprint(db, orphan) == _fingerprint_without_image(db, "Make it autumn")
