# Clerk spike #13 tooling

Runs the manual spike from [#13](https://github.com/AlaaEldinTarek/basarai/issues/13) against your Clerk development instance. The spike settles the open question in [ADR 0001](../../docs/adr/0001-clerk-agent-connections.md): which identifier stays the same across a refresh but changes on fresh consent, and whether a revoked authorization can come back. The wizard does every HTTP call and capture. You do the Dashboard settings and the browser sign-ins.

## Run it

From the repo root in WSL (Ubuntu):

```bash
scripts/env-wizard.sh              # once, if backend/.env lacks CLERK_SECRET_KEY / CLERK_ISSUER
scripts/clerk-spike/wizard.sh      # the whole spike, 16 stages
SPIKE_FROM=10 scripts/clerk-spike/wizard.sh   # resume at stage 10 (state is kept)
```

You need `python3` (standard library only, no venv) and a browser. `gh` is optional and only used to host the CIMD document as a temporary public gist. The script refuses any key that isn't `sk_test_`.

## What you do by hand

1. **Two test users** in the dev instance (Dashboard → Users). Emails like `you+clerk_test@example.com` accept the code `424242` in dev instances.
2. **OAuth applications → Settings**: choose **Opaque access tokens**, turn on **Publish DCR support** and **Publish CIMD support**, and set **Default scopes for dynamic clients** if you like. Write down the refresh-token grace period.
3. **OAuth applications → Scopes**: create `brands:read`, `generations:read` and `generations:write`.
4. **Applications tab**, after the script registers "Basar spike client A": make sure the three scopes are assigned to it and its consent screen is on.
5. **Browser sign-ins**: user 1 for grants g1, g2, g3 and g5, and user 2 in a private window for g4. Approve the consent screen each time and answer the wizard's y/N questions about what you saw.
6. **CIMD hosting**: let the wizard create a public gist, or serve `out/cimd-client.json` yourself at the HTTPS URL you give it.
7. **Review** `out/findings-draft.md`, fill in Conclusions, copy it to `docs/` (for example `docs/spikes/0013-clerk-grant-identity.md`), and commit it. Then update ADR 0001 yourself.
8. **Cleanup**: delete the spike apps in the Dashboard. The wizard offers to revoke grants, delete raw tokens and delete the gist.

## What the script does

| Stage | Automated calls |
|---|---|
| discovery | `/.well-known/oauth-authorization-server` and `openid-configuration`. Checks `registration_endpoint`, `client_id_metadata_document_supported`, S256 and the custom scopes. |
| register | DCR `POST registration_endpoint` (confidential, `client_secret_basic`), then looks up the Backend API app id with `GET /v1/oauth_applications`. |
| authorize | Authorization code + PKCE S256 with a callback on `http://127.0.0.1:8765/callback`. Exchanges the code and checks that the access token is not a JWT. |
| inspect | Backend API `POST /v1/oauth_applications/access_tokens/verify`, `POST /oauth/token_info` for the access and refresh tokens, and `GET /oauth/userinfo`. |
| refresh | `grant_type=refresh_token`. Records whether the refresh token rotated. |
| revoke | Backend API `POST /v1/oauth_applications/{id}/revoke_token` (what `oauthApplications.revokeToken()` wraps). Falls back to FAPI `/oauth/token/revoke` when no app id is found. |
| compare | Flattens the verify, token_info and userinfo responses for g1, g1 after refresh, and g2 (fresh consent). Marks each field as candidate (stable across refresh, changes on fresh consent), constant, changes on refresh, or absent. |
| report / audit | Writes `out/findings-draft.md` and scans `out/` for any raw secret. |

Grants: **g1** first consent → refresh → revoked via its refresh token; **g2** fresh consent, same user and client → revoked via its access token; **g3** reconnect after revoke, then g1's old refresh token is replayed; **g4** user 2 on the same DCR client; **g5** CIMD client.

## Secrets and output

- Secrets are read from the environment or `backend/.env`, never from arguments.
- Raw tokens, codes and the client secret live only in `out/state.json`, created with mode 0600. `out/` is gitignored. Use `spike.py wipe-state` to delete it.
- Every capture is redacted before it's written or printed. Tokens, secrets, codes, emails and names become `<redacted sha256:1a2b3c4d len=N>`, so you can compare identity across steps without seeing values. IDs (user, client, app and token IDs) are kept. A file containing a known raw secret is refused, not written.
- The authorize URL is printed. It holds only the PKCE challenge and state, nothing secret.

## Uncertain points (check these during the run)

- **`/oauth/token_info` client auth.** Clerk documents Basic auth with the client ID and secret. For a public client (CIMD), the script sends `client_id` in the form instead, which may be rejected. If so, record it: Basar would rely on the Backend API verify.
- **DCR scope assignment.** Clerk says advertising a scope doesn't assign it to an app. It's unclear whether a DCR client that asks for custom scopes gets them automatically, which is why stage 5 has you check.
- **Fresh consent.** Clerk says "a new consent doesn't revoke the tokens from an earlier consent". Whether the consent screen shows again for the same user and client, and whether `prompt=consent` is needed, is what stage 8 records. `spike.py authorize --prompt consent` is available.
- **Fields.** Clerk documents no grant, consent or lineage identifier. The verify response maps `id, client_id, subject, scopes, revoked, revocation_reason, expired, expiration, created_at, updated_at, aud, act, org_id, granted_orgs`. The compare step reports whatever actually comes back.
- **Replaying a rotated refresh token** (outside the grace period) makes Clerk revoke that whole authorization. The script never replays a rotated token. It only replays g1's current, revoked one.
- **CIMD record lookup.** CIMD clients are listed by the Backend API only with `client_id_metadata_document=true`, which the script sends. Gist raw URLs can be cached for a few minutes, so retry `cimd-check` if it fails right after creation. Loopback redirect URIs for CIMD aren't documented either way.
- **WSL2.** The Windows browser reaches the callback through WSL localhost forwarding. If it shows "can't connect", paste the address-bar URL into the terminal. Set `SPIKE_REDIRECT_URI` to change the port, and register the client again if you do.
- **Dashboard labels** are from Clerk's docs as of this writing and may differ slightly.

Sources: [How Clerk implements OAuth](https://clerk.com/docs/guides/configure/auth-strategies/oauth/how-clerk-implements-oauth), [Verify OAuth tokens](https://clerk.com/docs/guides/configure/auth-strategies/oauth/verify-oauth-tokens), [revokeToken()](https://clerk.com/docs/reference/backend/oauth-applications/revoke-token), [CIMD](https://clerk.com/docs/guides/configure/auth-strategies/oauth/client-id-metadata-documents), [SSO / token_info](https://clerk.com/docs/guides/configure/auth-strategies/oauth/single-sign-on), [DCR default scopes](https://clerk.com/changelog/2026-07-22-oauth-dcr-default-scopes).

## Tests

Offline, with no Clerk access needed:

```bash
python3 -m unittest discover -s scripts/clerk-spike -p 'test_*.py'
```

`test_spikelib.py` covers redaction, fingerprints, dotenv parsing, PKCE and the stability diff. `test_spike_flow.py` runs the whole CLI against a tiny fake Clerk and asserts that no raw token reaches `out/`. It tests the plumbing, not Clerk's behaviour.
