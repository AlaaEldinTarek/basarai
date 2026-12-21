# Use Clerk OAuth and enforce Agent Connections in Basar

**Proposed with the conservative fallback from [#13](https://github.com/AlaaEldinTarek/basarai/issues/13).** Implementation is tracked in [#12](https://github.com/AlaaEldinTarek/basarai/issues/12).

An Agent Client can spend money using a Brand's Provider Key. Verify opaque OAuth tokens with Clerk on each MCP request and check a local Agent Connection so users can disconnect immediately in Basar. Keep web sign-in unchanged.

## Consequences

Enforce read-only defaults in Basar. The live DCR test returned write access even with read-only instance defaults when the client registered for write and omitted scope at authorization. Require separate explicit spending approval in Basar before Dispatch. Validate the intended audience and granted scopes through Clerk's Backend API.

Scopes are `brands:read`, `generations:read` and `generations:write`. Clients that omit `scope` get the two read scopes, and paid work needs explicit `generations:write` consent, requested together with `generations:read` so polling works. Check ownership and Agent Access for every Brand operation, including history. Hide disabled Brands and return `NOT_FOUND` for them. Cancel queued work before Dispatch when the connection is revoked or Agent Access is turned off. Turning access back on never restarts cancelled work. Disconnecting cannot recall a provider call already sent or expire signed URLs already issued.

Do not cache positive verification results, so revocation takes effect on the next request. Never store raw access or refresh tokens. On disconnect, revoke locally first, then call Clerk's Backend API revocation where the token is available to us.

The [DCR test](../clerk-grant-spike.md) found that the verification ID changes on refresh. For clients without a verified grant identifier, key the local block by issuer, subject and client ID. Disconnect blocks all authorizations for that combination. Keep the block across fresh consent unless all earlier authorizations can be independently invalidated or distinguished. Never clear it based on a new token ID, timestamp or one successful revocation. Do not delete a shared OAuth application to disconnect one user.
