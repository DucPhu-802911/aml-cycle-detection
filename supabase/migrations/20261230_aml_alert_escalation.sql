-- =============================================================================
-- aml-cycle-detection: open typology alerts escalate when their severity rises
-- Migration: 20261230_aml_alert_escalation.sql
--
-- Fan-out and pass-through alerts are deduplicated per account and day, so an hourly run that saw 5
-- recipients froze the alert at "medium" even when the account reached 10 later that day.
--
-- - aml_upsert_alerts: a typology alert that is still open takes the new severity, transactions, reasons,
--   evidence and as_of when (and only when) the new severity is higher. Alerts in a case or closed are never
--   touched, and neither are other sources. The result also lists the escalated ids.
-- - aml_alert_events: append-only audit of each escalation, holding the values it replaced.
-- - alerts.escalated_at: when that happened. An alert's as_of is never after the moment its content was
--   written: created_at, or escalated_at once escalated.
-- Same security model as 20261221_aml_core.sql. Idempotent DDL.
-- =============================================================================

alter table public.alerts add column if not exists escalated_at timestamptz;

do $$
declare
  v_name text;
begin
  select conname into v_name from pg_catalog.pg_constraint
  where conrelid = 'public.alerts'::regclass and contype = 'c'
    and pg_get_constraintdef(oid) = 'CHECK ((as_of <= created_at))';
  if v_name is not null then
    execute format('alter table public.alerts drop constraint %I', v_name);
  end if;
  if not exists (select 1 from pg_catalog.pg_constraint
                 where conrelid = 'public.alerts'::regclass and conname = 'alerts_as_of_known') then
    alter table public.alerts add constraint alerts_as_of_known check (as_of <= coalesce(escalated_at, created_at));
  end if;
end
$$;

create table if not exists public.aml_alert_events (
  id          bigint generated always as identity primary key,
  tenant_id   uuid not null references public.tenants(id),
  alert_id    uuid not null references public.alerts(id),
  event_type  text not null check (event_type in ('severity_raised')),
  payload     jsonb not null,
  created_at  timestamptz not null default clock_timestamp()
);
create index if not exists aml_alert_events_alert_idx on public.aml_alert_events (alert_id, id);

drop trigger if exists trg_aml_alert_events_no_update_delete on public.aml_alert_events;
create trigger trg_aml_alert_events_no_update_delete
  before update or delete on public.aml_alert_events
  for each row execute function public.aml_reject_mutation();
drop trigger if exists trg_aml_alert_events_no_truncate on public.aml_alert_events;
create trigger trg_aml_alert_events_no_truncate
  before truncate on public.aml_alert_events
  for each statement execute function public.aml_reject_mutation();

alter table public.aml_alert_events owner to aml_owner;
alter table public.aml_alert_events enable row level security;
revoke all on table public.aml_alert_events from public, anon, authenticated, service_role;
revoke all on sequence public.aml_alert_events_id_seq from public, anon, authenticated, service_role;

create or replace function public.aml_upsert_alerts(p_tenant_id uuid, p_alerts jsonb)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_a jsonb;
  v_id uuid;
  v_created uuid[] := '{}';
  v_existing int := 0;
  v_as_of timestamptz;
  v_score numeric;
  v_ids text[];
  v_old public.alerts%rowtype;
  v_escalated uuid[] := '{}';
begin
  if p_tenant_id is null
     or not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_alerts is null or jsonb_typeof(p_alerts) <> 'array' then
    raise exception '[AML_VALIDATION] alerts must be a JSON array' using errcode = '22023';
  end if;
  if jsonb_array_length(p_alerts) > 5000 then
    raise exception '[AML_VALIDATION] at most 5000 alerts per call' using errcode = '22023';
  end if;
  -- Insert in dedupe-key order so concurrent overlapping calls cannot deadlock on the unique index.
  for v_a in select value from jsonb_array_elements(p_alerts) order by value->>'dedupe_key', value::text loop
    if jsonb_typeof(v_a) <> 'object'
       or coalesce(v_a->>'source', '') not in ('tx_model', 'typology', 'sanctions')
       or coalesce(v_a->>'severity', '') not in ('low', 'medium', 'high')
       or coalesce(length(v_a->>'dedupe_key'), 0) not between 1 and 256
       or jsonb_typeof(coalesce(nullif(v_a->'tx_external_ids', 'null'::jsonb), '[]'::jsonb)) <> 'array'
       or jsonb_typeof(coalesce(nullif(v_a->'reasons', 'null'::jsonb), '[]'::jsonb)) <> 'array'
       or jsonb_typeof(coalesce(nullif(v_a->'evidence', 'null'::jsonb), '{}'::jsonb)) <> 'object' then
      raise exception '[AML_VALIDATION] alert needs source, severity, dedupe_key and well-typed lists' using errcode = '22023';
    end if;
    -- ->> turns numbers, objects and arrays into their JSON text: check the JSON types, so that a number and
    -- the string of its digits never share a dedupe key and an object is never stored as an account.
    if jsonb_typeof(v_a->'dedupe_key') <> 'string' or v_a->>'dedupe_key' !~ '\S'
       or jsonb_typeof(coalesce(v_a->'account', 'null'::jsonb)) not in ('string', 'null')
       or jsonb_typeof(coalesce(v_a->'score', 'null'::jsonb)) not in ('string', 'number', 'null')
       or exists (select 1 from jsonb_array_elements(coalesce(nullif(v_a->'tx_external_ids', 'null'::jsonb), '[]'::jsonb)) x
                  where jsonb_typeof(x) <> 'string') then
      raise exception '[AML_VALIDATION] alert dedupe_key, account and tx_external_ids must be JSON strings' using errcode = '22023';
    end if;
    -- A sanctions alert is only reviewable with what matched: the list, the entry and both names.
    if v_a->>'source' = 'sanctions' and (
         coalesce(v_a->'evidence'->>'list', '') not in ('OFAC_SDN', 'UN')
         or exists (select 1 from unnest(array['entry_id', 'listed_name', 'matched_name', 'screened_name']) k
                    where coalesce(jsonb_typeof(v_a->'evidence'->k), 'null') <> 'string' or v_a->'evidence'->>k !~ '\S')) then
      raise exception '[AML_VALIDATION] sanctions alert % needs evidence: list, entry_id, listed_name, matched_name, screened_name',
        v_a->>'dedupe_key' using errcode = '22023';
    end if;
    begin
      v_as_of := (v_a->>'as_of')::timestamptz;
      v_score := nullif(v_a->>'score', '')::numeric;
      v_ids := array(select jsonb_array_elements_text(coalesce(nullif(v_a->'tx_external_ids', 'null'::jsonb), '[]'::jsonb)));
    exception when others then
      raise exception '[AML_VALIDATION] alert %: %', v_a->>'dedupe_key', sqlerrm using errcode = '22023';
    end;
    if v_as_of is null or not isfinite(v_as_of) or v_as_of > now() then
      raise exception '[AML_VALIDATION] alert as_of is missing, infinite or in the future' using errcode = '22023';
    end if;
    -- Point in time: as_of is when the alert's knowledge existed, so every referenced transaction is this
    -- tenant's, happened by as_of and had been received by as_of (late arrivals cannot back-date an alert).
    if cardinality(v_ids) > 0 and (
         select count(distinct t.external_id) from public.transactions t
         where t.tenant_id = p_tenant_id and t.external_id = any (v_ids) and t.ts <= v_as_of and t.received_at <= v_as_of
       ) <> cardinality(array(select distinct unnest(v_ids))) then
      raise exception '[AML_VALIDATION] alert % references transactions that are not this tenant''s or are after as_of',
        v_a->>'dedupe_key' using errcode = '22023';
    end if;
    if v_a->>'source' = 'sanctions' and (v_score is null or v_score = 'NaN' or v_score < 0 or v_score > 1) then
      raise exception '[AML_VALIDATION] a sanctions alert needs a match score between 0 and 1' using errcode = '22023';
    end if;
    if v_score is not null and (v_score = 'NaN' or v_score < 0 or v_score > 1000) then
      raise exception '[AML_VALIDATION] alert score must be a finite number' using errcode = '22023';
    end if;
    insert into public.alerts (tenant_id, source, dedupe_key, account, tx_external_ids, score, severity,
                               reasons, evidence, as_of)
    values (
      p_tenant_id, v_a->>'source', v_a->>'dedupe_key', nullif(btrim(v_a->>'account'), ''), v_ids, v_score,
      v_a->>'severity', coalesce(nullif(v_a->'reasons', 'null'::jsonb), '[]'::jsonb), coalesce(nullif(v_a->'evidence', 'null'::jsonb), '{}'::jsonb), v_as_of
    )
    on conflict (tenant_id, dedupe_key) do nothing
    returning id into v_id;
    if v_id is null then
      v_existing := v_existing + 1;
      if v_a->>'source' = 'typology' then
        -- skip locked: an alert being put into a case right now is no longer ours to change, and never
        -- waiting here means this call cannot deadlock with aml_case_open.
        select * into v_old from public.alerts
        where tenant_id = p_tenant_id and dedupe_key = v_a->>'dedupe_key' and source = 'typology' and status = 'open'
          and as_of <= v_as_of
          and array_position(array['low', 'medium', 'high'], severity)
              < array_position(array['low', 'medium', 'high'], v_a->>'severity')
        for update skip locked;
        if found then
          insert into public.aml_alert_events (tenant_id, alert_id, event_type, payload)
          values (p_tenant_id, v_old.id, 'severity_raised', jsonb_build_object(
            'from', v_old.severity, 'to', v_a->>'severity', 'as_of', v_as_of,
            'previous', jsonb_build_object('as_of', v_old.as_of, 'tx_external_ids', to_jsonb(v_old.tx_external_ids),
                                           'score', v_old.score, 'reasons', v_old.reasons, 'evidence', v_old.evidence)));
          update public.alerts
          set severity = v_a->>'severity', tx_external_ids = v_ids, score = v_score, as_of = v_as_of,
              evidence = coalesce(nullif(v_a->'evidence', 'null'::jsonb), '{}'::jsonb),
              reasons = coalesce(nullif(v_a->'reasons', 'null'::jsonb), '[]'::jsonb) || to_jsonb(
                format('Severity raised from %s to %s after the alert was opened with %s transactions',
                       v_old.severity, v_a->>'severity', cardinality(v_old.tx_external_ids))),
              escalated_at = clock_timestamp()
          where id = v_old.id;
          v_escalated := v_escalated || v_old.id;
        end if;
      end if;
    else
      v_created := v_created || v_id;
    end if;
    v_id := null;
  end loop;
  return jsonb_build_object('created', to_jsonb(v_created), 'existing', v_existing, 'escalated', to_jsonb(v_escalated));
end;
$$;

alter function public.aml_upsert_alerts(uuid, jsonb) owner to aml_owner;
revoke all on function public.aml_upsert_alerts(uuid, jsonb) from public, anon, authenticated, service_role;
grant execute on function public.aml_upsert_alerts(uuid, jsonb) to service_role;
