-- Tombstones for delayed storage cleanup, including cascaded deletes.
create table public.generation_cleanup(
 generation_id uuid primary key, brand_id uuid not null
);
alter table public.generation_cleanup enable row level security;
revoke all on public.generation_cleanup from public, anon, authenticated;
grant select,insert,delete on public.generation_cleanup to service_role;
create function public.schedule_generation_cleanup() returns trigger
language plpgsql security definer set search_path='' as $$
begin
 insert into public.generation_cleanup values (old.id,old.brand_id) on conflict do nothing;
 return null;
end;
$$;
create trigger cleanup_deleted after delete on generations
 for each row execute function schedule_generation_cleanup();
create trigger cleanup_failed after update of status on generations
 for each row when (new.status='failed' and old.dispatched_at is not null)
 execute function schedule_generation_cleanup();

create function public.cancel_agent_claim(p_generation_id uuid,p_lease_id uuid,p_reason text)
returns boolean language plpgsql set search_path=public as $$
begin
 perform 1 from generations where id=p_generation_id and lease_id=p_lease_id
 and locked_until>clock_timestamp() for update;
 if not found then return false; end if;
 return cancel_agent_generation(p_generation_id,p_reason);
end;
$$;
revoke all on function cancel_agent_claim(uuid,uuid,text) from public,anon,authenticated;
grant execute on function cancel_agent_claim(uuid,uuid,text) to service_role;

-- A matching heartbeat may renew until recovery changes the lease.
-- An expired claim cannot complete until it has been renewed.
create function public.guard_expired_generation() returns trigger
language plpgsql set search_path='' as $$
begin
 if old.status='processing' and old.locked_until<=clock_timestamp()
    and new.status='succeeded' then
   return null;
 end if;
 return new;
end;
$$;
create trigger guard_expired_lease before update on generations
 for each row execute function guard_expired_generation();
