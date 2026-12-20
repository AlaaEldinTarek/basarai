-- Use a separate guarded path for agent work. Recheck under row locks before
-- committing the marker. Never permit an expired lease to cancel another claim.
create or replace function public.mark_generation_dispatched(p_generation_id uuid,p_lease_id uuid)
returns boolean language plpgsql security definer set search_path=public as $$
declare
 job generations%rowtype;
 req generation_requests%rowtype;
 b brands%rowtype;
 reason text;
begin
 select * into job from generations where id=p_generation_id;
 if not found then return false; end if;
 if job.source in ('mcp','api') then
   select * into req from generation_requests where generation_id=job.id;
   select * into b from brands where id=job.brand_id for share;
   if not found or not b.agent_access_enabled or b.owner_user_id is distinct from req.user_id then
     reason:='Brand unavailable';
   else
     perform 1 from agent_connections where id=req.agent_connection_id
       and user_id=req.user_id and revoked_at is null and spending_approved
       and scopes @> array['generations:write','generations:read'] for share;
     if not found then
       reason:='Agent permission withdrawn';
     elsif job.logo_mode in ('watermark','both') and b.logo_path is null then
       reason:='Logo unavailable';
     else
       perform 1 from provider_keys where brand_id=b.id and provider=job.provider and is_active for share;
       if not found then reason:='No active Provider Key'; end if;
     end if;
   end if;
 end if;
 perform 1 from generations where id=p_generation_id and status='processing'
   and lease_id=p_lease_id and dispatched_at is null and locked_until>clock_timestamp() for update;
 if not found then return false; end if;
 if reason is not null then
   perform cancel_agent_generation(p_generation_id,reason);
   return false;
 end if;
 update generations set dispatched_at=clock_timestamp() where id=p_generation_id;
 return true;
end;
$$;
