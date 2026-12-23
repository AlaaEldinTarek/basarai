-- Charge Confirmation (ADR 0005).
-- A Generation Request whose effective inputs match an Uncertain Outcome for
-- the same user and Brand within 30 days needs a server-issued confirmation
-- from the signed-in web user before anything is reserved.

-- Duplicate-charge fingerprint: the normalized prompt (whitespace collapsed,
-- case kept), provider, Platform Preset and Logo Mode. It leaves out the
-- Brand Kit, the logo and any Based-On Generation, so changing only those
-- cannot bypass confirmation. Computed only here, so every caller agrees.
create function public.duplicate_charge_fingerprint(
  p_prompt text, p_provider text, p_platform_preset text, p_logo_mode text
) returns text language sql immutable set search_path = '' as $$
  select encode(sha256(convert_to(jsonb_build_array(
    regexp_replace(regexp_replace(p_prompt, '^\s+|\s+$', '', 'g'), '\s+', ' ', 'g'),
    p_provider, p_platform_preset, p_logo_mode
  )::text, 'UTF8')), 'hex');
$$;

-- One row per Uncertain Outcome. No foreign key to the Generation or Brand,
-- so deleting either keeps the requirement for the 30-day window. No prompt.
create table public.duplicate_charge_fingerprints (
  generation_id uuid primary key,
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  brand_id uuid not null,
  fingerprint text not null,
  recorded_at timestamptz not null default now(),
  constraint chk_duplicate_charge_fingerprints_format check (fingerprint ~ '^[0-9a-f]{64}$')
);
create index idx_duplicate_charge_fingerprints_match
  on public.duplicate_charge_fingerprints (user_id, brand_id, fingerprint, recorded_at);
alter table public.duplicate_charge_fingerprints enable row level security;
alter table public.duplicate_charge_fingerprints force row level security;
revoke all on public.duplicate_charge_fingerprints from public, anon, authenticated;
grant all on public.duplicate_charge_fingerprints to service_role;

create function public.record_duplicate_charge_fingerprint() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  insert into duplicate_charge_fingerprints (generation_id, user_id, brand_id, fingerprint, recorded_at)
  select new.id, b.owner_user_id, new.brand_id,
    duplicate_charge_fingerprint(new.prompt, new.provider::text, new.platform_preset::text, new.logo_mode::text),
    coalesce(new.completed_at, now())
  from brands b where b.id = new.brand_id
  on conflict (generation_id) do nothing;
  return null;
end;
$$;
create trigger record_uncertain_outcome
  after insert or update of status, error_code on public.generations
  for each row when (new.status = 'failed' and new.error_code = 'PROVIDER_OUTCOME_UNKNOWN')
  execute function public.record_duplicate_charge_fingerprint();

-- Backfill Uncertain Outcomes from the last 30 days whose inputs are stored.
create function public.backfill_duplicate_charge_fingerprints() returns integer
language sql security definer set search_path = public as $$
  with added as (
    insert into duplicate_charge_fingerprints (generation_id, user_id, brand_id, fingerprint, recorded_at)
    select g.id, b.owner_user_id, g.brand_id,
      duplicate_charge_fingerprint(g.prompt, g.provider::text, g.platform_preset::text, g.logo_mode::text),
      coalesce(g.completed_at, g.updated_at)
    from generations g join brands b on b.id = g.brand_id
    where g.status = 'failed' and g.error_code = 'PROVIDER_OUTCOME_UNKNOWN'
      and g.prompt is not null
      and coalesce(g.completed_at, g.updated_at) >= now() - interval '30 days'
    on conflict (generation_id) do nothing
    returning 1
  )
  select count(*)::integer from added;
$$;
select public.backfill_duplicate_charge_fingerprints();

-- A pending, approved, declined, expired or consumed confirmation for one
-- (user, idempotency key). Bound to the Agent Connection (null for the web
-- app) and the request's idempotency fingerprint. The prompt is kept only
-- while the user still has to decide.
create table public.charge_confirmations (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  agent_connection_id uuid references public.agent_connections(id) on delete cascade,
  idempotency_key text not null,
  request_fingerprint text not null,
  brand_id uuid not null,
  uncertain_generation_id uuid not null,
  state text not null default 'pending',
  pending_request jsonb,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null default now() + interval '24 hours',
  decided_at timestamptz,
  consumed_at timestamptz,
  constraint uq_charge_confirmations_user_key unique (user_id, idempotency_key),
  constraint chk_charge_confirmations_state
    check (state in ('pending', 'approved', 'declined', 'expired', 'consumed')),
  constraint chk_charge_confirmations_pending_request
    check (pending_request is null or state = 'pending'),
  constraint chk_charge_confirmations_decided
    check ((state = 'pending') = (decided_at is null)),
  constraint chk_charge_confirmations_consumed
    check ((state = 'consumed') = (consumed_at is not null))
);
create index idx_charge_confirmations_pending
  on public.charge_confirmations (user_id, expires_at) where state = 'pending';
alter table public.charge_confirmations enable row level security;
alter table public.charge_confirmations force row level security;
revoke all on public.charge_confirmations from public, anon, authenticated;
grant all on public.charge_confirmations to service_role;

-- The web user's decision. Only a pending, unexpired confirmation can change.
create function public.decide_charge_confirmation(p_user uuid, p_confirmation uuid, p_approve boolean)
returns text language plpgsql security definer set search_path = public as $$
declare c charge_confirmations%rowtype;
begin
  select * into c from charge_confirmations
  where id = p_confirmation and user_id = p_user for update;
  if not found then return 'not_found'; end if;
  if c.state = 'pending' and c.expires_at <= now() then
    update charge_confirmations set state = 'expired', decided_at = now(), pending_request = null
    where id = c.id;
    return 'expired';
  end if;
  if c.state <> 'pending' then return c.state; end if;
  update charge_confirmations
  set state = case when p_approve then 'approved' else 'declined' end,
      decided_at = now(), pending_request = null
  where id = c.id;
  return case when p_approve then 'approved' else 'declined' end;
end;
$$;

-- reserve_generation_request gains the Charge Confirmation gate and the
-- caller's Agent Connection. New outcomes, none of which reserve anything:
--   'confirmation_required' - the user must approve confirmation_id first
--   'confirmation_declined' / 'confirmation_expired' - this key is spent
-- An approved confirmation is consumed in the same transaction that reserves.
drop function public.reserve_generation_request(UUID, TEXT, TEXT, UUID, TEXT, TEXT, TEXT, TEXT, INT, INT, TEXT, TEXT, TEXT, TEXT);
create function public.reserve_generation_request(
  p_user_id uuid,
  p_idempotency_key text,
  p_fingerprint text,
  p_brand_id uuid,
  p_prompt text,
  p_provider text,
  p_model text,
  p_platform_preset text,
  p_width int,
  p_height int,
  p_logo_mode text,
  p_source text,
  p_client_name text default null,
  p_client_version text default null,
  p_agent_connection_id uuid default null
)
returns table (outcome text, request_id uuid, generation_id uuid, state text, confirmation_id uuid)
language plpgsql security definer set search_path = public as $$
declare
  v_generation_id uuid := gen_random_uuid();
  v_request generation_requests%rowtype;
  v_confirmation charge_confirmations%rowtype;
  v_uncertain uuid;
begin
  -- One decision per (user, key) at a time: confirmation and reservation
  -- cannot interleave between concurrent calls.
  perform pg_advisory_xact_lock(hashtextextended('generation-request:' || p_user_id::text || ':' || p_idempotency_key, 0));

  delete from generation_requests r
  where r.user_id = p_user_id
    and r.idempotency_key = p_idempotency_key
    and r.finished_at < now() - interval '30 days';

  select * into v_request from generation_requests r
  where r.user_id = p_user_id and r.idempotency_key = p_idempotency_key;
  if found then
    return query select
      case when v_request.fingerprint = p_fingerprint then 'replay' else 'conflict' end,
      v_request.id, v_request.generation_id, v_request.state, null::uuid;
    return;
  end if;

  select * into v_confirmation from charge_confirmations c
  where c.user_id = p_user_id and c.idempotency_key = p_idempotency_key
  for update;
  if found then
    if v_confirmation.request_fingerprint <> p_fingerprint
       or v_confirmation.agent_connection_id is distinct from p_agent_connection_id then
      return query select 'conflict'::text, null::uuid, null::uuid, null::text, v_confirmation.id;
      return;
    end if;
    if v_confirmation.state in ('pending', 'approved') and v_confirmation.expires_at <= now() then
      update charge_confirmations
      set state = 'expired', decided_at = coalesce(decided_at, now()), pending_request = null
      where id = v_confirmation.id;
      v_confirmation.state := 'expired';
    end if;
    if v_confirmation.state = 'pending' then
      return query select 'confirmation_required'::text, null::uuid, null::uuid, null::text, v_confirmation.id;
      return;
    elsif v_confirmation.state = 'declined' then
      return query select 'confirmation_declined'::text, null::uuid, null::uuid, null::text, v_confirmation.id;
      return;
    elsif v_confirmation.state <> 'approved' then
      return query select 'confirmation_expired'::text, null::uuid, null::uuid, null::text, v_confirmation.id;
      return;
    end if;
    update charge_confirmations set state = 'consumed', consumed_at = now()
    where id = v_confirmation.id;
  else
    select f.generation_id into v_uncertain
    from duplicate_charge_fingerprints f
    where f.user_id = p_user_id and f.brand_id = p_brand_id
      and f.fingerprint = duplicate_charge_fingerprint(p_prompt, p_provider, p_platform_preset, p_logo_mode)
      and f.recorded_at >= now() - interval '30 days'
    order by f.recorded_at desc
    limit 1;
    if found then
      insert into charge_confirmations (
        user_id, agent_connection_id, idempotency_key, request_fingerprint,
        brand_id, uncertain_generation_id, pending_request
      ) values (
        p_user_id, p_agent_connection_id, p_idempotency_key, p_fingerprint,
        p_brand_id, v_uncertain,
        jsonb_build_object(
          'prompt', p_prompt, 'provider', p_provider, 'platform_preset', p_platform_preset,
          'logo_mode', p_logo_mode, 'source', p_source, 'client_name', p_client_name
        )
      ) returning * into v_confirmation;
      return query select 'confirmation_required'::text, null::uuid, null::uuid, null::text, v_confirmation.id;
      return;
    end if;
  end if;

  insert into generation_requests (user_id, idempotency_key, fingerprint, brand_id, generation_id)
  values (p_user_id, p_idempotency_key, p_fingerprint, p_brand_id, v_generation_id)
  returning * into v_request;

  insert into generations (
    id, brand_id, prompt, provider, model, platform_preset, width, height,
    logo_mode, status, source, client_name, client_version
  ) values (
    v_generation_id, p_brand_id, p_prompt, p_provider::provider_t, p_model,
    p_platform_preset::platform_preset_t, p_width, p_height,
    p_logo_mode::logo_mode_t, 'pending', p_source, p_client_name, p_client_version
  );
  return query select 'reserved'::text, v_request.id, v_request.generation_id, v_request.state, v_confirmation.id;
end;
$$;

-- The agent path passes its Agent Connection, so a confirmation approved for
-- one connection cannot be used by another. Unchanged otherwise (00022).
drop function public.reserve_agent_generation(uuid, uuid, text, text, uuid, jsonb, int, int, int);
create function public.reserve_agent_generation(p_user uuid, p_connection uuid, p_key text,
 p_fingerprint text, p_brand uuid, p_input jsonb, p_running int, p_hour int, p_day int)
returns jsonb language plpgsql set search_path = public as $$
declare
 c agent_connections%rowtype;
 existing generation_requests%rowtype;
 result record;
 allowance jsonb;
begin
 if least(p_running, p_hour, p_day) < 1 then raise exception 'invalid allowance'; end if;
 perform pg_advisory_xact_lock(hashtextextended('agent-usage:' || p_user::text, 0));
 perform 1 from brands where id = p_brand and owner_user_id = p_user and agent_access_enabled for share;
 if not found then return jsonb_build_object('outcome', 'NOT_FOUND'); end if;
 select * into c from agent_connections where id = p_connection and user_id = p_user
   and revoked_at is null for share;
 if not found or not c.scopes @> array['generations:write', 'generations:read'] then
   return jsonb_build_object('outcome', 'SPENDING_NOT_APPROVED');
 end if;
 select * into existing from generation_requests where user_id = p_user and idempotency_key = p_key
  and (finished_at is null or finished_at >= now() - interval '30 days');
 if not found then
   if not c.spending_approved then
     return jsonb_build_object('outcome', 'SPENDING_NOT_APPROVED');
   end if;
   allowance = agent_allowance(p_user, p_running, p_hour, p_day);
   if (allowance->>'retry_after_seconds')::int > 0 then
     return allowance || jsonb_build_object('outcome', 'RATE_LIMITED');
   end if;
 end if;
 select * into result from reserve_generation_request(p_user, p_key, p_fingerprint, p_brand,
    p_input->>'prompt', p_input->>'provider', p_input->>'model', p_input->>'platform_preset',
    (p_input->>'width')::int, (p_input->>'height')::int, p_input->>'logo_mode', 'mcp',
    c.client_name, c.client_version, p_connection);
 if result.outcome = 'reserved' then
   update generation_requests set agent_connection_id = p_connection where id = result.request_id;
 end if;
 return to_jsonb(result);
end;
$$;

-- Sweep: expire undecided confirmations (dropping their prompt) and purge
-- confirmations and fingerprints past the 30-day window.
create function public.purge_charge_confirmations() returns integer
language plpgsql security definer set search_path = public as $$
declare v_count integer;
begin
  update charge_confirmations
  set state = 'expired', decided_at = coalesce(decided_at, now()), pending_request = null
  where state in ('pending', 'approved') and expires_at <= now();
  delete from charge_confirmations where coalesce(decided_at, created_at) < now() - interval '30 days';
  get diagnostics v_count = row_count;
  delete from duplicate_charge_fingerprints where recorded_at < now() - interval '30 days';
  return v_count;
end;
$$;

revoke all on function public.duplicate_charge_fingerprint(text, text, text, text),
  public.record_duplicate_charge_fingerprint(),
  public.backfill_duplicate_charge_fingerprints(),
  public.decide_charge_confirmation(uuid, uuid, boolean),
  public.reserve_generation_request(uuid, text, text, uuid, text, text, text, text, int, int, text, text, text, text, uuid),
  public.reserve_agent_generation(uuid, uuid, text, text, uuid, jsonb, int, int, int),
  public.purge_charge_confirmations()
  from public, anon, authenticated;
grant execute on function public.backfill_duplicate_charge_fingerprints(),
  public.decide_charge_confirmation(uuid, uuid, boolean),
  public.reserve_generation_request(uuid, text, text, uuid, text, text, text, text, int, int, text, text, text, text, uuid),
  public.reserve_agent_generation(uuid, uuid, text, text, uuid, jsonb, int, int, int),
  public.purge_charge_confirmations()
  to service_role;
