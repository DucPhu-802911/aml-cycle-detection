-- =============================================================================
-- Demo tenant: anyone can sign in to it from the web page, so its cases are cleared every night.
-- - tenants.is_demo marks it. No API function sets the flag; only the project owner does (ops/aml_demo.sql).
-- - case_events stays append-only for every other tenant: UPDATE and TRUNCATE always raise, and DELETE is
--   accepted only for events of a demo tenant.
-- - A demo tenant takes at most 500 case events in 24 hours, so visitors cannot fill the database.
-- - aml_reset_demo() is not callable by any API role; pg_cron runs it as the project owner.
-- =============================================================================

alter table public.tenants add column if not exists is_demo boolean not null default false;

create or replace function public.aml_guard_case_events()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if tg_op = 'INSERT' then
    if exists (select 1 from public.tenants where id = new.tenant_id and is_demo)
       and (select count(*) from public.case_events
            where tenant_id = new.tenant_id and created_at > now() - interval '24 hours') >= 500 then
      raise exception '[AML_CONFLICT] the demo has reached its limit of case actions for today; it is reset every night'
        using errcode = 'P0409';
    end if;
    return new;
  end if;
  if tg_op = 'DELETE' and exists (select 1 from public.tenants where id = old.tenant_id and is_demo) then
    return old;
  end if;
  raise exception 'Immutable AML record: % on %.% is prohibited', tg_op, tg_table_schema, tg_table_name
    using errcode = '55000';
end;
$$;

drop trigger if exists trg_case_events_no_update_delete on public.case_events;
create trigger trg_case_events_no_update_delete
  before update or delete on public.case_events
  for each row execute function public.aml_guard_case_events();
drop trigger if exists trg_case_events_demo_limit on public.case_events;
create trigger trg_case_events_demo_limit
  before insert on public.case_events
  for each row execute function public.aml_guard_case_events();
create index if not exists case_events_tenant_created_idx on public.case_events (tenant_id, created_at);

-- Clears the cases of every demo tenant, reopens its alerts, and leaves three example cases (open, waiting for
-- review, closed) made through the same functions the API uses. Returns the number of tenants reset.
create or replace function public.aml_reset_demo()
returns integer
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_tenant uuid;
  v_analyst uuid;
  v_reviewer uuid;
  v_alert record;
  v_case uuid;
  v_n integer;
  v_done integer := 0;
begin
  for v_tenant in select id from public.tenants where is_demo and disabled_at is null for update loop
    delete from public.case_alerts where case_id in (select id from public.cases where tenant_id = v_tenant);
    delete from public.case_events where tenant_id = v_tenant;
    delete from public.cases where tenant_id = v_tenant;
    update public.alerts set status = 'open' where tenant_id = v_tenant and status <> 'open';

    select user_id into v_analyst from public.tenant_members
    where tenant_id = v_tenant and role = 'analyst' order by created_at, user_id limit 1;
    select user_id into v_reviewer from public.tenant_members
    where tenant_id = v_tenant and role = 'reviewer' order by created_at, user_id limit 1;
    if v_analyst is not null and v_reviewer is not null then
      v_n := 0;
      for v_alert in
        select id, account from public.alerts
        where tenant_id = v_tenant and account is not null
        order by case severity when 'high' then 0 when 'medium' then 1 else 2 end, score desc nulls last, id
        limit 3
      loop
        v_n := v_n + 1;
        v_case := public.aml_case_open(v_tenant, v_analyst, array[v_alert.id], 'Example: account ' || left(v_alert.account, 100));
        if v_n < 3 then
          perform public.aml_case_propose(v_tenant, v_analyst, v_case, case v_n when 1 then 'str_filed' else 'no_action' end,
            case v_n when 1 then 'Example: the pattern has no plain business reason in the data.'
                     else 'Example: one single transfer, nothing else on this account.' end, 1);
        end if;
        if v_n = 2 then
          perform public.aml_case_review(v_tenant, v_reviewer, v_case, 'approve', 'Example: agreed with the analyst.', 2);
        end if;
      end loop;
    end if;
    v_done := v_done + 1;
  end loop;
  return v_done;
end;
$$;

alter function public.aml_guard_case_events() owner to aml_owner;
alter function public.aml_reset_demo() owner to aml_owner;
revoke all on function public.aml_guard_case_events(), public.aml_reset_demo()
  from public, anon, authenticated, service_role;
