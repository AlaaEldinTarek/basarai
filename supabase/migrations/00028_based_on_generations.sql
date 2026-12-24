-- Based-On Generations (ADR 0006), first slice: Reuse.
-- A Generation may record one earlier Generation of the same Brand it was
-- made from, with the kind of relationship. Deleting the earlier Generation
-- clears the link and keeps the kind, so descendants are never deleted.

alter table public.generations
  add column based_on_generation_id uuid references public.generations(id) on delete set null,
  add column based_on_kind text,
  add constraint chk_generations_based_on_kind
    check (based_on_kind is null or based_on_kind in ('reuse', 'variation', 'edit')),
  add constraint chk_generations_based_on_link
    check (based_on_generation_id is null or based_on_kind is not null);
create index idx_generations_based_on on public.generations (based_on_generation_id)
  where based_on_generation_id is not null;

-- The idempotency fingerprint covers a Reuse's effective inputs, after any
-- omitted ones are copied from its Based-On Generation. An MCP Reuse also
-- records a hash of the arguments as sent, so an exact retry still finds its
-- recorded outcome once the Based-On Generation is deleted and the effective
-- inputs can no longer be worked out. A request that used an approved
-- confirmation keeps both the confirmation's arguments and its own, so the
-- call that asked and the call that consumed both replay. Like the
-- fingerprint, these hashes hold no prompt.
alter table public.generation_requests add column argument_fingerprints text[] not null default '{}';
alter table public.charge_confirmations add column argument_fingerprint text;

-- reserve_generation_request (00027) gains the Based-On Generation. It must be
-- a final Generation of the same Brand ('BASED_ON_NOT_FOUND' otherwise) before
-- a confirmation is created, shown as pending or used, or anything is
-- reserved. Replays, fingerprint conflicts and recorded declines or expiries
-- answer first, so deleting the source never masks them. And
-- building on an Uncertain Outcome always needs a Charge Confirmation, even
-- with changed inputs. Everything else is as in 00027.
drop function public.reserve_generation_request(uuid, text, text, uuid, text, text, text, text, int, int, text, text, text, text, uuid, int, int, int);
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
  p_day int default null,
  p_based_on_generation_id uuid default null,
  p_based_on_kind text default null,
  p_argument_fingerprint text default null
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
  v_based_on generations%rowtype;
begin
  -- Every input is resolved before a reservation is attempted.
  if p_prompt is null or p_provider is null or p_model is null or p_platform_preset is null
     or p_width is null or p_height is null or p_logo_mode is null then
    raise exception 'unresolved generation inputs';
  end if;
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
    -- A recorded decline or expiry keeps answering for this key even if the
    -- Based-On Generation has since been deleted (ADR 0005).
    if v_confirmation.state not in ('pending', 'approved') then
      return query select
        case v_confirmation.state when 'declined' then 'confirmation_declined' else 'confirmation_expired' end,
        null::uuid, null::uuid, null::text, v_confirmation.id, null::int;
      return;
    end if;
  end if;

  -- Only now, before asking for or using an approval and before reserving:
  -- the Based-On Generation must be a final Generation of the same Brand.
  -- Anything else is reported as not found, so its existence isn't revealed.
  -- Held FOR SHARE so it cannot be deleted while this request decides.
  if p_based_on_generation_id is not null then
    select * into v_based_on from generations g
    where g.id = p_based_on_generation_id and g.brand_id = p_brand_id
      and g.status in ('succeeded', 'failed')
    for share;
    if not found then
      return query select 'BASED_ON_NOT_FOUND'::text, null::uuid, null::uuid, null::text, null::uuid, null::int;
      return;
    end if;
  end if;

  if v_confirmation.id is not null then
    if v_confirmation.state = 'pending' then
      return query select 'confirmation_required'::text, null::uuid, null::uuid, null::text, v_confirmation.id, null::int;
      return;
    end if;
    -- approved: consumed below once the allowance allows it
  else
    -- Building on an Uncertain Outcome needs confirmation whatever the
    -- inputs are now (ADR 0005); otherwise only matching inputs do.
    if v_based_on.status = 'failed' and v_based_on.error_code = 'PROVIDER_OUTCOME_UNKNOWN' then
      v_uncertain := v_based_on.id;
    else
      select f.generation_id into v_uncertain
      from duplicate_charge_fingerprints f
      where f.user_id = p_user_id and f.brand_id = p_brand_id
        and f.fingerprint = duplicate_charge_fingerprint(p_prompt, p_provider, p_platform_preset, p_logo_mode)
        and f.recorded_at >= now() - interval '30 days'
      order by f.recorded_at desc
      limit 1;
    end if;
    if v_uncertain is not null then
      insert into charge_confirmations (
        user_id, agent_connection_id, idempotency_key, request_fingerprint, argument_fingerprint,
        brand_id, uncertain_generation_id, pending_request
      ) values (
        p_user_id, p_agent_connection_id, p_idempotency_key, p_fingerprint, p_argument_fingerprint,
        p_brand_id, v_uncertain,
        jsonb_build_object(
          'prompt', p_prompt, 'provider', p_provider, 'platform_preset', p_platform_preset,
          'logo_mode', p_logo_mode, 'source', p_source, 'client_name', p_client_name,
          'based_on_generation_id', p_based_on_generation_id, 'based_on_kind', p_based_on_kind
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

  insert into generation_requests (user_id, idempotency_key, fingerprint, argument_fingerprints, brand_id, generation_id)
  values (
    p_user_id, p_idempotency_key, p_fingerprint,
    array_remove(array[p_argument_fingerprint,
      nullif(v_confirmation.argument_fingerprint, p_argument_fingerprint)], null),
    p_brand_id, v_generation_id
  )
  returning * into v_request;

  insert into generations (
    id, brand_id, prompt, provider, model, platform_preset, width, height,
    logo_mode, status, source, client_name, client_version,
    based_on_generation_id, based_on_kind
  ) values (
    v_generation_id, p_brand_id, p_prompt, p_provider::provider_t, p_model,
    p_platform_preset::platform_preset_t, p_width, p_height,
    p_logo_mode::logo_mode_t, 'pending', p_source, p_client_name, p_client_version,
    p_based_on_generation_id, p_based_on_kind
  );
  return query select 'reserved'::text, v_request.id, v_request.generation_id, v_request.state, v_confirmation.id, null::int;
end;
$$;

-- The agent path also passes the Based-On Generation from p_input. Otherwise
-- as in 00027.
create or replace function public.reserve_agent_generation(p_user uuid, p_connection uuid, p_key text,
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
    c.client_name, c.client_version, p_connection, p_running, p_hour, p_day,
    (p_input->>'based_on_generation_id')::uuid, p_input->>'based_on_kind', p_input->>'argument_fingerprint');
 if result.outcome = 'reserved' then
   update generation_requests set agent_connection_id = p_connection where id = result.request_id;
 end if;
 return to_jsonb(result);
end;
$$;

-- Read-only: what a recorded Charge Confirmation for this key answers, for a
-- Reuse whose Based-On Generation is gone. Matches the effective or argument
-- fingerprint and the Agent Connection. Returns no row when nothing recorded
-- answers (no confirmation, or one still pending or approved), in which case
-- the caller reports the Based-On Generation as not found. Writes nothing.
create function public.recorded_charge_confirmation_outcome(
  p_user uuid, p_key text, p_fingerprint text, p_agent_connection_id uuid
) returns table (outcome text, confirmation_id uuid)
language plpgsql stable security definer set search_path = public as $$
declare c charge_confirmations%rowtype;
begin
  select * into c from charge_confirmations
  where user_id = p_user and idempotency_key = p_key;
  if not found or charge_confirmation_ended_at(c) < now() - interval '30 days' then
    return;
  end if;
  if p_fingerprint is distinct from c.request_fingerprint and p_fingerprint is distinct from c.argument_fingerprint
     or c.agent_connection_id is distinct from p_agent_connection_id then
    return query select 'conflict'::text, c.id;
  elsif c.state = 'declined' then
    return query select 'confirmation_declined'::text, c.id;
  elsif c.state in ('expired', 'cancelled') or c.expires_at <= now() and c.state in ('pending', 'approved') then
    return query select 'confirmation_expired'::text, c.id;
  end if;
end;
$$;

revoke all on function public.recorded_charge_confirmation_outcome(uuid, text, text, uuid)
  from public, anon, authenticated;
grant execute on function public.recorded_charge_confirmation_outcome(uuid, text, text, uuid) to service_role;

revoke all on function
  public.reserve_generation_request(uuid, text, text, uuid, text, text, text, text, int, int, text, text, text, text, uuid, int, int, int, uuid, text, text)
  from public, anon, authenticated;
grant execute on function
  public.reserve_generation_request(uuid, text, text, uuid, text, text, text, text, int, int, text, text, text, text, uuid, int, int, int, uuid, text, text)
  to service_role;
