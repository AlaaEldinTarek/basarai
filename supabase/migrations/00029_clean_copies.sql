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

-- complete_generation (00020) also records the clean image. The defaults keep
-- a call without them valid, and it records the Generation as reuse-only.
drop function public.complete_generation(uuid, uuid, text, text, text);

create function public.complete_generation(
  p_generation_id uuid,
  p_lease_id uuid,
  p_image_path text,
  p_preview_path text,
  p_provider_request_id text,
  p_clean_image_path text default null,
  p_clean_image_available boolean default false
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
      clean_image_available = coalesce(p_clean_image_available, false) or p_clean_image_path is not null,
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
