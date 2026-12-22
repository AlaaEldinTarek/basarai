#!/usr/bin/env python3
"""Clerk grant-identity spike (#13): the automated half.

Driven step by step by wizard.sh, but every subcommand also works alone:

    python3 scripts/clerk-spike/spike.py --help

Reads CLERK_SECRET_KEY and CLERK_ISSUER from the environment, falling back to
backend/.env. Raw tokens and client secrets live only in out/state.json
(mode 0600, gitignored, deleted by `wipe-state`). Every captured response is
redacted before it is written to out/captures/ or printed. Standard library
only, so no venv is needed.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import queue
import secrets
import select
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spikelib as lib

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
OUT = Path(os.environ.get("SPIKE_OUT", HERE / "out"))
STATE_FILE = OUT / "state.json"
CAPTURES = OUT / "captures"
BAPI = os.environ.get("CLERK_API_URL", "https://api.clerk.com/v1").rstrip("/")
REDIRECT_URI = os.environ.get("SPIKE_REDIRECT_URI", "http://127.0.0.1:8765/callback")
CUSTOM_SCOPES = ["brands:read", "generations:read", "generations:write"]
DEFAULT_SCOPE = " ".join(
    ["openid", "profile", "email", "offline_access", *CUSTOM_SCOPES]
)
UA = "basar-clerk-spike/1"


# ── env and state ─────────────────────────────────────────────────────────


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    dotenv = REPO / "backend" / ".env"
    if dotenv.exists():
        env.update(lib.parse_dotenv(dotenv.read_text(encoding="utf-8")))
    for key in ("CLERK_SECRET_KEY", "CLERK_ISSUER"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    missing = [k for k in ("CLERK_SECRET_KEY", "CLERK_ISSUER") if not env.get(k)]
    if missing:
        die(f"missing {', '.join(missing)}: run scripts/env-wizard.sh or export them")
    if not env["CLERK_SECRET_KEY"].startswith("sk_test_"):
        die(
            "CLERK_SECRET_KEY is not a development key (sk_test_...); run the spike on a dev instance only"
        )
    env["CLERK_ISSUER"] = env["CLERK_ISSUER"].rstrip("/")
    return env


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"clients": {}, "grants": {}, "notes": [], "seq": 0, "captures": []}


def save_state(state: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_FILE)


def redactor(env: dict[str, str], state: dict[str, Any]) -> lib.Redactor:
    r = lib.Redactor([env["CLERK_SECRET_KEY"]])
    for c in state["clients"].values():
        r.add(c.get("client_secret"))
        r.add(c.get("registration_access_token"))
    for g in state["grants"].values():
        for t in [
            g.get("access_token"),
            g.get("refresh_token"),
            g.get("id_token"),
            *g.get("old_refresh_tokens", []),
        ]:
            r.add(t)
    return r


def die(msg: str) -> None:
    print(f"  ✗ {msg}", file=sys.stderr)
    sys.exit(1)


def ok(msg: str) -> None:
    print(f"  ✓ {msg}")


def info(msg: str) -> None:
    print(f"    {msg}")


# ── HTTP ──────────────────────────────────────────────────────────────────


def http(
    method: str, url: str, *, form=None, body=None, headers=None
) -> tuple[int, Any, dict]:
    hdrs = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, raw, rh = resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        status, raw, rh = e.code, e.read(), dict(e.headers or {})
    except urllib.error.URLError as e:
        return 0, {"network_error": str(e.reason)}, {}
    text = raw.decode("utf-8", "replace")
    try:
        parsed: Any = json.loads(text) if text else None
    except json.JSONDecodeError:
        parsed = {"non_json_body": text[:2000]}
    return status, parsed, rh


def basic(client_id: str, secret: str) -> str:
    raw = f"{urllib.parse.quote(client_id, safe='')}:{urllib.parse.quote(secret, safe='')}"
    return "Basic " + base64.b64encode(raw.encode()).decode()


def capture(
    state,
    red,
    label: str,
    kind: str,
    method: str,
    url: str,
    status: int,
    body: Any,
    request_fields: dict | None = None,
    extra: dict | None = None,
) -> Path:
    """Redact and write one captured exchange; return its path."""
    CAPTURES.mkdir(parents=True, exist_ok=True)
    state["seq"] += 1
    record = {
        "seq": state["seq"],
        "label": label,
        "kind": kind,
        "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "request": {
            "method": method,
            "url": red.text(url),
            "fields": red.obj(request_fields or {}),
        },
        "status": status,
        "body": red.obj(body),
        **(red.obj(extra) if extra else {}),
    }
    path = CAPTURES / f"{state['seq']:02d}-{label}-{kind}.json"
    text = json.dumps(record, indent=2, sort_keys=True)
    bad = lib.leaks(text, red.known)
    if bad:  # belt and braces: never write a raw secret
        die(f"refusing to write {path.name}: unredacted secret(s) {bad}")
    path.write_text(text + "\n", encoding="utf-8")
    state["captures"].append(
        {"label": label, "kind": kind, "file": path.name, "status": status}
    )
    return path


def summarize(
    body: Any,
    keys=(
        "active",
        "revoked",
        "expired",
        "revocation_reason",
        "subject",
        "sub",
        "client_id",
        "id",
        "scope",
        "scopes",
        "error",
        "error_description",
        "errors",
        "network_error",
    ),
) -> str:
    if not isinstance(body, dict):
        return str(body)[:200]
    parts = []
    for k in keys:
        if k in body:
            v = body[k]
            if k == "errors" and isinstance(v, list):
                v = "; ".join(
                    str(e.get("code") or e.get("message"))
                    for e in v
                    if isinstance(e, dict)
                )
            parts.append(f"{k}={lib.show(tuple(v) if isinstance(v, list) else v)}")
    return ", ".join(parts) or "(no summary fields)"


# ── Clerk calls ───────────────────────────────────────────────────────────


def bapi_headers(env) -> dict:
    return {"Authorization": f"Bearer {env['CLERK_SECRET_KEY']}"}


def metadata(state) -> dict:
    md = state.get("metadata")
    if not md:
        die("run `discover` first")
    return md


def endpoint(state, env, name: str, fallback: str) -> str:
    return metadata(state).get(name) or f"{env['CLERK_ISSUER']}{fallback}"


def find_app(env, client_id: str) -> dict | None:
    """The Backend API OAuth application for a client_id. CIMD clients are only
    listed with client_id_metadata_document=true (per Clerk's CIMD guide)."""
    cimd = client_id.startswith("https://")
    offset = 0
    while True:
        query = f"limit=100&offset={offset}" + (
            "&client_id_metadata_document=true" if cimd else ""
        )
        status, body, _ = http(
            "GET", f"{BAPI}/oauth_applications?{query}", headers=bapi_headers(env)
        )
        if status != 200:
            return None
        items = body.get("data", []) if isinstance(body, dict) else (body or [])
        for app in items:
            if app.get("client_id") == client_id:
                return app
        if len(items) < 100:
            return None
        offset += 100


# ── subcommands ───────────────────────────────────────────────────────────


def cmd_check_env(args) -> None:
    env = load_env()
    ok(f"issuer {env['CLERK_ISSUER']}")
    ok(f"secret key sk_test_… sha256:{lib.fingerprint(env['CLERK_SECRET_KEY'])}")
    status, body, _ = http(
        "GET", f"{BAPI}/oauth_applications?limit=1", headers=bapi_headers(env)
    )
    if status != 200:
        die(
            f"Backend API returned {status}: {summarize(lib.Redactor([env['CLERK_SECRET_KEY']]).obj(body))}"
        )
    ok("Backend API reachable with the secret key")


def cmd_discover(args) -> None:
    env, state = load_env(), load_state()
    red = redactor(env, state)
    issuer = env["CLERK_ISSUER"]
    results = {}
    for path in (
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
    ):
        status, body, _ = http("GET", issuer + path)
        capture(
            state,
            red,
            "discovery",
            path.rsplit("/", 1)[-1],
            "GET",
            issuer + path,
            status,
            body,
        )
        if status == 200 and isinstance(body, dict):
            results.update({k: v for k, v in body.items() if k not in results})
    if not results:
        save_state(state)
        die("no discovery document: is CLERK_ISSUER the Frontend API URL?")
    state["metadata"] = results
    save_state(state)
    scopes = set(results.get("scopes_supported") or [])
    checks = [
        (
            "DCR published (registration_endpoint)",
            bool(results.get("registration_endpoint")),
        ),
        (
            "CIMD published (client_id_metadata_document_supported)",
            results.get("client_id_metadata_document_supported") is True,
        ),
        (
            "PKCE S256 supported",
            "S256" in (results.get("code_challenge_methods_supported") or []),
        ),
        (
            "introspection endpoint advertised",
            bool(results.get("introspection_endpoint")),
        ),
        ("revocation endpoint advertised", bool(results.get("revocation_endpoint"))),
        *[(f"scope {s} advertised", s in scopes) for s in CUSTOM_SCOPES],
    ]
    failed = 0
    for name, passed in checks:
        print(f"  {'✓' if passed else '✗'} {name}")
        failed += not passed
    info(f"scopes_supported: {' '.join(sorted(scopes)) or '(none)'}")
    info(
        "Opaque access tokens can't be seen in metadata; `authorize` checks the issued token."
    )
    sys.exit(1 if failed else 0)


def cmd_register(args) -> None:
    env, state = load_env(), load_state()
    red = redactor(env, state)
    reg = metadata(state).get("registration_endpoint") or die(
        "no registration_endpoint: enable DCR"
    )
    req = {
        "client_name": f"Basar spike client {args.client}",
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none" if args.public else "client_secret_basic",
        "scope": args.scope,
    }
    status, body, _ = http("POST", reg, body=req)
    if isinstance(body, dict):
        red.add(body.get("client_secret"))
        red.add(body.get("registration_access_token"))
    capture(
        state, red, f"register-{args.client}", "dcr", "POST", reg, status, body, req
    )
    if (
        status not in (200, 201)
        or not isinstance(body, dict)
        or not body.get("client_id")
    ):
        save_state(state)
        die(f"registration failed ({status}): {summarize(red.obj(body))}")
    client = {
        "kind": "dcr",
        "client_id": body["client_id"],
        "client_secret": body.get("client_secret"),
        "registration_access_token": body.get("registration_access_token"),
        "public": args.public,
        "registered_scope": body.get("scope"),
    }
    app = find_app(env, client["client_id"])
    client["oauth_application_id"] = app.get("id") if app else None
    state["clients"][args.client] = client
    if app:
        capture(
            state,
            redactor(env, state),
            f"register-{args.client}",
            "bapi-app",
            "GET",
            f"{BAPI}/oauth_applications",
            200,
            app,
        )
    save_state(state)
    ok(f"registered client {args.client}: client_id={client['client_id']}")
    info(f"registered scope: {body.get('scope')}")
    info(
        f"Backend API app id: {client['oauth_application_id'] or 'NOT FOUND (revokeToken will be unavailable)'}"
    )


def cmd_cimd_doc(args) -> None:
    state = load_state()
    doc = {
        "client_id": args.url,
        "client_name": "Basar spike CIMD client",
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": args.scope,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "cimd-client.json"
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    state["clients"][args.client] = {
        "kind": "cimd",
        "client_id": args.url,
        "client_secret": None,
        "public": True,
        "oauth_application_id": None,
    }
    save_state(state)
    ok(f"wrote {path} (no secrets in it)")


def cmd_cimd_check(args) -> None:
    env, state = load_env(), load_state()
    client = state["clients"].get(args.client) or die(f"unknown client {args.client}")
    status, body, _ = http("GET", client["client_id"])
    capture(
        state,
        redactor(env, state),
        f"cimd-{args.client}",
        "metadata-doc",
        "GET",
        client["client_id"],
        status,
        body,
    )
    save_state(state)
    if (
        status != 200
        or not isinstance(body, dict)
        or body.get("client_id") != client["client_id"]
    ):
        die(
            f"metadata document at the URL isn't reachable or its client_id doesn't match ({status})"
        )
    ok("metadata document is reachable and its client_id matches its URL")


class _Callback(BaseHTTPRequestHandler):
    q: queue.Queue = queue.Queue()
    path_expected = "/callback"

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != self.path_expected:
            self.send_response(404)
            self.end_headers()
            return
        self.q.put(dict(urllib.parse.parse_qsl(parsed.query)))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(
            b"<p>Basar spike: callback received. You can close this tab and go back to the terminal.</p>"
        )

    def log_message(self, *a):  # keep codes out of the terminal
        pass


def open_browser(url: str) -> None:
    for cmd in (
        ["wslview", url],
        ["explorer.exe", url],
        ["xdg-open", url],
        ["open", url],
    ):
        if shutil.which(cmd[0]):
            subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
            )
            return


def wait_for_callback(timeout: int) -> dict:
    """Wait for the browser redirect, or for the human to paste it."""
    u = urllib.parse.urlparse(REDIRECT_URI)
    _Callback.path_expected = u.path or "/"
    server = None
    try:
        server = HTTPServer((u.hostname or "127.0.0.1", u.port or 80), _Callback)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    except OSError as e:
        info(f"couldn't listen on {u.hostname}:{u.port} ({e}); paste mode only")
    info(
        "Waiting for the redirect. If the browser shows 'can't connect', copy the full URL"
    )
    info("from its address bar, paste it here and press Enter.")
    # select() on stdin is POSIX-only; on Windows (or when piped) only the redirect works.
    can_paste = os.name == "posix" and sys.stdin.isatty()
    deadline = dt.datetime.now() + dt.timedelta(seconds=timeout)
    try:
        while dt.datetime.now() < deadline:
            try:
                return _Callback.q.get(timeout=0.3)
            except queue.Empty:
                pass
            if can_paste and select.select([sys.stdin], [], [], 0)[0]:
                line = sys.stdin.readline().strip()
                if line:
                    return dict(
                        urllib.parse.parse_qsl(urllib.parse.urlparse(line).query)
                    )
        die("timed out waiting for the redirect")
    finally:
        if server:
            server.shutdown()
    return {}


def token_request(state, env, client: dict, form: dict) -> tuple[str, int, Any, dict]:
    url = endpoint(state, env, "token_endpoint", "/oauth/token")
    headers = {}
    form = dict(form)
    if client.get("client_secret"):
        headers["Authorization"] = basic(client["client_id"], client["client_secret"])
    else:
        form["client_id"] = client["client_id"]
    return (url, *http("POST", url, form=form, headers=headers))


def store_tokens(grant: dict, body: dict) -> None:
    for k in (
        "access_token",
        "refresh_token",
        "id_token",
        "scope",
        "expires_in",
        "token_type",
    ):
        if k in body:
            grant[k] = body[k]


def cmd_authorize(args) -> None:
    env, state = load_env(), load_state()
    client = state["clients"].get(args.client) or die(
        f"unknown client {args.client}: register it first"
    )
    verifier, challenge = lib.pkce_pair()
    st = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": client["client_id"],
        "redirect_uri": REDIRECT_URI,
        "scope": args.scope,
        "state": st,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if args.prompt:
        params["prompt"] = args.prompt
    url = (
        endpoint(state, env, "authorization_endpoint", "/oauth/authorize")
        + "?"
        + urllib.parse.urlencode(params)
    )
    print()
    info(f"Authorize URL for grant {args.grant} (client {args.client}):")
    print(f"\n    {url}\n")
    if not args.no_open:
        open_browser(url)
    params_cb = wait_for_callback(args.timeout)
    red = redactor(env, state)
    red.add(params_cb.get("code"))
    capture(
        state,
        red,
        args.grant,
        "authorize-callback",
        "GET",
        REDIRECT_URI,
        0,
        params_cb,
        {k: v for k, v in params.items()},
    )
    if params_cb.get("state") != st:
        save_state(state)
        die("state mismatch: ignoring this callback")
    if "code" not in params_cb:
        save_state(state)
        die(
            f"authorization failed: {params_cb.get('error')} {params_cb.get('error_description', '')}"
        )
    form = {
        "grant_type": "authorization_code",
        "code": params_cb["code"],
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    }
    url, status, body, _ = token_request(state, env, client, form)
    if isinstance(body, dict):
        for k in ("access_token", "refresh_token", "id_token"):
            red.add(body.get(k))
    access = body.get("access_token", "") if isinstance(body, dict) else ""
    extra = {
        "observed": {
            "access_token_is_jwt": lib.looks_like_jwt(access) if access else None,
            "has_refresh_token": bool(
                isinstance(body, dict) and body.get("refresh_token")
            ),
        }
    }
    capture(
        state,
        red,
        args.grant,
        "token-code-exchange",
        "POST",
        url,
        status,
        body,
        form,
        extra,
    )
    if status != 200 or not access:
        save_state(state)
        die(f"code exchange failed ({status}): {summarize(red.obj(body))}")
    grant = {
        "client": args.client,
        "user": args.user,
        "created": dt.datetime.now(dt.UTC).isoformat(),
        "old_refresh_tokens": [],
        "revoked_by_us": [],
    }
    store_tokens(grant, body)
    state["grants"][args.grant] = grant
    save_state(state)
    ok(
        f"grant {args.grant}: access sha256:{lib.fingerprint(access)}"
        + (
            f", refresh sha256:{lib.fingerprint(body['refresh_token'])}"
            if body.get("refresh_token")
            else ", NO refresh token"
        )
    )
    if lib.looks_like_jwt(access):
        print(
            "  ✗ access token is a JWT, not opaque: set Access token format to Opaque in the Dashboard"
        )
    else:
        ok("access token is opaque (not a JWT)")
    info(f"granted scope: {body.get('scope')}")


def introspect(
    state, env, red, label: str, client: dict, token: str, hint: str
) -> None:
    url = endpoint(state, env, "introspection_endpoint", "/oauth/token_info")
    form = {"token": token, "token_type_hint": hint}
    headers = {}
    if client.get("client_secret"):
        headers["Authorization"] = basic(client["client_id"], client["client_secret"])
    else:
        form["client_id"] = client["client_id"]
    status, body, _ = http("POST", url, form=form, headers=headers)
    capture(
        state,
        red,
        label,
        f"token_info-{hint.split('_')[0]}",
        "POST",
        url,
        status,
        body,
        form,
    )
    print(f"    token_info({hint:13}) {status}: {summarize(red.obj(body))}")


def cmd_inspect(args) -> None:
    env, state = load_env(), load_state()
    red = redactor(env, state)
    grant = state["grants"].get(args.grant) or die(f"unknown grant {args.grant}")
    client = state["clients"][grant["client"]]
    label = args.label or args.grant
    print(f"  {label}:")
    if grant.get("access_token"):
        url = f"{BAPI}/oauth_applications/access_tokens/verify"
        req = {"access_token": grant["access_token"]}
        status, body, _ = http("POST", url, body=req, headers=bapi_headers(env))
        capture(state, red, label, "bapi-verify", "POST", url, status, body, req)
        print(f"    BAPI verify           {status}: {summarize(red.obj(body))}")
        introspect(
            state, env, red, label, client, grant["access_token"], "access_token"
        )
    if grant.get("refresh_token"):
        introspect(
            state, env, red, label, client, grant["refresh_token"], "refresh_token"
        )
    if grant.get("access_token") and not args.skip_userinfo:
        url = endpoint(state, env, "userinfo_endpoint", "/oauth/userinfo")
        status, body, _ = http(
            "GET", url, headers={"Authorization": f"Bearer {grant['access_token']}"}
        )
        capture(state, red, label, "userinfo", "GET", url, status, body)
        print(
            f"    userinfo              {status}: {summarize(red.obj(body), keys=('sub', 'error'))}"
        )
    save_state(state)


def cmd_refresh(args) -> None:
    env, state = load_env(), load_state()
    red = redactor(env, state)
    grant = state["grants"].get(args.grant) or die(f"unknown grant {args.grant}")
    client = state["clients"][grant["client"]]
    token = grant.get("refresh_token") or die(
        f"grant {args.grant} has no refresh token"
    )
    form = {"grant_type": "refresh_token", "refresh_token": token}
    url, status, body, _ = token_request(state, env, client, form)
    if isinstance(body, dict):
        for k in ("access_token", "refresh_token", "id_token"):
            red.add(body.get(k))
    label = args.label or f"{args.grant}-refresh"
    rotated = isinstance(body, dict) and body.get("refresh_token") not in (None, token)
    capture(
        state,
        red,
        label,
        "token-refresh",
        "POST",
        url,
        status,
        body,
        form,
        {
            "observed": {
                "expected_to_fail": args.expect_fail,
                "refresh_token_rotated": rotated,
            }
        },
    )
    succeeded = status == 200 and isinstance(body, dict) and body.get("access_token")
    if succeeded:
        grant["old_refresh_tokens"].append(token)
        store_tokens(grant, body)
    save_state(state)
    verdict = (
        "succeeded" if succeeded else f"failed ({status}: {summarize(red.obj(body))})"
    )
    if args.expect_fail:
        print(f"  {'✗ UNEXPECTED: refresh' if succeeded else '✓ refresh'} {verdict}")
    elif succeeded:
        ok(
            f"refresh succeeded; access sha256:{lib.fingerprint(body['access_token'])}; "
            f"refresh token {'rotated' if rotated else 'NOT rotated'}"
        )
    else:
        die(f"refresh {verdict}")


def cmd_revoke(args) -> None:
    env, state = load_env(), load_state()
    red = redactor(env, state)
    grant = state["grants"].get(args.grant) or die(f"unknown grant {args.grant}")
    client = state["clients"][grant["client"]]
    token = grant.get(f"{args.which}_token") or die(
        f"grant {args.grant} has no {args.which} token"
    )
    app_id = client.get("oauth_application_id")
    if not app_id:
        app = find_app(env, client["client_id"])
        app_id = client["oauth_application_id"] = app.get("id") if app else None
    if app_id and not args.fapi:
        url = f"{BAPI}/oauth_applications/{app_id}/revoke_token"
        req = {"token": token}
        status, body, _ = http("POST", url, body=req, headers=bapi_headers(env))
        how = "BAPI revokeToken"
    else:
        url = endpoint(state, env, "revocation_endpoint", "/oauth/token/revoke")
        req = {"token": token, "token_type_hint": f"{args.which}_token"}
        headers = {}
        if client.get("client_secret"):
            headers["Authorization"] = basic(
                client["client_id"], client["client_secret"]
            )
        else:
            req["client_id"] = client["client_id"]
        status, body, _ = http("POST", url, form=req, headers=headers)
        how = "FAPI /oauth/token/revoke" + (
            "" if args.fapi else " (no Backend API app id found)"
        )
    capture(
        state,
        red,
        args.label or f"{args.grant}-revoke-{args.which}",
        "revoke",
        "POST",
        url,
        status,
        body,
        req,
        {"observed": {"method": how, "which": args.which}},
    )
    grant["revoked_by_us"].append({"which": args.which, "how": how, "status": status})
    save_state(state)
    if status in (200, 204):
        ok(f"{how} on the {args.which} token of {args.grant}: {status}")
    else:
        die(f"{how} failed ({status}): {summarize(red.obj(body))}")


def cmd_note(args) -> None:
    state = load_state()
    state["notes"].append({"key": args.key, "text": args.text})
    save_state(state)


def _captures_by(label: str) -> dict[str, dict]:
    out = {}
    for path in sorted(CAPTURES.glob(f"*-{label}-*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec["label"] == label:
            out[rec["kind"]] = rec
    return out


COMPARED_KINDS = ("bapi-verify", "token_info-access", "token_info-refresh", "userinfo")


def stability_report(a: str, b: str, c: str) -> str:
    lines = [
        f"Field stability: `{a}` (first grant) → `{b}` (same grant after refresh) → `{c}` (fresh consent, same user and client)",
        "",
    ]
    ca, cb, cc = _captures_by(a), _captures_by(b), _captures_by(c)
    if not (ca and cb and cc):
        return "\n".join(
            lines + [f"_Missing captures: run inspect for {a}, {b} and {c} first._"]
        )
    for kind in COMPARED_KINDS:
        if kind not in ca or kind not in cb or kind not in cc:
            lines += [f"### {kind}", "", "_not captured for all three_", ""]
            continue
        rows = lib.stability(
            ca[kind]["body"] or {}, cb[kind]["body"] or {}, cc[kind]["body"] or {}
        )
        lines += [
            f"### {kind} (HTTP {ca[kind]['status']} / {cb[kind]['status']} / {cc[kind]['status']})",
            "",
            f"| field | verdict | {a} | {b} | {c} |",
            "|---|---|---|---|---|",
        ]
        for path, verdict, va, vb, vc in rows:
            v = f"**{verdict}**" if verdict == lib.CANDIDATE else verdict
            lines.append(
                f"| `{path}` | {v} | {lib.show(va)} | {lib.show(vb)} | {lib.show(vc)} |"
            )
        lines.append("")
    candidates = sorted(
        {
            p
            for kind in COMPARED_KINDS
            if kind in ca and kind in cb and kind in cc
            for p, v, *_ in lib.stability(
                ca[kind]["body"] or {}, cb[kind]["body"] or {}, cc[kind]["body"] or {}
            )
            if v == lib.CANDIDATE
        }
    )
    lines.insert(
        2,
        "**Registry-key candidates:** "
        + (
            ", ".join(f"`{p}`" for p in candidates)
            if candidates
            else "none: no field stays stable across refresh and changes on fresh consent"
        )
        + "\n",
    )
    return "\n".join(lines)


def cmd_compare(args) -> None:
    text = stability_report(args.initial, args.refreshed, args.fresh)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "compare.md").write_text(text + "\n", encoding="utf-8")
    print(text)


def _status(label: str, kind: str) -> str:
    rec = _captures_by(label).get(kind)
    if not rec:
        return "not run"
    return f"{rec['status']}: {summarize(rec['body'])}"


def cmd_report(args) -> None:
    env, state = load_env(), load_state()
    md = state.get("metadata", {})
    host = urllib.parse.urlparse(env["CLERK_ISSUER"]).hostname or ""
    notes = (
        "\n".join(f"- **{n['key']}**: {n['text']}" for n in state["notes"])
        or "- (none recorded)"
    )

    def row(q: str, label: str, kind: str) -> str:
        return f"| {q} | `{label}` {kind} | {_status(label, kind)} |"

    def observed(label: str, kind: str, key: str) -> str:
        rec = _captures_by(label).get(kind)
        return str(rec.get("observed", {}).get(key)) if rec else "not run"

    clients = (
        "\n".join(
            f"- `{name}`: {c['kind'].upper()}, {'public' if c.get('public') else 'confidential'}, "
            f"Backend API app id {'found' if c.get('oauth_application_id') else 'not found'}"
            for name, c in state["clients"].items()
        )
        or "- none"
    )
    report = f"""# Spike #13: Clerk grant identity across refresh and reconnect (DRAFT)

> Draft written by `scripts/clerk-spike/spike.py report`. Review every line, fill in the
> conclusions, and only then commit it to `docs/`. Tokens, secrets, codes, emails and
> names are replaced with `<redacted sha256:XXXXXXXX len=N>`: equal fingerprints mean
> equal values. IDs (user, client, app, token ids) are kept as Clerk returned them.

- Date: {dt.date.today().isoformat()}
- Clerk dev instance: `{host.split(".")[0]}.…` (Frontend API)
- Backend API: `{BAPI}`
- Redirect URI: `{REDIRECT_URI}`

## Instance configuration (from discovery)

| check | value |
|---|---|
| registration_endpoint (DCR) | {"yes" if md.get("registration_endpoint") else "no"} |
| client_id_metadata_document_supported (CIMD) | {md.get("client_id_metadata_document_supported")} |
| code_challenge_methods_supported | {", ".join(md.get("code_challenge_methods_supported") or [])} |
| scopes_supported | {" ".join(md.get("scopes_supported") or [])} |
| introspection_endpoint | {md.get("introspection_endpoint")} |
| revocation_endpoint | {md.get("revocation_endpoint")} |

Clients used:
{clients}

## Answers to the spike questions

| question | evidence | result |
|---|---|---|
| Opaque access token on the DCR path | `g1` token-code-exchange | access_token_is_jwt={observed("g1", "token-code-exchange", "access_token_is_jwt")} |
| Opaque access token on the CIMD path | `g5` token-code-exchange | access_token_is_jwt={observed("g5", "token-code-exchange", "access_token_is_jwt")} |
| Refresh token rotates | `g1-refreshed` token-refresh | rotated={observed("g1-refreshed", "token-refresh", "refresh_token_rotated")} |
| Old grant survives fresh consent | `g1-after-g2` | see rows below |
{row("Old grant after fresh consent: verify", "g1-after-g2", "bapi-verify")}
{row("revokeToken(access): access", "g2-after-revoke-access", "bapi-verify")}
{row("revokeToken(access): refresh", "g2-after-revoke-access", "token_info-refresh")}
{row("refresh after revokeToken(access)", "g2-refresh-after-revoke", "token-refresh")}
{row("revokeToken(refresh): access", "g1-after-revoke-refresh", "bapi-verify")}
{row("revokeToken(refresh): refresh", "g1-after-revoke-refresh", "token_info-refresh")}
{row("Old refresh token after revoke-then-reconnect", "g1-old-refresh-after-reconnect", "token-refresh")}
{row("Reconnected grant after the old-token attempt", "g3-after-old-refresh", "bapi-verify")}
{row("Same DCR client, second user", "g4", "bapi-verify")}
{row("Revoking user 2 leaves user 1 alone", "g3-after-g4-revoke", "bapi-verify")}

## Field stability

{stability_report("g1", "g1-refreshed", "g2")}

## Observations recorded during the run

{notes}

## Conclusions (fill in)

- Registry key for Agent Connections: …
- Does an old refresh token restore access after revoke-then-reconnect? …
- Can one DCR client ID serve many users? …
- Opaque tokens on DCR and CIMD: …
- ADR 0001: Accept with the key above, or amend with the fallback (block user+client until the old authorization can be invalidated or distinguished).

## Appendix: redacted captures

"""
    for path in sorted(CAPTURES.glob("*.json")):
        report += f"<details><summary>{path.name}</summary>\n\n```json\n{path.read_text(encoding='utf-8').strip()}\n```\n\n</details>\n\n"
    red = redactor(env, state)
    bad = lib.leaks(report, red.known)
    if bad:
        die(f"refusing to write the report: unredacted secret(s) {bad}")
    out = OUT / "findings-draft.md"
    out.write_text(report, encoding="utf-8")
    ok(f"wrote {out}")


def cmd_audit(args) -> None:
    env, state = load_env(), load_state()
    known = redactor(env, state).known
    hits = []
    for path in OUT.rglob("*"):
        if path.is_file() and path != STATE_FILE:
            for fp in lib.leaks(
                path.read_text(encoding="utf-8", errors="replace"), known
            ):
                hits.append(f"{path.relative_to(OUT)}: sha256:{fp}")
    if hits:
        die("raw secrets found in output:\n    " + "\n    ".join(hits))
    ok(
        f"no raw tokens or secrets in {OUT} (outside state.json), checked {len(known)} known secret(s)"
    )


def cmd_revoke_all(args) -> None:
    state = load_state()
    for name, grant in state["grants"].items():
        if grant.get("refresh_token") or grant.get("access_token"):
            which = "refresh" if grant.get("refresh_token") else "access"
            try:
                cmd_revoke(
                    argparse.Namespace(
                        grant=name, which=which, fapi=False, label=f"{name}-cleanup"
                    )
                )
            except SystemExit:
                pass


def cmd_wipe_state(args) -> None:
    if STATE_FILE.exists():
        STATE_FILE.unlink()
        ok(f"deleted {STATE_FILE} (raw tokens and client secrets)")
    else:
        ok("no state file")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser(
        "check-env", help="check backend/.env and Backend API access"
    ).set_defaults(fn=cmd_check_env)
    sub.add_parser(
        "discover", help="fetch OAuth metadata and check DCR/CIMD/scopes"
    ).set_defaults(fn=cmd_discover)
    s = sub.add_parser("register", help="register a client via DCR")
    s.add_argument("--client", required=True)
    s.add_argument(
        "--public",
        action="store_true",
        help="token_endpoint_auth_method=none (like Claude)",
    )
    s.add_argument("--scope", default=DEFAULT_SCOPE)
    s.set_defaults(fn=cmd_register)
    s = sub.add_parser("cimd-doc", help="write a CIMD client metadata document for URL")
    s.add_argument("--client", required=True)
    s.add_argument("--url", required=True)
    s.add_argument("--scope", default=DEFAULT_SCOPE)
    s.set_defaults(fn=cmd_cimd_doc)
    s = sub.add_parser("cimd-check", help="check the hosted CIMD document")
    s.add_argument("--client", required=True)
    s.set_defaults(fn=cmd_cimd_check)
    s = sub.add_parser(
        "authorize", help="authorization code + PKCE with a local callback"
    )
    s.add_argument("--client", required=True)
    s.add_argument("--grant", required=True)
    s.add_argument("--user", default="user1")
    s.add_argument("--scope", default=DEFAULT_SCOPE)
    s.add_argument("--prompt", help="OIDC prompt parameter, e.g. consent")
    s.add_argument(
        "--no-open",
        action="store_true",
        help="print the URL only (for a private window)",
    )
    s.add_argument("--timeout", type=int, default=600)
    s.set_defaults(fn=cmd_authorize)
    s = sub.add_parser(
        "inspect", help="BAPI verify, token_info (access+refresh), userinfo"
    )
    s.add_argument("--grant", required=True)
    s.add_argument("--label")
    s.add_argument("--skip-userinfo", action="store_true")
    s.set_defaults(fn=cmd_inspect)
    s = sub.add_parser("refresh", help="refresh_token grant")
    s.add_argument("--grant", required=True)
    s.add_argument("--label")
    s.add_argument("--expect-fail", action="store_true")
    s.set_defaults(fn=cmd_refresh)
    s = sub.add_parser(
        "revoke", help="oauthApplications.revokeToken (BAPI) on a grant's token"
    )
    s.add_argument("--grant", required=True)
    s.add_argument("--which", choices=["access", "refresh"], required=True)
    s.add_argument(
        "--fapi", action="store_true", help="use the FAPI revocation endpoint instead"
    )
    s.add_argument("--label")
    s.set_defaults(fn=cmd_revoke)
    s = sub.add_parser("note", help="record an observation for the report")
    s.add_argument("key")
    s.add_argument("text")
    s.set_defaults(fn=cmd_note)
    s = sub.add_parser(
        "compare", help="field stability across refresh vs fresh consent"
    )
    s.add_argument("--initial", default="g1")
    s.add_argument("--refreshed", default="g1-refreshed")
    s.add_argument("--fresh", default="g2")
    s.set_defaults(fn=cmd_compare)
    sub.add_parser("report", help="write out/findings-draft.md").set_defaults(
        fn=cmd_report
    )
    sub.add_parser("audit", help="scan out/ for raw secrets").set_defaults(fn=cmd_audit)
    sub.add_parser("revoke-all", help="revoke every grant still held").set_defaults(
        fn=cmd_revoke_all
    )
    sub.add_parser("wipe-state", help="delete out/state.json").set_defaults(
        fn=cmd_wipe_state
    )
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
