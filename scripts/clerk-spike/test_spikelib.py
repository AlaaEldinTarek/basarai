"""Offline tests for the spike helpers: python3 -m unittest discover scripts/clerk-spike"""

import base64
import hashlib
import json
import unittest

import spikelib as lib

ACCESS = "oat_" + "A" * 40
REFRESH = "rt_opaque_refresh_value_123456"
CLERK_SK = "sk_test_" + "b" * 40


class RedactionTest(unittest.TestCase):
    def setUp(self):
        self.red = lib.Redactor([ACCESS, REFRESH, CLERK_SK])

    def test_secret_keys_become_fingerprints(self):
        out = self.red.obj(
            {
                "access_token": "whatever-token-value",
                "client_secret": "s3cr3t-value",
                "code": "auth-code-123",
                "client_id": "client_abc",
            }
        )
        self.assertEqual(
            out["access_token"], lib.redaction_marker("whatever-token-value")
        )
        self.assertTrue(out["client_secret"].startswith("<redacted sha256:"))
        self.assertTrue(out["code"].startswith("<redacted sha256:"))
        self.assertEqual(out["client_id"], "client_abc")

    def test_known_secret_is_redacted_inside_any_string(self):
        out = self.red.obj(
            {
                "error_description": f"token {REFRESH} was revoked",
                "url": f"https://x/cb?t={ACCESS}",
            }
        )
        dumped = json.dumps(out)
        self.assertNotIn(REFRESH, dumped)
        self.assertNotIn(ACCESS, dumped)
        self.assertIn(lib.fingerprint(REFRESH), dumped)

    def test_jwt_and_secret_key_shapes_are_redacted_without_being_known(self):
        jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1In0.c2lnbmF0dXJl"
        other_sk = "sk_test_" + "z" * 30
        out = lib.Redactor().obj({"note": f"{jwt} and {other_sk}"})
        self.assertNotIn(jwt, out["note"])
        self.assertNotIn(other_sk, out["note"])

    def test_pii_is_fingerprinted_but_ids_are_kept(self):
        out = self.red.obj({"email": "a@example.com", "name": "Ada", "sub": "user_123"})
        self.assertTrue(out["email"].startswith("<pii sha256:"))
        self.assertTrue(out["name"].startswith("<pii sha256:"))
        self.assertEqual(out["sub"], "user_123")

    def test_equal_values_keep_equal_markers(self):
        a = self.red.obj({"refresh_token": "same-value-xyz"})
        b = self.red.obj({"refresh_token": "same-value-xyz"})
        c = self.red.obj({"refresh_token": "other-value-xyz"})
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_nested_lists_and_non_strings(self):
        out = self.red.obj({"items": [{"token": "nested-secret-1"}, 3, None, True]})
        self.assertTrue(out["items"][0]["token"].startswith("<redacted"))
        self.assertEqual(out["items"][1:], [3, None, True])

    def test_leaks_reports_fingerprints_only(self):
        hits = lib.leaks(f"oops {ACCESS}", [ACCESS, REFRESH])
        self.assertEqual(hits, [lib.fingerprint(ACCESS)])
        self.assertEqual(
            lib.leaks(json.dumps(self.red.obj({"x": ACCESS})), [ACCESS]), []
        )

    def test_fingerprint_is_sha256_prefix(self):
        self.assertEqual(lib.fingerprint("abc"), hashlib.sha256(b"abc").hexdigest()[:8])


class DotenvTest(unittest.TestCase):
    def test_wizard_and_plain_formats(self):
        text = (
            "# comment\n\nCLERK_SECRET_KEY=sk_test_abc\n"
            "CLERK_ISSUER='https://x.clerk.accounts.dev'\n"
            "QUOTED=\"a b\"\nexport EXPORTED=1\nESC='it'\\''s'\nnot a line\n"
        )
        env = lib.parse_dotenv(text)
        self.assertEqual(env["CLERK_SECRET_KEY"], "sk_test_abc")
        self.assertEqual(env["CLERK_ISSUER"], "https://x.clerk.accounts.dev")
        self.assertEqual(env["QUOTED"], "a b")
        self.assertEqual(env["EXPORTED"], "1")
        self.assertEqual(env["ESC"], "it's")
        self.assertEqual(len(env), 5)


class PkceTest(unittest.TestCase):
    def test_challenge_is_s256_of_verifier(self):
        verifier, challenge = lib.pkce_pair()
        self.assertTrue(43 <= len(verifier) <= 128)
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        self.assertEqual(challenge, expected)

    def test_jwt_shape(self):
        self.assertTrue(lib.looks_like_jwt("eyJa.eyJb.c"))
        self.assertFalse(lib.looks_like_jwt(ACCESS))


class StabilityTest(unittest.TestCase):
    def test_classifies_each_field(self):
        initial = {
            "grant_id": "g_1",
            "id": "tok_1",
            "subject": "user_1",
            "scopes": ["b", "a"],
            "expiration": 1,
            "only_first": True,
        }
        refreshed = {
            "grant_id": "g_1",
            "id": "tok_2",
            "subject": "user_1",
            "scopes": ["a", "b"],
            "expiration": 2,
            "only_first": True,
        }
        fresh = {
            "grant_id": "g_2",
            "id": "tok_3",
            "subject": "user_1",
            "scopes": ["a", "b"],
            "expiration": 3,
            "consent_id": "c_9",
        }
        verdicts = {
            path: verdict
            for path, verdict, *_ in lib.stability(initial, refreshed, fresh)
        }
        self.assertEqual(verdicts["grant_id"], lib.CANDIDATE)
        self.assertEqual(verdicts["id"], lib.PER_TOKEN)
        self.assertEqual(verdicts["expiration"], lib.PER_TOKEN)
        self.assertEqual(verdicts["subject"], lib.CONSTANT)
        self.assertEqual(verdicts["scopes"], lib.CONSTANT)  # order-insensitive
        self.assertEqual(verdicts["consent_id"], lib.NEW_ON_CONSENT_ONLY)
        self.assertEqual(verdicts["only_first"], lib.ABSENT)

    def test_candidates_sort_first_and_nesting_flattens(self):
        rows = lib.stability(
            {"a": 1, "act": {"sub": "x"}},
            {"a": 1, "act": {"sub": "x"}},
            {"a": 1, "act": {"sub": "y"}},
        )
        self.assertEqual(rows[0][:2], ("act.sub", lib.CANDIDATE))

    def test_redacted_values_compare_by_fingerprint(self):
        red = lib.Redactor()
        a = red.obj({"refresh_token": "lineage-1-token"})
        c = red.obj({"refresh_token": "lineage-2-token"})
        rows = lib.stability(a, a, c)
        self.assertEqual(rows[0][1], lib.CANDIDATE)


if __name__ == "__main__":
    unittest.main()
