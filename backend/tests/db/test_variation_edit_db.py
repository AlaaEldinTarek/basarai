# ruff: noqa: F811  (pytest fixtures are imported and then requested by name)
"""Variation and Edit eligibility (00030, ADR 0006) against the real migrations."""

from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from tests.db.test_based_on_db import fingerprint, finished, reserve
from tests.db.test_charge_confirmation_db import account, count, make_uncertain  # noqa: F401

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
def test_a_source_without_a_clean_image_reserves_and_asks_nothing(db, account, kind, make_source):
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
