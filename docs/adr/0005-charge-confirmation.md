# Require a server-issued Charge Confirmation after an Uncertain Outcome

A new key alone let an Agent Client start a paid attempt that could repeat an Uncertain Outcome's charge, with no human involved. Any Generation Request that may repeat that charge now needs a Charge Confirmation that Basar issues to the signed-in web user. This holds on every path, web and MCP alike. A warning or a client-supplied flag is not enough. This tightens the "confirmation and a new key" rule in [ADR 0004](0004-provider-spending.md).

## Considered Options

- **A flag on the tool call.** Rejected because the agent could set it without asking the user.
- **MCP elicitation.** Rejected for now because not every client supports it, and the answer would arrive through the client rather than Basar. It may later become a shortcut that still ends in a server-issued confirmation.

## Consequences

A request needs confirmation when either of these holds:
- it reuses an Uncertain Outcome as its **Based-On Generation**, even with changed inputs; or
- its effective generation inputs match an Uncertain Outcome for the same user and Brand within the 30-day idempotency window.

The match uses a duplicate-charge fingerprint kept separate from the idempotency fingerprint:
- It covers the normalized prompt (whitespace collapsed, case kept), provider, Platform Preset and Logo Mode.
- A Variation's or Edit's also covers its **Based-On Generation**, because it sends that Generation's image. Only a request sending the same image with the same instruction can repeat its charge. Without this, every Variation without a note would match every other one.
- Otherwise it leaves out the Based-On Generation, and it always leaves out the relationship kind, so changing only those cannot bypass confirmation. A Reuse sends no image, so a Reuse matches a new request with the same inputs.
- A change to the Brand Kit or logo alone doesn't make a request different.
- When this ships, Basar backfills fingerprints for existing Uncertain Outcomes from the last 30 days wherever their inputs are still stored.
- A fingerprint is kept for the 30-day window even if its Generation or Brand is deleted afterwards, so deleting an Uncertain Outcome cannot skip confirmation. Like the idempotency record, it holds no prompt text.

**Which provider errors count as an Uncertain Outcome.** A provider error after Dispatch rules out billing only where the provider documents that it does. Gemini documents that errors returned with an HTTP response aren't billed, so a Gemini rate or quota error with a response fails as `PROVIDER_RATE_LIMITED` and needs no confirmation. Other Gemini errors after Dispatch, such as 5xx, stay Uncertain Outcomes until we decide otherwise. OpenAI documents no such guarantee, so every OpenAI rate, quota or billing error after Dispatch is an Uncertain Outcome. So are errors without a provider response.

**Over MCP:**
- The request returns `CONFIRMATION_REQUIRED` with a link to the web app, and reserves nothing.
- The user approves or declines the pending request in Basar.
- A pending confirmation expires after 24 hours.
- The confirmation is bound to the user, Agent Connection, idempotency key and fingerprint. It is consumed atomically when the Generation Request is reserved, so nothing reaches Dispatch before approval.

**In the web app,** Basar issues the confirmation after its dialog, tied to the authenticated user and to that key and fingerprint.

**After a decline or expiry,** the key is kept for the 30-day idempotency window and answers `CONFIRMATION_DECLINED` or `CONFIRMATION_EXPIRED`. Basar purges the stored prompt once it is no longer needed.
