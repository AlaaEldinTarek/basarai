-- Clean images for Variation and Edit (ADR 0006).
--
-- A watermarked Generation keeps a private copy of its image from before the
-- watermark, at brands/<brand>/generations/<id>.clean.png in the private
-- generations bucket. It is never returned or signed for users, and it is
-- removed with its Generation and its Brand. An unwatermarked Generation's
-- stored original is already clean, so it needs no copy.
--
-- clean_image_available records whether Variation and Edit may use the
-- Generation's image: the copy when clean_image_path is set, the original
-- otherwise. A Generation whose copy could not be stored is still a
-- succeeded Generation, but it can only be reused.
alter table public.generations
  add column clean_image_path text,
  add column clean_image_available boolean not null default false,
  add constraint chk_generations_clean_image_path_format check (
    clean_image_path is null
    or clean_image_path = 'brands/' || brand_id || '/generations/' || id || '.clean.png'
  ),
  add constraint chk_generations_clean_image check (
    (not clean_image_available or status = 'succeeded')
    and (clean_image_path is null or clean_image_available)
  );

-- Generations made before this migration get no copy and keep their stored
-- images. Only a Logo Mode without a watermark is known to have left the
-- stored original clean; a watermark or both Logo Mode may have stamped it.
update public.generations
set clean_image_available = true
where status = 'succeeded'
  and image_path is not null
  and logo_mode in ('none', 'prompt');

-- complete_generation (00020) also records the clean image. A worker from
-- before this migration omits both arguments. Its none and prompt Logo Mode
-- images are unwatermarked originals, so they stay clean; its watermark and
-- both images may be stamped, so they are reuse-only. A worker that passes
-- p_clean_image_available is taken at its word, including an explicit false
-- after a failed copy.
drop function public.complete_generation(uuid, uuid, text, text, text);

create function public.complete_generation(
  p_generation_id uuid,
  p_lease_id uuid,
  p_image_path text,
  p_preview_path text,
  p_provider_request_id text,
  p_clean_image_path text default null,
  p_clean_image_available boolean default null
)
returns boolean
language plpgsql
security definer
set search_path = public
as $$
begin
  update generations
  set status = 'succeeded',
      image_path = p_image_path,
      preview_path = p_preview_path,
      provider_request_id = p_provider_request_id,
      clean_image_path = p_clean_image_path,
      clean_image_available = p_clean_image_path is not null
        or coalesce(p_clean_image_available, logo_mode in ('none', 'prompt')),
      completed_at = now(),
      lease_id = null,
      locked_until = null
  where id = p_generation_id and lease_id = p_lease_id and status = 'processing';
  if found then
    perform finish_generation_request(p_generation_id, 'succeeded');
    return true;
  end if;
  if not exists (select 1 from generations where id = p_generation_id) then
    perform finish_generation_request(p_generation_id, 'failed');
  end if;
  return false;
end;
$$;

revoke all on function public.complete_generation(uuid, uuid, text, text, text, text, boolean)
  from public, anon, authenticated;
grant execute on function public.complete_generation(uuid, uuid, text, text, text, text, boolean)
  to service_role;

-- A clean copy can land after its Generation is deleted: the worker's upload
-- may be in flight when the sweep removes the files. Removing the files
-- once and dropping the cleanup entry would strand that late copy if the
-- worker then exits or its own discard fails. So the sweep removes the
-- files twice: the first removal stamps the entry, and a removal at least
-- ten minutes later clears it. Ten minutes is far longer than one storage
-- upload (the client times out after 30 seconds), and the worker checks
-- that it still holds the job right before each upload.
alter table public.generation_cleanup add column files_removed_at timestamptz;

create function public.due_generation_cleanup(p_limit integer default 100)
returns setof public.generation_cleanup
language sql
security definer
set search_path = public
as $$
  select *
  from generation_cleanup
  where files_removed_at is null or files_removed_at <= now() - interval '10 minutes'
  order by files_removed_at nulls first, generation_id
  limit p_limit;
$$;

create function public.record_generation_cleanup(p_generation_id uuid)
returns void
language plpgsql
security definer
set search_path = public
as $$
begin
  delete from generation_cleanup
  where generation_id = p_generation_id and files_removed_at <= now() - interval '10 minutes';
  if not found then
    update generation_cleanup
    set files_removed_at = coalesce(files_removed_at, now())
    where generation_id = p_generation_id;
  end if;
end;
$$;

revoke all on function public.due_generation_cleanup(integer) from public, anon, authenticated;
grant execute on function public.due_generation_cleanup(integer) to service_role;
revoke all on function public.record_generation_cleanup(uuid) from public, anon, authenticated;
grant execute on function public.record_generation_cleanup(uuid) to service_role;
