-- The durable request owns the allowance even if its Brand or image is deleted.
alter table public.generation_requests
  add column agent_connection_id uuid references public.agent_connections(id),
  add column refunded_at timestamptz;
create index agent_usage on public.generation_requests(user_id,created_at)
  where agent_connection_id is not null and refunded_at is null;
create index request_by_generation on public.generation_requests(generation_id);

create function public.agent_allowance(p_user uuid,p_running int,p_hour int,p_day int)
returns jsonb language sql stable set search_path=public as $$
 with usage as (
   select count(*) filter (where state='pending') as running,
     count(*) filter (where created_at>now()-interval '1 hour') as hourly,
     count(*) filter (where created_at>now()-interval '24 hours') as daily,
     min(created_at) filter (where created_at>now()-interval '1 hour')+interval '1 hour' as hour_reset,
     min(created_at) filter (where created_at>now()-interval '24 hours')+interval '24 hours' as day_reset
   from generation_requests where user_id=p_user and agent_connection_id is not null
     and refunded_at is null and (state='pending' or created_at>now()-interval '24 hours')
 )
 select jsonb_build_object('running',running,'concurrent_limit',p_running,
   'running_remaining',greatest(0,p_running-running),
   'hourly_remaining',greatest(0,p_hour-hourly),'daily_remaining',greatest(0,p_day-daily),
   'hourly_reset_at',hour_reset,'daily_reset_at',day_reset,
   'retry_after_seconds',greatest(case when running>=p_running then 5 else 0 end,
      case when hourly>=p_hour then ceil(extract(epoch from hour_reset-now())) else 0 end,
      case when daily>=p_day then ceil(extract(epoch from day_reset-now())) else 0 end))
 from usage;
$$;

create function public.reserve_agent_generation(p_user uuid,p_connection uuid,p_key text,
 p_fingerprint text,p_brand uuid,p_input jsonb,p_running int,p_hour int,p_day int)
returns jsonb language plpgsql set search_path=public as $$
declare
 c agent_connections%rowtype;
 existing generation_requests%rowtype;
 result record;
 allowance jsonb;
begin
 if least(p_running,p_hour,p_day)<1 then raise exception 'invalid allowance'; end if;
 perform pg_advisory_xact_lock(hashtextextended('agent-usage:'||p_user::text,0));
 perform 1 from brands where id=p_brand and owner_user_id=p_user and agent_access_enabled for share;
 if not found then return jsonb_build_object('outcome','NOT_FOUND'); end if;
 select * into c from agent_connections where id=p_connection and user_id=p_user
   and revoked_at is null for share;
 if not found or not c.scopes @> array['generations:write','generations:read'] then
   return jsonb_build_object('outcome','SPENDING_NOT_APPROVED');
 end if;
 select * into existing from generation_requests where user_id=p_user and idempotency_key=p_key
  and (finished_at is null or finished_at>=now()-interval '30 days');
 if not found then
   if not c.spending_approved then
     return jsonb_build_object('outcome','SPENDING_NOT_APPROVED');
   end if;
   allowance=agent_allowance(p_user,p_running,p_hour,p_day);
   if (allowance->>'retry_after_seconds')::int>0 then
     return allowance||jsonb_build_object('outcome','RATE_LIMITED');
   end if;
 end if;
 select * into result from reserve_generation_request(p_user,p_key,p_fingerprint,p_brand,
    p_input->>'prompt',p_input->>'provider',p_input->>'model',p_input->>'platform_preset',
    (p_input->>'width')::int,(p_input->>'height')::int,p_input->>'logo_mode','mcp',c.client_name,c.client_version);
 if result.outcome='reserved' then
   update generation_requests set agent_connection_id=p_connection where id=result.request_id;
 end if;
 return to_jsonb(result);
end;
$$;

-- Only cancellation while undispatched can remove an allowance charge.
create function public.cancel_agent_generation(p_generation uuid,p_reason text)
returns boolean language plpgsql set search_path=public as $$
begin
 update generations set status='failed',error_code='CANCELLED_BEFORE_DISPATCH',
   error_message=left(p_reason, 1000), completed_at=now(),lease_id=null,locked_until=null
 where id=p_generation and source in ('mcp','api') and status in ('pending','processing')
   and dispatched_at is null;
 if not found then return false; end if;
 update generation_requests set refunded_at=now(),finished_at=now(),state='failed'
 where generation_id=p_generation and state='pending' and refunded_at is null and agent_connection_id is not null;
 return found;
end;
$$;

create function public.cancel_agent_work() returns trigger language plpgsql set search_path=public as $$
declare job uuid;
begin
 if tg_table_name='brands' then
   for job in select generation_id from generation_requests where brand_id=new.id
     and agent_connection_id is not null and state='pending' loop
     perform cancel_agent_generation(job,'Agent Access disabled');
   end loop;
 else
   for job in select generation_id from generation_requests where agent_connection_id=new.id and state='pending' loop
     perform cancel_agent_generation(job,'Agent permission withdrawn');
   end loop;
 end if;
 return new;
end;
$$;
create trigger disable_agent_brand after update of agent_access_enabled on brands
 for each row when (old.agent_access_enabled and not new.agent_access_enabled) execute function cancel_agent_work();
create trigger disable_connection after update on agent_connections for each row
 when ((old.revoked_at is null and new.revoked_at is not null) or (old.spending_approved and not new.spending_approved))
 execute function cancel_agent_work();

create function public.close_deleted_pending() returns trigger language plpgsql set search_path=public as $$
begin
 -- Deletion closes the running slot but preserves hourly and daily usage.
 update generation_requests set finished_at=now(),state='failed'
 where generation_id=old.id and state='pending' and refunded_at is null and agent_connection_id is not null;
 return old;
end;
$$;
create trigger close_before_delete before delete on generations for each row
 when (old.source in ('mcp','api') and old.dispatched_at is null and old.status in ('processing','pending'))
 execute function close_deleted_pending();

revoke all on function agent_allowance(uuid,int,int,int),reserve_agent_generation(uuid,uuid,text,text,uuid,jsonb,int,int,int),
 cancel_agent_generation(uuid,text),cancel_agent_work(),close_deleted_pending() from public,anon,authenticated;
grant execute on function agent_allowance(uuid,int,int,int),reserve_agent_generation(uuid,uuid,text,text,uuid,jsonb,int,int,int),
 cancel_agent_generation(uuid,text) to service_role;
