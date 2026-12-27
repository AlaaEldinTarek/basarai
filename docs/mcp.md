# Basar MCP setup

Keep MCP_ENABLED false in production until private Generation storage has been migrated and verified. Start with a development environment and a disposable Brand.

1. Apply the migrations through 00031 (including worker cleanup, provider rate-limit reclassification, Charge Confirmation, Based-On Generations, clean copies, and Variations and Edits) on the target environment, as in the [Supabase cutover](mcp-rollout.md). In Clerk Development open OAuth applications, then Scopes. Create and advertise brands:read (view Brands and Brand Kits), generations:read (view prompts and images) and generations:write (generate with your own OpenAI or Google account, charges may apply).
2. In Settings enable S256 PKCE, opaque access tokens, audience inclusion and consent. Use Basar branding. Publish CIMD and explicitly register the client metadata URL. Only enable DCR for clients requiring it. Keep unknown clients restricted. Default to both read scopes, allow write only when needed. Clerk includes offline access. See the [live findings](clerk-grant-spike.md).
3. Set MCP_ENABLED=true and MCP_RESOURCE_URL to the externally visible HTTPS URL ending in /mcp. HTTP is accepted only for loopback development. Supply CLERK_SECRET_KEY and CLERK_ISSUER from the same instance on the backend. Restart the server. The frontend proxy forwards MCP and resource metadata without a web session.
4. In the web app, enable Agent Access for the test Brand. Add the resource URL to a client, authorize, and call list_brands. Check that other Brands stay hidden. The client must request the exact resource as audience.
5. Under Account → Connected agents, check the client identifier, then Disconnect. Retry immediately and expect HTTP 401. The blocked client ID stays visible with a disconnect date. This action blocks all grants for the same user and client, including fresh consents. Use a disposable client for this test. The web session cannot revoke an external OAuth grant without its token. Basar retains no raw tokens.

A signed image link remains usable for up to 24 hours. A client can retain previews after disconnect. Keep real customer material out of development tests.

## Client setup

Replace https://basar.example/mcp with the exact configured resource URL. Use a publicly reachable HTTPS development deployment for hosted clients.

### Claude Code

```sh
claude mcp add --transport http basar https://basar.example/mcp
```

Use /mcp to authenticate. See [Claude Code MCP setup](https://code.claude.com/docs/en/mcp).

### Codex CLI

```sh
codex mcp add basar --url https://basar.example/mcp
codex mcp login basar
```

See [Codex MCP setup](https://developers.openai.com/codex/mcp).

### Claude.ai and Claude Desktop

In each client, open Settings → Connectors → Add custom connector. Set the name to Basar and paste the URL below. Select Connect and approve the requested read permissions. See [Anthropic's connector instructions](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

```text
https://basar.example/mcp
```

## Paid work and verification

Enable MCP_GENERATION_ENABLED only after verifying the worker and applying migrations through 00031. Require both generations:read and generations:write and explicit approval in Connected agents. Enabling spending allows this client to charge the user's OpenAI or Google account for eligible Brands. Authorization defaults alone do not prevent spending.

Call list_generation_options first. Use a new idempotency key per intentional Generation and reuse it for retries for 30 days after completion. The server waits up to MCP_GENERATION_WAIT_SECONDS (40 by default). Poll get_generation for pending or processing results. A timeout does not cancel work. Web requests return GENERATION_PENDING after 120 seconds if the queue is still processing. Retry with the original key. Deleting a queued Generation releases its running slot but preserves hourly and daily usage. A confirmed pre-dispatch cancellation refunds Agent Allowance. On PROVIDER_OUTCOME_UNKNOWN ask the user before trying a new key because billing may have occurred.

For 30 days after an Uncertain Outcome, a new request with the same Brand, prompt (ignoring extra whitespace), provider, Platform Preset and Logo Mode needs a Charge Confirmation. For a Variation or Edit the match also needs the same earlier Generation, because its image is sent too. The tool returns `CONFIRMATION_REQUIRED` with `confirmation_id`, `confirmation_url` and `retryable: true`. Nothing is reserved and no Agent Allowance is used. Confirmation outcomes are reported even when Agent Allowance is full. An approved request that hits the allowance returns `RATE_LIMITED` and stays approved, so retry it with the same key after `retry_after_seconds`. Give the user the link. Only they can approve, in the Basar web app. After they approve, retry with the same idempotency key and inputs. An approval covers that key from that Agent Connection only, once. `CONFIRMATION_DECLINED` means the user declined, and `CONFIRMATION_EXPIRED` means nobody decided within 24 hours. Both keys stay spent: do not retry them, and use a new key only if the user asks again. Deleting the uncertain Generation does not lift the requirement.

To build on an earlier Generation, pass `based_on_generation_id` with `kind: "reuse"` to generate_image. `kind` defaults to `"reuse"` when `based_on_generation_id` is given. Any of `prompt`, `provider`, `platform_preset` and `logo_mode` you omit are copied from the earlier Generation. The ones you pass replace them, including `logo_mode: "none"`. A new image without `based_on_generation_id` still needs `prompt`, `provider` and `platform_preset`. The idempotency key covers the inputs after inheritance, so omitting a field and passing its inherited value are the same request. A changed value is an `IDEMPOTENCY_CONFLICT`. If the earlier Generation is deleted, a retry with the arguments exactly as sent on an earlier call for that key still replays. That covers both the call that asked for a Charge Confirmation and the call that used it. get_generation shows the full prompt and settings you would inherit. The new Generation runs under today's Brand Kit. The earlier Generation must be a finished Generation of the same Brand, or the tool returns `NOT_FOUND`. Reusing an Uncertain Outcome always needs a Charge Confirmation, even with changed inputs. The idempotency key covers `based_on_generation_id` and `kind`, so reusing a key with a different Based-On Generation is an `IDEMPOTENCY_CONFLICT`. Once a key has a declined or expired Charge Confirmation, or the key was used with different inputs, that answer stays even if the earlier Generation is deleted. A pending or approved confirmation needs the earlier Generation to still exist. If the earlier Generation is missing or not yet finished when the call reads it, the tool returns `NOT_FOUND` and records nothing. Calls without these fields work as before. get_generation returns the full prompt and `based_on_generation_id` / `based_on_kind`. For an Uncertain Outcome, get_generation still returns the Generation's prompt and settings, with `warning_code: "PROVIDER_OUTCOME_UNKNOWN"`, the warning text and `requires_user_confirmation: true`. generate_image still fails with `PROVIDER_OUTCOME_UNKNOWN`. Deleting the earlier Generation keeps the new one: its `based_on_generation_id` becomes null and `based_on_kind` stays.

`kind: "variation"` and `kind: "edit"` send the earlier Generation's clean image to the provider, never its watermarked original. An edit needs `prompt`: the instruction for changing the image. A variation uses a fixed instruction, and `prompt` is an optional note added to it. Neither copies the earlier prompt; omitted `provider`, `platform_preset` and `logo_mode` are copied as for a reuse. Both need a succeeded Generation whose `variation_and_edit_available` is true. A failed, uncertain or reuse-only Generation returns `SOURCE_IMAGE_UNAVAILABLE`, and one from another Brand returns `NOT_FOUND`. Neither records anything or charges Agent Allowance. list_generation_options lists each provider's `based_on_kinds`. Charge Confirmation, Agent Allowance and idempotency work as for any Generation. If the earlier Generation is deleted while the new one is queued, it is cancelled before Dispatch and its Agent Allowance is refunded.

**Listing response change:** list_generations items no longer include `prompt_excerpt`, and they never include `prompt`. A listing carries no prompt text. Call get_generation with the Generation's `id` for its full prompt. The web app's REST history still returns `prompt_excerpt`.

If previews do not render, follow the signed URL.

For each client, record the client version, issuer, granted permissions, and whether the preview renders. Check hidden Brands, pagination, repeated keys, the hourly and daily caps, and disconnect while a job is queued. Use a fake provider for crash recovery and spending tests. Real-client compatibility is pending until these steps are exercised.

## Rate limits

- `RATE_LIMITED` is Basar's Agent Allowance denial. No Generation was reserved. Respect the returned retry-after hint.
- `PROVIDER_RATE_LIMITED` means the provider reported an account or quota limit and a documented HTTP rejection established that the request was not billed. Check the provider account, limits and billing. The dispatched attempt still counts against Agent Allowance.
- If the provider reported a limit after Dispatch but billing could not be ruled out, the tool returns `PROVIDER_OUTCOME_UNKNOWN` with provider-limit context and `requires_user_confirmation: true`. Ask before another paid attempt. Never automatically retry the provider with a new key.

Provider rate-limit errors preserve the plain-text message and add JSON text with the error code and Generation ID, also available in structured error content. Other errors retain their existing format. See the [Gemini billing FAQ](https://aistudio.google.com/docs/billing#am-i-charged-for-failed-requests) and [OpenAI 429 guidance](https://help.openai.com/en/articles/5955604-troubleshooting-api-rate-limits-and-429-errors).
