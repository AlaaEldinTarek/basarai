-- Keep the original dashboard aggregates and add read-only operational counts.
alter view public.admin_stats rename to admin_stats_base;
create view public.admin_stats as
select b.*,g.*,
 (select count(*) from public.agent_connections where revoked_at is null) as active_connections
from public.admin_stats_base b cross join (
 select count(*) filter(where source='web') as source_web,
        count(*) filter(where source='mcp') as source_mcp,
        count(*) filter(where source='api') as source_api,
        count(*) filter(where source='unknown') as source_unknown,
        count(*) filter(where source in ('mcp','api') and status='failed') as failed_agent_generations,
        count(*) filter(where error_code='PROVIDER_OUTCOME_UNKNOWN') as uncertain_outcomes
 from public.generations
) g;
revoke all on public.admin_stats from public, anon, authenticated;
grant select on public.admin_stats to service_role;
