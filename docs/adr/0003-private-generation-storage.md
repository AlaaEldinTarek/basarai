# Serve Generations from a private bucket

Public links shared in agent transcripts remain usable indefinitely. Store originals and previews in a separate private `brand-generations` bucket and leave logos in public `brand-assets`. Authorize each read before issuing a 24-hour signed URL in either interface.

## Consequences

Before enabling MCP, migrate existing images, verify private copies and web downloads, then remove public copies. Keeping the old public URLs live would defeat expiry. Check web image caching against the intended access lifetime.

Disabling Agent Access stops new links. Existing links may work until expiry, and recipients can retain files and inline previews. Delete both stored files when deleting a Generation.
