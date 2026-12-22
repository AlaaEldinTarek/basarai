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

3. From the repository root with Supabase CLI 3.6, replace the placeholder with the intended project reference. Check the target banner and the pending files. A project at 00015 needs 00016 through 00025. Stop if the history differs or includes a previously tested version of the queue migrations. Never mark migrations applied just to bypass a mismatch.

```powershell
$projectRef = 'YOUR_PROJECT_REF'
supabase db push --remote=$projectRef --dry-run
supabase db push --remote=$projectRef
```

4. Verify the push. Expect history through 00025, a public logo bucket, a private Generation bucket and a non-null four-argument dispatch function.

```sql
select max(version) from supabase_migrations.schema_migrations;
select id, public from storage.buckets where id in ('brand-assets', 'brand-generations');
select to_regprocedure('public.mark_generation_dispatched(uuid,uuid,uuid,uuid)');
```

5. If both original counts are zero, skip the image script. Otherwise verify that every public original has a matching Generation, and investigate any discrepancy. From `backend/` with the release dependencies and the same project's environment, run `python -m app.scripts.migrate_generations_to_private --copy-only`. Use `STORAGE_BUCKET=brand-assets` and `GENERATIONS_BUCKET=brand-generations`. Require zero missing and failed files.

## After deploying

Keep the old servers drained. Confirm the worker starts, existing history is readable, private links work and logos load. If images were copied, run `python -m app.scripts.migrate_generations_to_private` from `backend/` only after verifying the new app. This removes verified public copies. Check for zero remaining public Generation objects. Never remove the logo bucket.

Resume web writes on the new version only. Follow [MCP setup](mcp.md) before enabling agent access or spending. If the cutover fails, keep writes paused and preserve both copies. An old build cannot read private-only images. Reconcile dispatched Generations before any rollback or retry.
