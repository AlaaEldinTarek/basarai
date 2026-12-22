-- Use a separate guarded path for agent work. Recheck under row locks before
-- committing the marker. Never permit an expired lease to cancel another claim.
-- Remove the unfenced two-argument RPC so callers cannot skip key checks.
drop function public.mark_generation_dispatched(uuid,uuid);
create function public.mark_generation_dispatched(
 p_generation_id uuid,p_lease_id uuid,p_key_id uuid,p_vault_secret_id uuid
)
returns boolean language plpgsql security definer set search_path=public as $$
declare
 job generations%rowtype;
 req generation_requests%rowtype;
 b brands%rowtype;
 reason text;
 active_key provider_keys%rowtype;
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
     end if;
   end if;
 end if;
 -- The worker already read the secret. Lock and verify that exact version
 -- for both web and agent calls before authorizing a paid dispatch.
 if reason is null then
   select * into active_key from provider_keys
     where brand_id=job.brand_id and provider=job.provider and is_active for share;
   if not found then reason:='No active Provider Key'; end if;
 end if;
 perform 1 from generations where id=p_generation_id and status='processing'
   and lease_id=p_lease_id and dispatched_at is null and locked_until>clock_timestamp() for update;
 if not found then return false; end if;
 if reason is null and (active_key.id is distinct from p_key_id
                         or active_key.vault_secret_id is distinct from p_vault_secret_id) then
   if job.attempt_count < 3 then
     update generations set status='pending',lease_id=null,locked_until=null,claimed_by=null
       where id=p_generation_id;
     return false;
   end if;
   reason:='Provider Key changed during preparation';
 end if;
 if reason is not null then
   if job.source in ('mcp','api') then
     perform cancel_agent_generation(p_generation_id,reason);
   else
     perform fail_generation(p_generation_id,p_lease_id,'CANCELLED_BEFORE_DISPATCH',reason);
   end if;
   return false;
 end if;
 update generations set dispatched_at=clock_timestamp() where id=p_generation_id;
 return true;
end;
$$;

revoke all on function public.mark_generation_dispatched(uuid,uuid,uuid,uuid) from public,anon,authenticated;
grant execute on function public.mark_generation_dispatched(uuid,uuid,uuid,uuid) to service_role;
