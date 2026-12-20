"""End-to-end run of spike.py against a tiny fake Clerk, fully offline.

It proves the plumbing (PKCE callback, token storage, captures, compare,
report, audit) and that no raw token reaches out/. It says nothing about how
real Clerk behaves: that's what the spike is for.
"""

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

HERE = Path(__file__).resolve().parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeClerk(BaseHTTPRequestHandler):
    grants: ClassVar[dict] = {}  # grant_id -> {"access", "refresh", "revoked", "sub"}
    codes: ClassVar[dict] = {}
    clients: ClassVar[dict] = {}
    base = ""

    def log_message(self, *a):
        pass

    def _json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if self.headers.get("Content-Type", "").startswith("application/json"):
            return json.loads(raw)
        return dict(urllib.parse.parse_qsl(raw))

    def _find(self, token):
        for gid, g in self.grants.items():
            if token in (g["access"], g["refresh"]):
                return gid, g
        return None, None

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path.startswith("/.well-known/"):
            return self._json(
                200,
                {
                    "issuer": self.base,
                    "authorization_endpoint": f"{self.base}/oauth/authorize",
                    "token_endpoint": f"{self.base}/oauth/token",
                    "registration_endpoint": f"{self.base}/oauth/register",
                    "introspection_endpoint": f"{self.base}/oauth/token_info",
                    "revocation_endpoint": f"{self.base}/oauth/token/revoke",
                    "userinfo_endpoint": f"{self.base}/oauth/userinfo",
                    "client_id_metadata_document_supported": True,
                    "code_challenge_methods_supported": ["S256"],
                    "scopes_supported": [
                        "openid",
                        "offline_access",
                        "brands:read",
                        "generations:read",
                        "generations:write",
                    ],
                },
            )
        if u.path == "/oauth/authorize":
            q = dict(urllib.parse.parse_qsl(u.query))
            code = secrets.token_hex(8)
            self.codes[code] = q
            loc = f"{q['redirect_uri']}?{urllib.parse.urlencode({'code': code, 'state': q['state']})}"
            self.send_response(302)
            self.send_header("Location", loc)
            return self.end_headers()
        if u.path == "/v1/oauth_applications":
            return self._json(
                200,
                {
                    "data": [
                        {"id": f"oa_{cid[-4:]}", "client_id": cid, "client_secret": sec}
                        for cid, sec in self.clients.items()
                    ],
                    "total_count": len(self.clients),
                },
            )
        if u.path == "/oauth/userinfo":
            _, g = self._find(self.headers.get("Authorization", "")[7:])
            return (
                self._json(200, {"sub": g["sub"], "email": "a@example.com"})
                if g
                else self._json(401, {})
            )
        self._json(404, {})

    def _issue(self, gid, sub):
        g = self.grants.setdefault(gid, {"sub": sub, "revoked": False})
        g["access"], g["refresh"] = (
            "oat_" + secrets.token_hex(20),
            "rt_" + secrets.token_hex(20),
        )
        return {
            "access_token": g["access"],
            "refresh_token": g["refresh"],
            "token_type": "bearer",
            "scope": "openid brands:read",
            "expires_in": 86400,
        }

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        b = self._body()
        if u.path == "/oauth/register":
            cid, sec = (
                "client_" + secrets.token_hex(6),
                "secret_" + secrets.token_hex(16),
            )
            self.clients[cid] = sec
            return self._json(
                201, {"client_id": cid, "client_secret": sec, "scope": b.get("scope")}
            )
        if u.path == "/oauth/token":
            if b["grant_type"] == "authorization_code":
                self.codes.pop(b["code"])
                return self._json(
                    200, self._issue("grant_" + secrets.token_hex(4), "user_1")
                )
            gid, g = self._find(b["refresh_token"])
            if not g or g["revoked"]:
                return self._json(
                    400,
                    {
                        "error": "invalid_grant",
                        "error_description": f"bad {b['refresh_token']}",
                    },
                )
            return self._json(200, self._issue(gid, g["sub"]))
        if u.path == "/oauth/token_info":
            gid, g = self._find(b["token"])
            return self._json(
                200,
                {
                    "active": bool(g and not g["revoked"]),
                    "sub": g and g["sub"],
                    "grant": gid,
                },
            )
        if u.path == "/v1/oauth_applications/access_tokens/verify":
            gid, g = self._find(b["access_token"])
            if not g:
                return self._json(404, {"errors": [{"code": "resource_not_found"}]})
            return self._json(
                200,
                {
                    "id": "oat_id_" + g["access"][-6:],
                    "subject": g["sub"],
                    "revoked": g["revoked"],
                    "lineage": gid,
                },
            )
        if u.path.endswith("/revoke_token"):
            _, g = self._find(b["token"])
            if g:
                g["revoked"] = True
            return self._json(200, {})
        self._json(404, {})


class SpikeFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeClerk)
        FakeClerk.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = {
            **os.environ,
            "CLERK_SECRET_KEY": "sk_test_" + "f" * 40,
            "CLERK_ISSUER": FakeClerk.base,
            "CLERK_API_URL": FakeClerk.base + "/v1",
            "SPIKE_OUT": self.tmp.name,
            "SPIKE_REDIRECT_URI": f"http://127.0.0.1:{free_port()}/callback",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def spike(self, *args, ok=True):
        r = subprocess.run(
            [sys.executable, str(HERE / "spike.py"), *args],
            check=False,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    @staticmethod
    def browse(url):
        urllib.request.urlopen(url).close()

    def authorize(self, grant):
        out = []
        with subprocess.Popen(
            [
                sys.executable,
                str(HERE / "spike.py"),
                "authorize",
                "--client",
                "A",
                "--grant",
                grant,
                "--no-open",
                "--timeout",
                "30",
            ],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        ) as p:
            for line in p.stdout:
                out.append(line)
                if (
                    "/oauth/authorize?" in line
                ):  # play the browser: follow the redirect to the callback
                    threading.Timer(0.5, self.browse, [line.strip()]).start()
        self.assertEqual(p.returncode, 0, "".join(out))
        return "".join(out)

    def test_full_flow_writes_redacted_captures_and_report(self):
        self.spike("check-env")
        self.spike("discover")
        self.spike("register", "--client", "A")
        self.assertIn("access token is opaque", self.authorize("g1"))
        self.spike("inspect", "--grant", "g1")
        self.spike("refresh", "--grant", "g1", "--label", "g1-refreshed")
        self.spike("inspect", "--grant", "g1", "--label", "g1-refreshed")
        self.authorize("g2")
        self.spike("inspect", "--grant", "g2")
        compared = self.spike("compare")
        self.assertIn(
            "`lineage`", compared.split("Registry-key candidates:")[1].splitlines()[0]
        )
        self.spike("revoke", "--grant", "g1", "--which", "refresh")
        out = self.spike(
            "refresh",
            "--grant",
            "g1",
            "--expect-fail",
            "--label",
            "g1-old-refresh-after-reconnect",
        )
        self.assertIn("✓ refresh failed", out)
        self.spike("note", "consent-g2", "consent screen shown again")
        self.spike("report")
        self.spike("audit")

        state = json.loads(
            (Path(self.tmp.name) / "state.json").read_text(encoding="utf-8")
        )
        raw = [
            g[k]
            for g in state["grants"].values()
            for k in ("access_token", "refresh_token")
        ]
        raw += [c["client_secret"] for c in state["clients"].values()]
        for path in Path(self.tmp.name).rglob("*"):
            if path.is_file() and path.name != "state.json":
                text = path.read_text(encoding="utf-8")
                for secret in raw:
                    self.assertNotIn(secret, text, path.name)
        report = (Path(self.tmp.name) / "findings-draft.md").read_text(encoding="utf-8")
        self.assertIn("consent screen shown again", report)
        self.assertNotIn("a@example.com", report)

        if os.environ.get(
            "SPIKE_TEST_KEEP"
        ):  # inspect a sample draft: SPIKE_TEST_KEEP=/some/dir
            Path(os.environ["SPIKE_TEST_KEEP"], "findings-draft.md").write_text(
                report, encoding="utf-8"
            )
        self.spike("wipe-state")
        self.assertFalse((Path(self.tmp.name) / "state.json").exists())


if __name__ == "__main__":
    unittest.main()
