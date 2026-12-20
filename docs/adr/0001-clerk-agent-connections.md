# Use Clerk OAuth and enforce Agent Connections in Basar

**Proposed pending the Clerk reconnection spike ([#13](https://github.com/AlaaEldinTarek/basarai/issues/13)).** Implementation is tracked in [#12](https://github.com/AlaaEldinTarek/basarai/issues/12).

An Agent Client can spend money using a Brand's Provider Key. Verify opaque OAuth tokens with Clerk on each MCP request and check a local Agent Connection so users can disconnect immediately in Basar. Keep web sign-in unchanged.

## Consequences

Scopes are `brands:read`, `generations:read` and `generations:write`. Clients that omit `scope` get the two read scopes, and paid work needs explicit `generations:write` consent, requested together with `generations:read` so polling works. Check ownership and Agent Access for every Brand operation, including history. Hide disabled Brands and return `NOT_FOUND` for them. Cancel queued work before Dispatch when the connection is revoked or Agent Access is turned off. Turning access back on never restarts cancelled work. Disconnecting cannot recall a provider call already sent or expire signed URLs already issued.

Do not cache positive verification results, so revocation takes effect on the next request. Never store raw access or refresh tokens. On disconnect, revoke locally first, then call Clerk's Backend API revocation where the token is available to us.

Before choosing the registry key, test whether an identifier survives refresh and changes on fresh consent. Verify that old refresh tokens cannot restore access after reconnection. If that fails, keep the user and client blocked until the old authorization can be invalidated or distinguished. A new local row alone cannot prove fresh consent. Do not assume a dynamically registered OAuth application belongs to one user, so deleting it is not a per-user revocation tool.
