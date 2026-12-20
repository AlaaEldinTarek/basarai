import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jwt import PyJWKClientConnectionError, PyJWKClientError

import app.core.auth as auth_mod
from app.config import settings
from app.core.auth import get_current_user

ISSUER = settings.CLERK_ISSUER
AZP = settings.CLERK_AUTHORIZED_PARTIES.split(",")[0].strip()
CLERK_SUB = "user_2abcTEST"
PROFILE_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_MISSING = object()


@pytest.fixture
def private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def patch_jwks(monkeypatch, private_key):
    class FakeSigningKey:
        key = private_key.public_key()

    monkeypatch.setattr(
        auth_mod._jwks_client,
        "get_signing_key_from_jwt",
        lambda _token: FakeSigningKey(),
    )
    return private_key


def make_token(private_key, algorithm="RS256", **overrides):
    now = int(time.time())
    payload = {
        "sub": CLERK_SUB,
        "email": "user@example.com",
        "iss": ISSUER,
        "azp": AZP,
        "iat": now,
        "nbf": now - 1,
        "exp": now + 3600,
    }
    for key, value in overrides.items():
        if value is _MISSING:
            payload.pop(key, None)
        else:
            payload[key] = value
    return jwt.encode(payload, private_key, algorithm=algorithm)


def _credentials(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _call(token: str):
    return get_current_user(credentials=_credentials(token))


class FakeClient:
    def __init__(self):
        self.profiles = []
        self.upsert_calls = []
        self.concurrent_row = None

    def table(self, name):
        return FakeQuery(self, name)


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.filters = []
        self.pending_upsert = None

    def select(self, column):
        self.column = column
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def upsert(self, payload, **kwargs):
        self.pending_upsert = (payload, kwargs)
        return self

    def execute(self):
        assert self.table == "profiles"
        client = self.client
        if self.pending_upsert is not None:
            client.upsert_calls.append(self.pending_upsert)
            payload, options = self.pending_upsert
            conflict = options["on_conflict"]
            if options["ignore_duplicates"] and any(
                row[conflict] == payload[conflict] for row in client.profiles
            ):
                return SimpleNamespace(data=[])
            row = {**payload, "user_id": PROFILE_ID}
            client.profiles.append(row)
            return SimpleNamespace(data=[row.copy()])

        data = [
            {self.column: row[self.column]}
            for row in client.profiles
            if all(row[column] == value for column, value in self.filters)
        ]
        if not data and client.concurrent_row is not None:
            # Another login commits after this read took its snapshot.
            client.profiles.append(client.concurrent_row)
            client.concurrent_row = None
        return SimpleNamespace(data=data)


@pytest.fixture(autouse=True)
def client(monkeypatch):
    store = FakeClient()
    monkeypatch.setattr(auth_mod, "get_service_client", lambda: store)
    return store


def test_valid_token_returns_internal_uuid(client, patch_jwks):
    client.profiles.extend([
        {"clerk_user_id": "another_user", "user_id": "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"},
        {"clerk_user_id": CLERK_SUB, "user_id": PROFILE_ID},
    ])
    user = _call(make_token(patch_jwks))
    assert user.id == PROFILE_ID
    assert user.email == "user@example.com"
    assert not hasattr(user, "access_token")
    assert "access_token" not in user.model_dump()
    assert client.upsert_calls == []


def _expired_claims():
    now = int(time.time())
    return {"iat": now - 120, "nbf": now - 120, "exp": now - 60}


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"email": _MISSING}, id="missing-email"),
        pytest.param({"iss": "https://other-issuer.example.com"}, id="wrong-issuer"),
        pytest.param(_expired_claims(), id="expired"),
        pytest.param({"azp": _MISSING}, id="missing-azp"),
        pytest.param({"azp": "https://evil.example"}, id="disallowed-azp"),
    ],
)
def test_invalid_claims_return_401(patch_jwks, overrides):
    with pytest.raises(HTTPException) as exc:
        _call(make_token(patch_jwks, **overrides))
    assert exc.value.status_code == 401
    assert exc.value.detail["error"]["code"] == "INVALID_TOKEN"


@pytest.fixture
def es_key(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(
        auth_mod._jwks_client,
        "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key=key.public_key()),
    )
    return key


def test_es256_with_valid_claims_returns_401(es_key):
    with pytest.raises(HTTPException) as exc:
        _call(make_token(es_key, algorithm="ES256"))
    assert exc.value.status_code == 401
    assert exc.value.detail["error"]["code"] == "INVALID_TOKEN"


def test_supabase_shaped_es256_token_returns_401(es_key):
    token = make_token(
        es_key,
        algorithm="ES256",
        aud="authenticated",
        iss="https://example.supabase.co/auth/v1",
        role="authenticated",
        azp=_MISSING,
    )
    with pytest.raises(HTTPException) as exc:
        _call(token)
    assert exc.value.status_code == 401
    assert exc.value.detail["error"]["code"] == "INVALID_TOKEN"


def test_jwks_unreachable_returns_503(monkeypatch, private_key):
    def boom(_token):
        raise PyJWKClientConnectionError("unable to fetch JWKS")

    monkeypatch.setattr(
        auth_mod._jwks_client,
        "get_signing_key_from_jwt",
        boom,
    )
    with pytest.raises(HTTPException) as exc:
        _call(make_token(private_key))
    assert exc.value.status_code == 503
    assert exc.value.detail["error"]["code"] == "SERVICE_UNAVAILABLE"


def _assert_safe_upsert(client):
    (payload, options), = client.upsert_calls
    assert payload == {"clerk_user_id": CLERK_SUB}
    assert options["on_conflict"] == "clerk_user_id"
    assert options["ignore_duplicates"] is True


def test_profile_miss_creates_profile(client):
    assert auth_mod.resolve_profile(CLERK_SUB) == PROFILE_ID
    assert client.profiles == [{"clerk_user_id": CLERK_SUB, "user_id": PROFILE_ID}]
    _assert_safe_upsert(client)


def test_profile_duplicate_winner_returns_existing_uuid(client):
    winner_id = "cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee"
    client.concurrent_row = {"clerk_user_id": CLERK_SUB, "user_id": winner_id}
    assert auth_mod.resolve_profile(CLERK_SUB) == winner_id
    assert client.profiles == [{"clerk_user_id": CLERK_SUB, "user_id": winner_id}]
    _assert_safe_upsert(client)


def test_malformed_token_returns_401_not_500():
    # No JWKS patch: a malformed bearer must fail before any network/JWKS work.
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="garbage")
    with pytest.raises(HTTPException) as exc:
        get_current_user(creds)
    assert exc.value.status_code == 401
    assert exc.value.detail["error"]["code"] == "INVALID_TOKEN"


def test_unknown_kid_returns_401_not_503(monkeypatch, private_key):
    def raise_lookup(_token):
        raise PyJWKClientError('Unable to find a signing key that matches: "kid"')

    monkeypatch.setattr(
        auth_mod._jwks_client, "get_signing_key_from_jwt", raise_lookup
    )
    with pytest.raises(HTTPException) as exc:
        _call(make_token(private_key))
    assert exc.value.status_code == 401
    assert exc.value.detail["error"]["code"] == "INVALID_TOKEN"
