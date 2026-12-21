-- Never reactivate a revoked issuer/subject/client tuple on a token refresh.
create table public.agent_connections (
  id uuid primary key default gen_random_uuid(),
  issuer text not null,
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  subject text not null,
  client_version text,
  client_id text not null,
  client_name text not null,
  scopes text[] not null,
  first_used_at timestamptz not null default now(),
  last_used_at timestamptz not null default now(),
  revoked_at timestamptz,
  spending_approved boolean not null default false,
  unique (issuer,subject,client_id)
);
alter table public.agent_connections enable row level security;
revoke all on public.agent_connections from anon, authenticated, public;
grant select,insert,update on public.agent_connections to service_role;

create function public.touch_agent_connection(
 p_issuer text, p_user text, p_client text, p_name text, p_scopes text[]
) returns setof public.agent_connections language sql security invoker set search_path = '' as $$
 insert into public.agent_connections as c (issuer,user_id,subject,client_id,client_name,scopes)
 select p_issuer,p.user_id,p_user,p_client,left(p_name,200),p_scopes
 from public.profiles p where p.clerk_user_id=p_user
 on conflict (issuer,subject,client_id) do update
 set last_used_at=now(), scopes=excluded.scopes
 where c.revoked_at is null
 returning *;
$$;
revoke all on function public.touch_agent_connection(text,text,text,text,text[]) from public,anon,authenticated;
grant execute on function public.touch_agent_connection(text,text,text,text,text[]) to service_role;
