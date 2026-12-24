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

-- A pending, approved, declined, expired, consumed or cancelled confirmation
-- for one (user, idempotency key). Bound to the Agent Connection (null for the
-- web app) and the request's idempotency fingerprint. The prompt is kept only
-- while the user still has to decide. Cancelled means the Brand was deleted
-- before the confirmation was used; the row stays as the key's tombstone.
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
    check (state in ('pending', 'approved', 'declined', 'expired', 'consumed', 'cancelled')),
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

-- When a confirmation stopped mattering, which starts its 30-day retention.
-- An undecided or unused approval ends when it expires, even if nothing has
-- marked it expired yet, so a late sweep never extends a key's retention.
create function public.charge_confirmation_ended_at(c public.charge_confirmations)
returns timestamptz language sql immutable set search_path = '' as $$
  select case
    when c.state in ('pending', 'approved') then c.expires_at
    when c.state = 'consumed' then c.consumed_at
    else c.decided_at
  end;
$$;

-- Mark past-due pending and approved confirmations expired, as of when they
-- expired, and drop their prompt. Every read or write of a confirmation's
-- state runs this first, scoped to the rows it touches (null = all).
create function public.expire_charge_confirmations(p_user uuid default null, p_key text default null, p_id uuid default null)
returns void language sql security definer set search_path = public as $$
  update charge_confirmations
  set state = 'expired', decided_at = expires_at, pending_request = null
  where state in ('pending', 'approved') and expires_at <= now()
    and (p_user is null or user_id = p_user)
    and (p_key is null or idempotency_key = p_key)
    and (p_id is null or id = p_id);
$$;

-- Deleting a Brand cancels its undecided and unused confirmations and drops
-- their prompt. The tombstone keeps the key spent; the prompt-free
-- duplicate-charge fingerprint is untouched. A confirmation that had already
-- expired keeps its expiry as its end, so deletion never extends retention.
-- reserve_generation_request holds the Brand row FOR SHARE, so no confirmation
-- can be created for a Brand while or after it is deleted.
create function public.cancel_brand_charge_confirmations() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  update charge_confirmations
  set state = 'cancelled', decided_at = least(expires_at, now()), pending_request = null
  where brand_id = old.id and state in ('pending', 'approved');
  return null;
end;
$$;
create trigger cancel_brand_charge_confirmations
  after delete on public.brands
  for each row execute function public.cancel_brand_charge_confirmations();

-- The web user's decision. Only a pending, unexpired confirmation can change.
create function public.decide_charge_confirmation(p_user uuid, p_confirmation uuid, p_approve boolean)
returns text language plpgsql security definer set search_path = public as $$
declare c charge_confirmations%rowtype;
begin
  perform 1 from charge_confirmations where id = p_confirmation and user_id = p_user for update;
  perform expire_charge_confirmations(p_user => p_user, p_id => p_confirmation);
  select * into c from charge_confirmations where id = p_confirmation and user_id = p_user;
  if not found or c.state = 'cancelled' then return 'not_found'; end if;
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
-- The agent path passes its Agent Allowance limits (the web app is exempt).
-- They are checked only once the request would really reserve, so replays and
-- confirmation outcomes are reported even at the cap, and an approval that
-- hits the cap stays approved for a later attempt ('RATE_LIMITED').
-- A new request for a Brand the user no longer owns returns 'NOT_FOUND'; the
-- Brand row stays locked FOR SHARE until commit, so a concurrent deletion
-- waits for this reservation or this reservation sees the Brand gone.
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
  p_agent_connection_id uuid default null,
  p_running int default null,
  p_hour int default null,
  p_day int default null
)
returns table (outcome text, request_id uuid, generation_id uuid, state text, confirmation_id uuid,
  retry_after_seconds int)
language plpgsql security definer set search_path = public as $$
declare
  v_generation_id uuid := gen_random_uuid();
  v_request generation_requests%rowtype;
  v_confirmation charge_confirmations%rowtype;
  v_uncertain uuid;
  v_retry_after int;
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
      v_request.id, v_request.generation_id, v_request.state, null::uuid, null::int;
    return;
  end if;

  perform 1 from brands b where b.id = p_brand_id and b.owner_user_id = p_user_id for share;
  if not found then
    return query select 'NOT_FOUND'::text, null::uuid, null::uuid, null::text, null::uuid, null::int;
    return;
  end if;

  delete from charge_confirmations c
  where c.user_id = p_user_id and c.idempotency_key = p_idempotency_key
    and charge_confirmation_ended_at(c) < now() - interval '30 days';
  perform expire_charge_confirmations(p_user => p_user_id, p_key => p_idempotency_key);
  select * into v_confirmation from charge_confirmations c
  where c.user_id = p_user_id and c.idempotency_key = p_idempotency_key
  for update;
  if found then
    if v_confirmation.request_fingerprint <> p_fingerprint
       or v_confirmation.agent_connection_id is distinct from p_agent_connection_id then
      return query select 'conflict'::text, null::uuid, null::uuid, null::text, v_confirmation.id, null::int;
      return;
    end if;
    if v_confirmation.state <> 'approved' then
      return query select
        case v_confirmation.state
          when 'pending' then 'confirmation_required'
          when 'declined' then 'confirmation_declined'
          else 'confirmation_expired'
        end, null::uuid, null::uuid, null::text, v_confirmation.id, null::int;
      return;
    end if;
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
      return query select 'confirmation_required'::text, null::uuid, null::uuid, null::text, v_confirmation.id, null::int;
      return;
    end if;
  end if;

  if p_running is not null then
    v_retry_after := (agent_allowance(p_user_id, p_running, p_hour, p_day)->>'retry_after_seconds')::int;
    if v_retry_after > 0 then
      return query select 'RATE_LIMITED'::text, null::uuid, null::uuid, null::text, v_confirmation.id, v_retry_after;
      return;
    end if;
  end if;
  if v_confirmation.id is not null then
    update charge_confirmations set state = 'consumed', consumed_at = now()
    where id = v_confirmation.id;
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
  return query select 'reserved'::text, v_request.id, v_request.generation_id, v_request.state, v_confirmation.id, null::int;
end;
$$;

-- The agent path passes its Agent Connection, so a confirmation approved for
-- one connection cannot be used by another, and its Agent Allowance, which
-- reserve_generation_request checks only when it would reserve. Otherwise as
-- in 00022.
drop function public.reserve_agent_generation(uuid, uuid, text, text, uuid, jsonb, int, int, int);
create function public.reserve_agent_generation(p_user uuid, p_connection uuid, p_key text,
 p_fingerprint text, p_brand uuid, p_input jsonb, p_running int, p_hour int, p_day int)
returns jsonb language plpgsql set search_path = public as $$
declare
 c agent_connections%rowtype;
 existing generation_requests%rowtype;
 result record;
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
 end if;
 select * into result from reserve_generation_request(p_user, p_key, p_fingerprint, p_brand,
    p_input->>'prompt', p_input->>'provider', p_input->>'model', p_input->>'platform_preset',
    (p_input->>'width')::int, (p_input->>'height')::int, p_input->>'logo_mode', 'mcp',
    c.client_name, c.client_version, p_connection, p_running, p_hour, p_day);
 if result.outcome = 'reserved' then
   update generation_requests set agent_connection_id = p_connection where id = result.request_id;
 end if;
 return to_jsonb(result);
end;
$$;

-- Sweep: expire undecided confirmations (dropping their prompt) and purge
-- confirmations and fingerprints past the 30-day window. Both use the time
-- the confirmation ended, never the time of the sweep.
create function public.purge_charge_confirmations() returns integer
language plpgsql security definer set search_path = public as $$
declare v_count integer;
begin
  perform expire_charge_confirmations();
  delete from charge_confirmations c where charge_confirmation_ended_at(c) < now() - interval '30 days';
  get diagnostics v_count = row_count;
  delete from duplicate_charge_fingerprints where recorded_at < now() - interval '30 days';
  return v_count;
end;
$$;

revoke all on function public.duplicate_charge_fingerprint(text, text, text, text),
  public.record_duplicate_charge_fingerprint(),
  public.charge_confirmation_ended_at(public.charge_confirmations),
  public.expire_charge_confirmations(uuid, text, uuid),
  public.cancel_brand_charge_confirmations(),
  public.backfill_duplicate_charge_fingerprints(),
  public.decide_charge_confirmation(uuid, uuid, boolean),
  public.reserve_generation_request(uuid, text, text, uuid, text, text, text, text, int, int, text, text, text, text, uuid, int, int, int),
  public.reserve_agent_generation(uuid, uuid, text, text, uuid, jsonb, int, int, int),
  public.purge_charge_confirmations()
  from public, anon, authenticated;
grant execute on function public.backfill_duplicate_charge_fingerprints(),
  public.expire_charge_confirmations(uuid, text, uuid),
  public.decide_charge_confirmation(uuid, uuid, boolean),
  public.reserve_generation_request(uuid, text, text, uuid, text, text, text, text, int, int, text, text, text, text, uuid, int, int, int),
  public.reserve_agent_generation(uuid, uuid, text, text, uuid, jsonb, int, int, int),
  public.purge_charge_confirmations()
  to service_role;
