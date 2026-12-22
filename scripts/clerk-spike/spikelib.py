"""Pure helpers for the Clerk grant-identity spike (#13).

Everything here is offline and side-effect free so it can be unit tested:
redaction, fingerprints, dotenv parsing, PKCE, and the field-stability diff.
Standard library only.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from collections.abc import Iterable, Mapping
from typing import Any

# Keys whose values are credentials. Matched case-insensitively against the
# last path segment of a JSON key, a form field or a header name.
SECRET_KEY_RE = re.compile(
    r"(^|_)(access_token|refresh_token|id_token|token|client_secret|secret|"
    r"code|code_verifier|password|assertion|authorization|cookie|set-cookie|"
    r"registration_access_token)$",
    re.IGNORECASE,
)

# Keys whose values are personal data. Fingerprinted like secrets so the
# committed finding carries no emails or names, but equality stays visible.
PII_KEY_RE = re.compile(
    r"^(email|email_address|email_verified_address|name|given_name|family_name|"
    r"first_name|last_name|picture|image_url|profile_image_url|username|"
    r"preferred_username|phone_number|phone)$",
    re.IGNORECASE,
)

# Value shapes that are always redacted, whatever key they sit under.
SECRET_VALUE_RES = (
    re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"),  # JWT
    re.compile(r"\bsk_(?:test|live)_[A-Za-z0-9]+"),  # Clerk secret key
    re.compile(
        r"\b(?:oat|rt|oac)_[A-Za-z0-9]{16,}"
    ),  # Clerk-style opaque ids (best effort)
)


def fingerprint(value: str) -> str:
    """First 8 hex chars of sha256: enough to compare identity, useless to replay."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def redaction_marker(value: str, kind: str = "redacted") -> str:
    return f"<{kind} sha256:{fingerprint(value)} len={len(value)}>"


class Redactor:
    """Redacts secrets by key, by known value and by shape.

    Known values (every token, client secret and the Clerk secret key seen so
    far) are replaced wherever they appear, including inside URLs and error
    strings, so a token echoed in an unexpected place is still caught.
    """

    def __init__(self, known_secrets: Iterable[str] = ()) -> None:
        self._known: set[str] = set()
        for s in known_secrets:
            self.add(s)

    def add(self, value: str | None) -> None:
        # Very short values would cause false hits all over the output.
        if isinstance(value, str) and len(value) >= 8:
            self._known.add(value)

    @property
    def known(self) -> frozenset[str]:
        return frozenset(self._known)

    def text(self, value: str) -> str:
        # Longest first so a secret containing another is replaced whole.
        for s in sorted(self._known, key=len, reverse=True):
            if s in value:
                value = value.replace(s, redaction_marker(s))
        for pattern in SECRET_VALUE_RES:
            value = pattern.sub(lambda m: redaction_marker(m.group(0)), value)
        return value

    def value(self, key: str | None, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {k: self.value(k, v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.value(key, v) for v in value]
        if not isinstance(value, str):
            return value
        if key is not None and SECRET_KEY_RE.search(key) and value:
            if value.startswith("<redacted "):
                return value
            return redaction_marker(value)
        if key is not None and PII_KEY_RE.match(key) and value:
            return redaction_marker(value, "pii")
        return self.text(value)

    def obj(self, data: Any) -> Any:
        return self.value(None, data)


def leaks(text: str, known_secrets: Iterable[str]) -> list[str]:
    """Fingerprints of known secrets that appear verbatim in text."""
    return sorted(
        fingerprint(s) for s in set(known_secrets) if len(s) >= 8 and s in text
    )


def parse_dotenv(text: str) -> dict[str, str]:
    """Minimal dotenv parser matching scripts/env-wizard.sh output.

    Handles KEY=value, KEY='value' (with the wizard's '\\'' escape),
    KEY="value", optional `export`, comments and blank lines.
    """
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1].replace("'\\''", "'")
        elif len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        out[key.strip()] = value
    return out


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge) per RFC 7636."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def looks_like_jwt(token: str) -> bool:
    parts = token.split(".")
    return len(parts) == 3 and token.startswith("eyJ")


def flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested JSON to dotted paths. Lists of scalars stay whole
    (sorted when they look like scope sets) so reordering isn't a change."""
    out: dict[str, Any] = {}
    if isinstance(data, Mapping):
        for k, v in data.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif (
        isinstance(data, list)
        and all(isinstance(v, (Mapping, list)) for v in data)
        and data
    ):
        for i, v in enumerate(data):
            out.update(flatten(v, f"{prefix}[{i}]"))
    elif isinstance(data, list):
        try:
            out[prefix] = tuple(sorted(data))
        except TypeError:
            out[prefix] = tuple(data)
    else:
        out[prefix] = data
    return out


MISSING = object()

# Classification labels for the stability diff, ordered by interest.
CANDIDATE = "CANDIDATE: stable across refresh, changes on fresh consent"
CONSTANT = "constant across all three"
PER_TOKEN = "changes on refresh"
NEW_ON_CONSENT_ONLY = "only present after fresh consent"
ABSENT = "absent in some captures"


def classify(initial: Any, refreshed: Any, fresh: Any) -> str:
    if initial is MISSING or refreshed is MISSING:
        if initial is MISSING and refreshed is MISSING and fresh is not MISSING:
            return NEW_ON_CONSENT_ONLY
        return ABSENT
    if initial != refreshed:
        return PER_TOKEN
    if fresh is MISSING:
        return ABSENT
    if fresh != initial:
        return CANDIDATE
    return CONSTANT


def stability(
    initial: Mapping[str, Any], refreshed: Mapping[str, Any], fresh: Mapping[str, Any]
) -> list[tuple[str, str, Any, Any, Any]]:
    """Compare three (already redacted) captures of the same endpoint:
    the first grant, the same grant after refresh, and a fresh consent by
    the same user and client. Returns (path, class, a, b, c) sorted with the
    registry-key candidates first."""
    fa, fb, fc = flatten(initial), flatten(refreshed), flatten(fresh)
    order = [CANDIDATE, NEW_ON_CONSENT_ONLY, CONSTANT, PER_TOKEN, ABSENT]
    rows = []
    for path in sorted(set(fa) | set(fb) | set(fc)):
        a, b, c = fa.get(path, MISSING), fb.get(path, MISSING), fc.get(path, MISSING)
        rows.append((path, classify(a, b, c), a, b, c))
    rows.sort(key=lambda r: (order.index(r[1]), r[0]))
    return rows


def show(value: Any) -> str:
    if value is MISSING:
        return "—"
    if isinstance(value, tuple):
        return " ".join(str(v) for v in value) or "[]"
    s = str(value)
    return s if len(s) <= 60 else s[:57] + "..."
