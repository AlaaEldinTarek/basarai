# Clerk reconnection investigation (#13)

**Finding.** Use the conservative fallback in [ADR 0001](adr/0001-clerk-agent-connections.md). The registry must reject credentials from a disconnected authorization even after the same user reconnects the same client.

## Preflight

Initial discovery on the configured development issuer returned S256, no registration endpoint, no advertised CIMD support and none of the three Basar scopes. Discovery reports what clients can find. It cannot establish which token format a registration will receive.

After scope configuration, a second GET to `/.well-known/oauth-authorization-server` confirmed all three custom entries in `scopes_supported` (`brands:read`, `generations:read`, `generations:write`) and S256. DCR and CIMD were still unpublished. The dashboard showed JWT selected and Include Audience off.

The [Clerk Backend API schema](https://github.com/clerk/openapi-specs/blob/main/bapi/2021-02-05.yml) for `POST /oauth_applications/access_tokens/verify` includes an `id` in the Clerk IdP response. No explicit grant or refresh family identifier was apparent. Treat `id` as unproven until tested. Client and user identifiers alone cannot distinguish two authorizations by the same user.

## Live results for dynamic registration

Discovery subsequently advertised both registration paths. A confidential DCR client registered with Basic authentication, authorization code and refresh flows, S256 PKCE, all three custom scopes and offline access. The callback was `http://127.0.0.1:18765/callback` and the requested resource was `http://127.0.0.1:18765/mcp`. No image provider was involved.

Clerk issued opaque-format access tokens. Verification and introspection both succeeded for all four samples. Within this run aliases preserve equality, including for timestamps. The only apparent token identifier changed on refresh. Neither response exposed a reliable grant identifier.

| Sample | Verification id | client_id | subject / sub | aud | expiration | created_at / updated_at | iat |
| --- | --- | --- | --- | --- | --- | --- | --- |
| First consent | v1 | v2 | v3 | v8 | v9 | v10 | v11 |
| Refreshed | v13 | v2 | v3 | v8 | v14 | v11 | v15 |
| Fresh consent | v17 | v2 | v3 | v8 | v18 | v19 | v20 |
| Reconnect after revocation | v21 | v2 | v3 | v8 | v22 | v23 | v24 |

Redacted first sample from Backend API verification and token introspection, respectively

```json
{"object":"v0","id":"v1","client_id":"v2","subject":"v3","scopes":["v4","v5","v6","v7"],"aud":["v8"],"revoked":false,"revocation_reason":null,"expired":false,"expiration":"v9","created_at":"v10","updated_at":"v10"}
{"active":true,"aud":["v8"],"client_id":"v2","iat":"v11","scope":"v12","sub":"v3"}
```

The middle two samples returned the same scope set in the order v5, v6, v7, v4 and the introspection scope string alias v16. The last sample matched the first order. Other fields outside the table stayed constant.

After fresh consent, the Backend API accepted revocation of the first authorization by its latest refresh token and the second by its access token. After reconnect, attempts to refresh both older authorizations returned HTTP 400 `invalid_grant`. The test then revoked the reconnect authorization. This establishes the outcome for these two known authorizations only. A web disconnect may lack a token to revoke, and other grants may exist.

## Shared-client and omitted-scope control

A second development user authorized the same DCR client with no scope parameter in the authorization request. Verification showed a distinct subject (v26 versus v3) and the same client (v2). The runner revoked this grant by access token and exited successfully. Deleting the application would affect both users.

```json
{"object":"v0","id":"v25","client_id":"v2","subject":"v26","scopes":["v6","v7","v4","v5"],"aud":["v8"],"revoked":false,"revocation_reason":null,"expired":false,"expiration":"v27","created_at":"v28","updated_at":"v28"}
{"active":true,"aud":["v8"],"client_id":"v2","iat":"v29","scope":"v16","sub":"v26"}
```

The token response included `generations:write`. A read of `GET /v1/instance/oauth_application_settings` showed both default and allowed scopes included email, profile and all three Basar scopes. Remove write from the defaults and retest with fresh consent before claiming read-only behavior. The DCR registration itself requested write, so this first run does not isolate registration scope precedence.

## Corrected settings and CIMD preflight

The saved defaults now contain only the two Basar read scopes. Allowed scopes add generation write. The retest must check the issued scopes separately.

Clerk accepted pre-registration of a Gist URL, then returned `invalid_client` at authorization. The client details showed `explicitly_allowed` with `metadata_status: error`. GitHub served the JSON with media type `text/plain`, which Clerk rejected. Use a controlled HTTPS origin serving `application/json` with a matching client ID. The temporary Gist was deleted and its API returned 404. CIMD token issuance remains untested.

## DCR control after correcting defaults

A fresh DCR client registered with both read scopes, write and offline access. The authorization URL omitted scope. Verification still returned `generations:write`, `offline_access`, `brands:read` and `generations:read`. The opaque token matched the requested audience, introspection succeeded and the grant was revoked. No provider calls occurred. The earlier saved defaults alone do not explain the result.

Treat a missing authorization scope parameter as unsafe evidence of read-only consent. Test registration without write separately. Before enabling paid tools, require explicit approval for spending in Basar in addition to a valid write scope unless reliable consent evidence becomes available.

## CIMD result

A temporary GitHub Pages document served as application/json passed Clerk pre-registration. The public client advertised only both read scopes and offline access, used S256 and omitted scope during authorization. The callback was http://127.0.0.1:18767/callback. Backend verification succeeded for an opaque-format token with exactly offline_access, brands:read and generations:read. The audience matched http://127.0.0.1:18767/mcp. Clerk accepted revocation by access token. Token introspection using only the public client ID returned HTTP 401 request_unauthorized. Use Backend API verification for Basar. Aliases below are local to this run.

```json
{"object":"v0","id":"v1","client_id":"v2","subject":"v3","scopes":["v4","v5","v6"],"aud":["v7"],"revoked":false,"revocation_reason":null,"expired":false,"expiration":"v8","created_at":"v9","updated_at":"v9"}
{"error":"request_unauthorized","error_description":"[redacted]"}
```

The read-only CIMD and write-capable DCR registrations differed in requested scopes. Their outcomes cannot establish that registration method alone determines effective permissions. Only DCR underwent the refresh and reconnect sequence. Local-only disconnect and simultaneous cross-user revocation isolation remain application test cases.

## Reproduction and remaining checks

1. Use only disposable development users and clients. Record the initial onboarding settings and restore them after testing. Register one public DCR client and explicitly approve a second via a controlled HTTPS metadata document for CIMD.
2. For each path, use authorization code with S256 PKCE. Verify opaque token issuance and compare omitted scopes with explicit read and write consent. Use one client and the same user throughout each sequence.
3. Capture Clerk verification and token info for initial consent, refresh, and independent fresh consent. Replace sensitive fields with consistent per-run aliases before writing results. Check candidate identifiers across all three stages.
4. Separately revoke by access token and by refresh token. After fresh consent, test the previous authorization's latest refresh token and verify the new authorization still works. Include a local-only disconnect control where Clerk never received the revocation. Distinguish refresh rotation from revocation.
5. Use a second development user with the same DCR client ID. Check isolation on disconnect. Never delete a shared client as a revocation mechanism.
6. Record redacted responses and outcomes here. If authorization lineage cannot be verified, keep the pair blocked until old access can be independently invalidated. Do not call image providers.
