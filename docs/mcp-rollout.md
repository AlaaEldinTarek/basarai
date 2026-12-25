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

3. From the repository root with Supabase CLI 3.6, replace the placeholder with the intended project reference. Check the target banner and the pending files. A project at 00015 needs 00016 through 00030. A project already at 00025 needs 00026 through 00030, one at 00026 needs 00027 through 00030, one at 00027 needs 00028 through 00030, one at 00028 needs 00029 and 00030, and one at 00029 needs 00030. Stop if the history differs or includes a previously tested version of the queue migrations. Never mark migrations applied just to bypass a mismatch.

```powershell
$projectRef = 'YOUR_PROJECT_REF'
supabase db push --remote=$projectRef --dry-run
supabase db push --remote=$projectRef
```

4. Verify the push. Expect history through 00030, a public logo bucket, a private Generation bucket and a non-null four-argument dispatch function.

```sql
select max(version) from supabase_migrations.schema_migrations;
select id, public from storage.buckets where id in ('brand-assets', 'brand-generations');
select to_regprocedure('public.mark_generation_dispatched(uuid,uuid,uuid,uuid)');
select to_regprocedure('public.reserve_generation_request(uuid,text,text,uuid,text,text,text,text,int,int,text,text,text,text,uuid,int,int,int,uuid,text,text)');
select to_regprocedure('public.recorded_charge_confirmation_outcome(uuid,text,text,uuid)');
select to_regprocedure('public.complete_generation(uuid,uuid,text,text,text,text,boolean)');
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

The new backend calls the 18-argument `reserve_generation_request`, and an old backend or web app does not understand the confirmation outcomes. Roll out in this order:

1. Drain the old servers as in step 2 above: pause Generation creation and deletion and let in-flight calls finish.
2. Apply 00027 (`supabase db push`, as in step 3) and check that `reserve_generation_request` exists. Step 4 checks the signature after 00028; on a project stopping at 00027, check the 18-argument signature `(uuid,text,text,uuid,text,text,text,text,int,int,text,text,text,text,uuid,int,int,int)` instead.
3. Set `WEB_APP_URL`, then start the matching backend and frontend together. Do not restart an old build against the migrated database.

The migration:

- records a duplicate-charge fingerprint (a hash of Brand, normalised prompt, provider, Platform Preset and Logo Mode, never the prompt) for every Uncertain Outcome, kept for 30 days even if the Generation is deleted;
- backfills fingerprints for Uncertain Outcomes completed in the last 30 days;
- adds `charge_confirmations`, gates matching requests in `reserve_generation_request`, and lets the worker sweep expire undecided confirmations after 24 hours and purge records 30 days after they ended (expiry, decision, use or Brand deletion);
- cancels a Brand's undecided and unused confirmations and drops their prompts when the Brand is deleted.

Set `WEB_APP_URL` on the backend to the web app's public origin (for example `https://app.example.com`). The approval link sent to agents and the web app is `{WEB_APP_URL}/account/confirmations/{id}`; it defaults to `http://localhost:3001`.

Verify the backfill:

```sql
select count(*) from public.duplicate_charge_fingerprints;
select count(*) from public.generations
 where status = 'failed' and error_code = 'PROVIDER_OUTCOME_UNKNOWN'
   and completed_at > now() - interval '30 days';
```

The first count should be at least the second.

## Based-On Generations (00028)

00028 adds `based_on_generation_id` and `based_on_kind` to Generations and replaces the 18-argument `reserve_generation_request` with a 21-argument one. The new arguments are the Based-On Generation, its kind and an argument fingerprint. 00028 also adds `argument_fingerprints` (an array of prompt-free hashes) to `generation_requests`, `argument_fingerprint` to `charge_confirmations`, and the read-only `recorded_charge_confirmation_outcome` function. The reservation refuses a call with an unresolved prompt, provider, model, Platform Preset, size or Logo Mode. Roll out as for 00027: drain the old servers, apply 00028 and check that both `to_regprocedure` queries for 00028 in step 4 are not null, then start the matching backend and frontend together. A backend without this change cannot reserve against the migrated database.

Existing Generations get null in both columns. Deleting a Generation sets its descendants' `based_on_generation_id` to null and keeps `based_on_kind`.

## Clean copies (00029)

00029 adds `clean_image_path` and `clean_image_available` to Generations and replaces the five-argument `complete_generation` with a seven-argument one whose two new arguments have defaults. It also adds the two-pass cleanup functions described below. Roll it out in this order:

1. Apply 00029 (`supabase db push`, as in step 3) and check that the `complete_generation` query in step 4 is not null. Old workers can keep running meanwhile. Against the old schema the new worker's completions would fail, so the migration comes first.
2. Stop every server still running the old worker code, and confirm that none is left. Each one runs the old sweep, which clears a cleanup entry after a single removal and never removes the clean copy. If it swept while a new worker's clean copy was uploading, nothing would be left to remove that copy. Old and new workers must therefore never run at the same time.
3. Start the new servers. Unfinished Generations of the stopped servers are recovered when their leases expire.

Between steps 1 and 2, old workers keep completing against the migrated database. They omit the new arguments, so the database goes by Logo Mode: `none` and `prompt` Generations have a clean image, and `watermark` and `both` Generations are reuse-only, because their only stored image may carry the watermark. The new worker always passes the arguments, so a failed copy stays reuse-only.

- A new watermarked Generation keeps a private copy of its image from before the watermark at `brands/<brand>/generations/<id>.clean.png` in `brand-generations`. No API returns or signs it.
- A Generation without a watermark has no copy: its stored original is the clean image.
- If the copy cannot be stored, the Generation still succeeds, with `clean_image_available` false, and the provider is not called again.
- The copy is removed when its Generation or Brand is deleted, and the worker sweep removes leftovers.
- Once a worker has sent a completion, it never deletes the Generation's files until the outcome is settled: the completion committed, the Generation was deleted or failed (which queues cleanup), or the worker's lease-fenced failure won. While another worker holds the lease, the files stay; cleanup removes them if the Generation ends failed.
- The sweep removes a deleted Generation's files twice: once when its `generation_cleanup` entry appears, which stamps `files_removed_at`, and again at least ten minutes later, which clears the entry. An upload that was in flight during the first removal is caught by the second, even if its worker exits or cannot discard it.
- Generations made before 00029 keep their stored images and get no copy. Succeeded ones with Logo Mode `none` or `prompt` are marked as having a clean image. Those with `watermark` or `both` are not, because their stored original may carry the watermark.

## Variations and Edits (00030)

00030 replaces `reserve_generation_request` with the same 21 arguments and grants. For a `variation` or `edit`, it also checks that the Based-On Generation succeeded and still has a clean image. Otherwise it returns `SOURCE_IMAGE_UNAVAILABLE`, creating no request or Charge Confirmation. Replays, conflicts and recorded declines or expiries still answer first, and a source from another Brand is still not found.

1. Apply 00030 (`supabase db push`, as in step 3) once 00029's rollout is complete. Old servers never send `variation` or `edit`, so they can keep running.
2. Start the matching backend and frontend. The web app shows Variation and Edit only where the API returns `variation_and_edit_available: true`, so an old backend just shows Reuse.

Without 00030, a new backend still refuses an ineligible source before Dispatch. The worker cancels the job and refunds the Agent Allowance, but a request is recorded first. Apply 00030 before starting the new servers.

