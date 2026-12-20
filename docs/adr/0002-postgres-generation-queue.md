# Run a shared Generation queue in PostgreSQL

Provider calls can outlast MCP requests, and a deployment can interrupt in-memory work. Persist work in Supabase PostgreSQL and run a worker inside FastAPI so web and MCP share recovery and post-processing without operating a separate broker.

## Consequences

The web endpoint waits for completion and keeps its current REST contract. MCP waits up to a configurable 40 seconds before returning the Generation ID and current status for polling. Client timeouts leave work intact. Queue time adds to provider latency, so neither workload may starve the other. Each container runs a configurable number of provider calls (default 6). Waiting web jobs are claimed first, and agent jobs never take the last configurable number of slots (default 2), which stay reserved for web. Agent jobs can still use every slot web isn't using, and the per-user Agent Allowance concurrency limit still applies. Validate these settings at startup, and enforce them in the claim query so they hold across workers and containers.

Deleting a Brand cancels its queued work before Dispatch. Work already dispatched runs to completion, but its result is discarded. Before each upload and before completion, check that the Brand still exists so a deleted Brand's files are never recreated. The periodic sweep removes orphaned files.

Claim work with `FOR UPDATE SKIP LOCKED` and renew a time-limited lease. Require the current lease identifier for dispatch and completion. On startup and periodically, recover expired leases using the [paid retry rules](0004-provider-spending.md).
