# Supabase cutover for MCP

Run from the release branch, before switching the web application to the new queue. Keep `MCP_ENABLED=false` and `MCP_GENERATION_ENABLED=false` through verification. The web worker uses the new schema even with MCP off.

## Before merging

1. Confirm the target in Supabase Dashboard and verify a recent restorable backup. Back up any Storage originals separately. Rehearse on staging if available.
2. Pause generation creation and deletion on every old server. Let in-flight calls finish. Run the following in SQL Editor. Investigate active rows before continuing. Migration 00020 treats unfinished work as potentially dispatched.

```sql
select version from supabase_migrations.schema_migrations order by version;
select count(*) filter (where status::text in ('pending', 'processing')) as active,
       count(*) filter (where image_path is not null) as originals
from public.generations;
select count(*) as public_originals from storage.objects
where bucket_id = 'brand-assets' and name like 'brands/%/generations/%';
```

3. From the repository root with Supabase CLI 3.6, replace the placeholder with the intended project reference. Check the target banner and the pending files. A project at 00015 needs 00016 through 00026. A project already at 00025 needs 00026. Stop if the history differs or includes a previously tested version of the queue migrations. Never mark migrations applied just to bypass a mismatch.

```powershell
$projectRef = 'YOUR_PROJECT_REF'
supabase db push --remote=$projectRef --dry-run
supabase db push --remote=$projectRef
```

4. Verify the push. Expect history through 00026, a public logo bucket, a private Generation bucket and a non-null four-argument dispatch function.

```sql
select max(version) from supabase_migrations.schema_migrations;
select id, public from storage.buckets where id in ('brand-assets', 'brand-generations');
select to_regprocedure('public.mark_generation_dispatched(uuid,uuid,uuid,uuid)');
```

5. If both original counts are zero, skip the image script. Otherwise verify that every public original has a matching Generation, and investigate any discrepancy. From `backend/` with the release dependencies and the same project's environment, run `python -m app.scripts.migrate_generations_to_private --copy-only`. Use `STORAGE_BUCKET=brand-assets` and `GENERATIONS_BUCKET=brand-generations`. Require zero missing and failed files.

## After deploying

Keep the old servers drained. Confirm the worker starts, existing history is readable, private links work and logos load. If images were copied, run `python -m app.scripts.migrate_generations_to_private` from `backend/` only after verifying the new app. This removes verified public copies. Check for zero remaining public Generation objects. Never remove the logo bucket.

Resume web writes on the new version only. Follow [MCP setup](mcp.md) before enabling agent access or spending. If the cutover fails, keep writes paused and preserve both copies. An old build cannot read private-only images. Reconcile dispatched Generations before any rollback or retry.

## Provider rate-limit follow-up (00026)

Apply migration 00026 on the target database **before deploying the new worker**. The new worker passes the cause to the six-argument failure RPC. Against the old schema its failure writes would fail, leaving recovery to classify an otherwise confirmed Gemini rejection as an Uncertain Outcome. It adds the stored `provider_rate_limited` cause and reclassifies legacy failed Generations with `RATE_LIMITED` and a recorded Dispatch marker to `PROVIDER_OUTCOME_UNKNOWN` because the old error mapper did not record the provider HTTP response needed to confirm no billing. Generation content, status, timestamps except `updated_at`, Dispatch markers and Agent Allowance reservations are preserved. Legacy records with no Dispatch marker retain their historical codes. Verify that no Dispatch-marked failed Generation retains the legacy code.

```sql
select count(*) from public.generations
where status = 'failed' and error_code = 'RATE_LIMITED' and dispatched_at is not null;
select to_regprocedure('public.fail_generation(uuid,uuid,text,text,text,boolean)');
```

New provider limits use `PROVIDER_RATE_LIMITED` when the documented rejection establishes no charge. If billing is uncertain, the Generation records `PROVIDER_OUTCOME_UNKNOWN` with provider-limit context. `RATE_LIMITED` remains reserved for Agent Allowance denials without a Generation. Verify with faked provider responses only.

## Charge Confirmation (00027)

Apply migration 00027 **before deploying the backend that calls the 15-argument `reserve_generation_request`**. The migration:

- records a duplicate-charge fingerprint (a hash of Brand, normalised prompt, provider, Platform Preset and Logo Mode, never the prompt) for every Uncertain Outcome, kept for 30 days even if the Generation is deleted;
- backfills fingerprints for Uncertain Outcomes completed in the last 30 days;
- adds `charge_confirmations`, gates matching requests in `reserve_generation_request`, and lets the worker sweep expire undecided confirmations after 24 hours and purge records after 30 days.

Set `WEB_APP_URL` on the backend to the web app's public origin (for example `https://app.example.com`). The approval link sent to agents and the web app is `{WEB_APP_URL}/account/confirmations/{id}`; it defaults to `http://localhost:3001`.

Verify the backfill:

```sql
select count(*) from public.duplicate_charge_fingerprints;
select count(*) from public.generations
 where status = 'failed' and error_code = 'PROVIDER_OUTCOME_UNKNOWN'
   and completed_at > now() - interval '30 days';
```

The first count should be at least the second.
