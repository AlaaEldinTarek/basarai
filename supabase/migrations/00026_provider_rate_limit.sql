alter table public.generations
  add column provider_rate_limited boolean not null default false,
  add constraint chk_generations_provider_rate_limited
    check (not provider_rate_limited or (
      status = 'failed' and dispatched_at is not null and error_code is not null
      and error_code in ('PROVIDER_RATE_LIMITED', 'PROVIDER_OUTCOME_UNKNOWN')
    ));

-- Record the cause in the same lease-fenced operation as the terminal result.
drop function public.fail_generation(uuid, uuid, text, text, text);
create function public.fail_generation(
  p_generation_id uuid,
  p_lease_id uuid,
  p_error_code text,
  p_error_message text,
  p_provider_request_id text default null,
  p_provider_rate_limited boolean default false
)
returns boolean language plpgsql security definer set search_path = public as $$
begin
  update generations
  set status = 'failed',
      error_code = p_error_code,
      provider_request_id = p_provider_request_id,
      error_message = left(coalesce(p_error_message, ''), 1000),
      provider_rate_limited = p_provider_rate_limited,
      completed_at = now(),
      lease_id = null,
      locked_until = null
  where id = p_generation_id and lease_id = p_lease_id and status = 'processing';
  if found then
    perform finish_generation_request(p_generation_id, 'failed');
    return true;
  end if;
  if not exists (select 1 from generations where id = p_generation_id) then
    perform finish_generation_request(p_generation_id, 'failed');
  end if;
  return false;
end;
$$;
revoke all on function public.fail_generation(uuid, uuid, text, text, text, boolean) from public, anon, authenticated;
grant execute on function public.fail_generation(uuid, uuid, text, text, text, boolean) to service_role;

-- A legacy RATE_LIMITED Generation was written by the provider error mapper.
-- Agent Allowance denials never created a Generation. The legacy mapper did
-- not retain the HTTP response needed to establish whether billing occurred.
-- Preserve the failed Generation, its Dispatch marker, and its reservation.
-- Treat its previous charge as uncertain for subsequent confirmation matching
-- only when the durable Dispatch marker exists. Leave older records without
-- that evidence untouched.
update public.generations
set error_code = 'PROVIDER_OUTCOME_UNKNOWN',
    error_message = 'The provider has reported a rate or quota limit. Check your provider account, limits and billing. Basar''s Agent Allowance was not the cause. You may have been charged. Confirm before trying again.',
    provider_rate_limited = true
where status = 'failed' and error_code = 'RATE_LIMITED' and dispatched_at is not null;
