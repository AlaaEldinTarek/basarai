# Basar MCP setup

Keep MCP_ENABLED false in production until private Generation storage has been migrated and verified. Start with a development environment and a disposable Brand.

1. Apply the migrations through the Agent Connection registry on the target environment. In Clerk Development open OAuth applications, then Scopes. Create and advertise brands:read (view Brands and Brand Kits), generations:read (view prompts and images) and generations:write (generate with your own OpenAI or Google account, charges may apply).
2. In Settings enable S256 PKCE, opaque access tokens, audience inclusion and consent. Use Basar branding. Publish CIMD and explicitly register the client metadata URL. Only enable DCR for clients requiring it. Keep unknown clients restricted. Default to both read scopes, allow write only when needed. Clerk includes offline access. See the [live findings](clerk-grant-spike.md).
3. Set MCP_ENABLED=true and MCP_RESOURCE_URL to the externally visible HTTPS URL ending in /mcp. HTTP is accepted only for loopback development. Supply CLERK_SECRET_KEY and CLERK_ISSUER from the same instance on the backend. Restart the server. The frontend proxy forwards MCP and resource metadata without a web session.
4. In the web app, enable Agent Access for the test Brand. Add the resource URL to a client, authorize, and call list_brands. Check that other Brands stay hidden. The client must request the exact resource as audience.
5. Under Account → Connected agents, check the client identifier, then Disconnect. Retry immediately and expect HTTP 401. This action blocks all grants for the same user and client, including fresh consents. Use a disposable client for this test. The web session cannot revoke an external OAuth grant without its token. Basar retains no raw tokens.

A signed image link remains usable for up to 24 hours. A client can retain previews after disconnect. Keep real customer material out of development tests.
