-- =============================================================================
-- aml-cycle-detection: transaction-monitoring service schema (AML T1)
-- Migration: 20261221_aml_core.sql
--
-- Tenants send transactions (API or CSV) that are stored, scored, screened and turned into
-- alerts. Analysts work alerts in cases, and a different reviewer closes each case.
--
-- Security model (same pattern as the VN desk in production):
--   - RLS is enabled on every table. PUBLIC, anon and authenticated have no privileges.
--   - The API authenticates the caller (tenant API key, or Supabase Auth JWT for analysts). It then
--     calls SECURITY DEFINER functions with the service_role key, passing the resolved tenant and
--     actor. Only service_role may execute them. The tenant is never taken from a request body.
--   - Every function is owned by the non-login role aml_owner, with
--     search_path = pg_catalog, public.
--   - case_events is append-only: UPDATE, DELETE and TRUNCATE raise SQLSTATE 55000.
-- Idempotent DDL: safe to re-run.
-- =============================================================================

do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'anon') then
    create role anon nologin;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'authenticated') then
    create role authenticated nologin;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'service_role') then
    create role service_role nologin;
  end if;
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'aml_owner') then
    create role aml_owner nologin;
  end if;
  if current_user <> 'aml_owner' then
    execute format('grant aml_owner to %I', current_user);
  end if;
end
$$;

grant usage, create on schema public to aml_owner;
grant usage on schema public to service_role;

-- -----------------------------------------------------------------------------
-- 1. Tables
-- -----------------------------------------------------------------------------
create table if not exists public.tenants (
  id             uuid primary key default gen_random_uuid(),
  name           text not null unique check (length(btrim(name)) between 1 and 120),
  base_currency  text not null default 'VND' check (base_currency ~ '^[A-Z]{3}$'),
  created_at     timestamptz not null default now(),
  disabled_at    timestamptz
);

create table if not exists public.tenant_members (
  tenant_id   uuid not null references public.tenants(id),
  user_id     uuid not null,
  role        text not null check (role in ('analyst', 'reviewer', 'admin')),
  created_at  timestamptz not null default now(),
  primary key (tenant_id, user_id)
);

create table if not exists public.api_keys (
  id          uuid primary key default gen_random_uuid(),
  tenant_id   uuid not null references public.tenants(id),
  prefix      text not null unique check (prefix ~ '^[A-Za-z0-9_]{6,16}$'),
  key_sha256  text not null unique check (key_sha256 ~ '^[0-9a-f]{64}$'),
  label       text,
  created_at  timestamptz not null default now(),
  revoked_at  timestamptz
);

create table if not exists public.ingest_batches (
  id               uuid primary key default gen_random_uuid(),
  tenant_id        uuid not null references public.tenants(id),
  idempotency_key  uuid not null,
  payload_sha256   text not null check (payload_sha256 ~ '^[0-9a-f]{64}$'),
  source           text not null check (source in ('api', 'csv')),
  row_count        integer not null check (row_count >= 0),
  result           jsonb not null,
  created_at       timestamptz not null default now(),
  unique (tenant_id, idempotency_key)
);

create table if not exists public.transactions (
  id                    uuid primary key default gen_random_uuid(),
  tenant_id             uuid not null references public.tenants(id),
  external_id           text not null check (length(external_id) between 1 and 128),
  ts                    timestamptz not null,
  from_account          text not null check (length(from_account) between 1 and 128),
  to_account            text not null check (length(to_account) between 1 and 128),
  amount                numeric(24, 4) not null check (amount > 0),
  currency              text not null check (currency ~ '^[A-Z]{3}$'),
  amount_received       numeric(24, 4) check (amount_received is null or amount_received > 0),
  currency_received     text check (currency_received is null or currency_received ~ '^[A-Z]{3}$'),
  payment_format        text,
  counterparty_name     text,
  counterparty_country  text check (counterparty_country is null or counterparty_country ~ '^[A-Z]{2}$'),
  batch_id              uuid not null references public.ingest_batches(id),
  received_at           timestamptz not null default now(),
  unique (tenant_id, external_id)
);
create index if not exists transactions_tenant_ts_idx on public.transactions (tenant_id, ts);
create index if not exists transactions_tenant_from_idx on public.transactions (tenant_id, from_account, ts);
create index if not exists transactions_tenant_to_idx on public.transactions (tenant_id, to_account, ts);

create table if not exists public.alerts (
  id               uuid primary key default gen_random_uuid(),
  tenant_id        uuid not null references public.tenants(id),
  source           text not null check (source in ('tx_model', 'typology', 'sanctions')),
  dedupe_key       text not null check (length(dedupe_key) between 1 and 256),
  account          text,
  tx_external_ids  text[] not null default '{}',
  score            numeric(10, 6),
  severity         text not null check (severity in ('low', 'medium', 'high')),
  reasons          jsonb not null default '[]'::jsonb,
  evidence         jsonb not null default '{}'::jsonb,
  -- The point in time the alert describes (latest transaction ts it used): never after created_at.
  as_of            timestamptz not null,
  status           text not null default 'open' check (status in ('open', 'in_case', 'closed')),
  created_at       timestamptz not null default now(),
  unique (tenant_id, dedupe_key)
);
create index if not exists alerts_tenant_status_idx on public.alerts (tenant_id, status, created_at desc, id desc);

create table if not exists public.cases (
  id                 uuid primary key default gen_random_uuid(),
  tenant_id          uuid not null references public.tenants(id),
  title              text not null check (length(btrim(title)) between 1 and 200),
  status             text not null default 'open' check (status in ('open', 'under_review', 'closed')),
  opened_by          uuid not null,
  assigned_to        uuid,
  proposed_decision  text check (proposed_decision in ('str_filed', 'no_action')),
  proposed_by        uuid,
  proposal_reason    text,
  decision           text check (decision in ('str_filed', 'no_action')),
  decided_by         uuid,
  decision_reason    text,
  revision           integer not null default 1,
  created_at         timestamptz not null default now(),
  closed_at          timestamptz,
  check ((status = 'closed') = (decision is not null and decided_by is not null and closed_at is not null)),
  check (status <> 'under_review' or (proposed_decision is not null and proposed_by is not null)),
  check (decided_by is null or decided_by <> proposed_by)
);
create index if not exists cases_tenant_status_idx on public.cases (tenant_id, status, created_at desc);

create table if not exists public.case_alerts (
  case_id   uuid not null references public.cases(id),
  alert_id  uuid not null references public.alerts(id) unique,
  primary key (case_id, alert_id)
);

create table if not exists public.case_events (
  id          bigint generated always as identity primary key,
  tenant_id   uuid not null references public.tenants(id),
  case_id     uuid not null references public.cases(id),
  actor_id    uuid not null,
  actor_role  text not null,
  event_type  text not null,
  payload     jsonb not null default '{}'::jsonb,
  created_at  timestamptz not null default now()
);
create index if not exists case_events_case_idx on public.case_events (case_id, id);

create table if not exists public.sanctions_list_versions (
  id           uuid primary key default gen_random_uuid(),
  list         text not null check (list in ('OFAC_SDN', 'UN')),
  version      text not null,
  sha256       text not null check (sha256 ~ '^[0-9a-f]{64}$'),
  entry_count  integer not null check (entry_count > 0),
  fetched_at   timestamptz not null,
  created_at   timestamptz not null default now(),
  unique (list, sha256)
);

-- -----------------------------------------------------------------------------
-- 2. Append-only case events
-- -----------------------------------------------------------------------------
create or replace function public.aml_reject_mutation()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
begin
  raise exception 'Immutable AML record: % on %.% is prohibited', tg_op, tg_table_schema, tg_table_name
    using errcode = '55000';
end;
$$;

drop trigger if exists trg_case_events_no_update_delete on public.case_events;
create trigger trg_case_events_no_update_delete
  before update or delete on public.case_events
  for each row execute function public.aml_reject_mutation();
drop trigger if exists trg_case_events_no_truncate on public.case_events;
create trigger trg_case_events_no_truncate
  before truncate on public.case_events
  for each statement execute function public.aml_reject_mutation();

-- -----------------------------------------------------------------------------
-- 3. Helpers
-- -----------------------------------------------------------------------------
create or replace function public.aml_member_role(p_tenant_id uuid, p_actor_id uuid)
returns text
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select m.role
  from public.tenant_members m
  join public.tenants t on t.id = m.tenant_id and t.disabled_at is null
  where m.tenant_id = p_tenant_id and m.user_id = p_actor_id;
$$;

create or replace function public.aml_require_role(p_tenant_id uuid, p_actor_id uuid, p_roles text[])
returns text
language plpgsql
stable
security definer
set search_path = pg_catalog, public
as $$
declare
  v_role text := public.aml_member_role(p_tenant_id, p_actor_id);
begin
  if v_role is null or not (v_role = any (p_roles)) then
    raise exception '[AML_FORBIDDEN] Actor is not a % of this tenant', array_to_string(p_roles, '/')
      using errcode = '42501';
  end if;
  return v_role;
end;
$$;

create or replace function public.aml_append_case_event(
  p_tenant_id uuid, p_case_id uuid, p_actor_id uuid, p_actor_role text, p_event_type text, p_payload jsonb
)
returns void
language sql
security definer
set search_path = pg_catalog, public
as $$
  insert into public.case_events (tenant_id, case_id, actor_id, actor_role, event_type, payload)
  values (p_tenant_id, p_case_id, p_actor_id, p_actor_role, p_event_type, coalesce(p_payload, '{}'::jsonb));
$$;

-- -----------------------------------------------------------------------------
-- 4. API keys
-- -----------------------------------------------------------------------------
create or replace function public.aml_resolve_api_key(p_key_sha256 text)
returns table (tenant_id uuid, api_key_id uuid)
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select k.tenant_id, k.id
  from public.api_keys k
  join public.tenants t on t.id = k.tenant_id and t.disabled_at is null
  where k.key_sha256 = lower(p_key_sha256) and k.revoked_at is null;
$$;

-- -----------------------------------------------------------------------------
-- 5. Ingestion (idempotent per tenant + Idempotency-Key, and per tenant + external_id)
-- -----------------------------------------------------------------------------
create or replace function public.aml_ingest_batch(
  p_tenant_id uuid,
  p_idempotency_key uuid,
  p_payload_sha256 text,
  p_source text,
  p_rows jsonb
)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_existing public.ingest_batches%rowtype;
  v_batch_id uuid := gen_random_uuid();
  v_row jsonb;
  v_ext text;
  v_old public.transactions%rowtype;
  v_inserted text[] := '{}';
  v_duplicates text[] := '{}';
  v_conflicts text[] := '{}';
  v_seen text[] := '{}';
  v_result jsonb;
  v_ts timestamptz;
  v_n integer;
begin
  if p_tenant_id is null or p_idempotency_key is null then
    raise exception '[AML_VALIDATION] tenant and idempotency key are required' using errcode = '22023';
  end if;
  if not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_source not in ('api', 'csv') then
    raise exception '[AML_VALIDATION] source must be api or csv' using errcode = '22023';
  end if;
  if p_payload_sha256 is null or p_payload_sha256 !~ '^[0-9a-f]{64}$' then
    raise exception '[AML_VALIDATION] payload hash must be lowercase hex SHA-256' using errcode = '22023';
  end if;
  if p_rows is null or jsonb_typeof(p_rows) <> 'array' then
    raise exception '[AML_VALIDATION] rows must be a JSON array' using errcode = '22023';
  end if;
  v_n := jsonb_array_length(p_rows);
  if v_n = 0 or v_n > 20000 then
    raise exception '[AML_VALIDATION] a batch holds 1 to 20000 rows (got %)', v_n using errcode = '22023';
  end if;

  -- One ingestion at a time per tenant, so replays and external-id checks cannot race.
  perform pg_advisory_xact_lock(hashtextextended('aml_ingest:' || p_tenant_id::text, 0));

  select * into v_existing from public.ingest_batches
  where tenant_id = p_tenant_id and idempotency_key = p_idempotency_key;
  if found then
    if v_existing.payload_sha256 <> p_payload_sha256 then
      raise exception '[AML_CONFLICT] Idempotency-Key was already used with a different payload'
        using errcode = 'P0409';
    end if;
    return v_existing.result || jsonb_build_object('replayed', true);
  end if;

  insert into public.ingest_batches (id, tenant_id, idempotency_key, payload_sha256, source, row_count, result)
  values (v_batch_id, p_tenant_id, p_idempotency_key, p_payload_sha256, p_source, v_n, '{}'::jsonb);

  for v_row in select value from jsonb_array_elements(p_rows) loop
    if jsonb_typeof(v_row) <> 'object' then
      raise exception '[AML_VALIDATION] every row must be an object' using errcode = '22023';
    end if;
    v_ext := btrim(coalesce(v_row->>'external_id', ''));
    if v_ext = '' then
      raise exception '[AML_VALIDATION] external_id is required' using errcode = '22023';
    end if;
    if v_ext = any (v_seen) then
      raise exception '[AML_VALIDATION] external_id % appears twice in the batch', v_ext using errcode = '22023';
    end if;
    v_seen := v_seen || v_ext;
    begin
      v_ts := (v_row->>'ts')::timestamptz;
    exception when others then
      raise exception '[AML_VALIDATION] row %: ts is not a timestamp', v_ext using errcode = '22023';
    end;
    if v_ts is null or v_ts > now() + interval '5 minutes' then
      raise exception '[AML_VALIDATION] row %: ts is missing or in the future', v_ext using errcode = '22023';
    end if;

    select * into v_old from public.transactions where tenant_id = p_tenant_id and external_id = v_ext;
    if found then
      -- Same external id again: identical content is a harmless duplicate, different content is a
      -- conflict that is reported and never overwrites the stored transaction.
      if v_old.ts = v_ts
         and v_old.from_account = v_row->>'from_account'
         and v_old.to_account = v_row->>'to_account'
         and v_old.amount = (v_row->>'amount')::numeric
         and v_old.currency = v_row->>'currency' then
        v_duplicates := v_duplicates || v_ext;
      else
        v_conflicts := v_conflicts || v_ext;
      end if;
      continue;
    end if;

    begin
      insert into public.transactions (
        tenant_id, external_id, ts, from_account, to_account, amount, currency, amount_received,
        currency_received, payment_format, counterparty_name, counterparty_country, batch_id
      ) values (
        p_tenant_id, v_ext, v_ts, v_row->>'from_account', v_row->>'to_account',
        (v_row->>'amount')::numeric, v_row->>'currency',
        nullif(v_row->>'amount_received', '')::numeric, nullif(v_row->>'currency_received', ''),
        nullif(v_row->>'payment_format', ''), nullif(v_row->>'counterparty_name', ''),
        nullif(v_row->>'counterparty_country', ''), v_batch_id
      );
    exception
      when not_null_violation or check_violation or invalid_text_representation or numeric_value_out_of_range then
        raise exception '[AML_VALIDATION] row %: %', v_ext, sqlerrm using errcode = '22023';
    end;
    v_inserted := v_inserted || v_ext;
  end loop;

  v_result := jsonb_build_object(
    'batch_id', v_batch_id,
    'row_count', v_n,
    'inserted', to_jsonb(v_inserted),
    'duplicates', to_jsonb(v_duplicates),
    'conflicts', to_jsonb(v_conflicts),
    'replayed', false
  );
  update public.ingest_batches set result = v_result where id = v_batch_id;
  return v_result;
end;
$$;

-- -----------------------------------------------------------------------------
-- 6. Alerts (deduplicated per tenant)
-- -----------------------------------------------------------------------------
create or replace function public.aml_upsert_alerts(p_tenant_id uuid, p_alerts jsonb)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_a jsonb;
  v_id uuid;
  v_created uuid[] := '{}';
  v_existing int := 0;
  v_as_of timestamptz;
begin
  if not exists (select 1 from public.tenants where id = p_tenant_id and disabled_at is null) then
    raise exception '[AML_FORBIDDEN] Unknown or disabled tenant' using errcode = '42501';
  end if;
  if p_alerts is null or jsonb_typeof(p_alerts) <> 'array' then
    raise exception '[AML_VALIDATION] alerts must be a JSON array' using errcode = '22023';
  end if;
  for v_a in select value from jsonb_array_elements(p_alerts) loop
    v_as_of := (v_a->>'as_of')::timestamptz;
    if v_as_of is null or v_as_of > now() + interval '5 minutes' then
      raise exception '[AML_VALIDATION] alert as_of is missing or in the future' using errcode = '22023';
    end if;
    insert into public.alerts (tenant_id, source, dedupe_key, account, tx_external_ids, score, severity,
                               reasons, evidence, as_of)
    values (
      p_tenant_id, v_a->>'source', v_a->>'dedupe_key', nullif(v_a->>'account', ''),
      coalesce(array(select jsonb_array_elements_text(coalesce(v_a->'tx_external_ids', '[]'::jsonb))), '{}'),
      nullif(v_a->>'score', '')::numeric, v_a->>'severity',
      coalesce(v_a->'reasons', '[]'::jsonb), coalesce(v_a->'evidence', '{}'::jsonb), v_as_of
    )
    on conflict (tenant_id, dedupe_key) do nothing
    returning id into v_id;
    if v_id is null then
      v_existing := v_existing + 1;
    else
      v_created := v_created || v_id;
    end if;
    v_id := null;
  end loop;
  return jsonb_build_object('created', to_jsonb(v_created), 'existing', v_existing);
end;
$$;

-- -----------------------------------------------------------------------------
-- 7. Cases: open -> (propose) under_review -> (reviewer approves) closed | (returns) open
-- -----------------------------------------------------------------------------
create or replace function public.aml_case_open(
  p_tenant_id uuid, p_actor_id uuid, p_alert_ids uuid[], p_title text
)
returns uuid
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case uuid;
  v_n int;
begin
  if p_alert_ids is null or cardinality(p_alert_ids) = 0 then
    raise exception '[AML_VALIDATION] a case needs at least one alert' using errcode = '22023';
  end if;
  perform 1 from public.alerts
  where id = any (p_alert_ids) and tenant_id = p_tenant_id
  for update;
  select count(*) into v_n from public.alerts
  where id = any (p_alert_ids) and tenant_id = p_tenant_id and status = 'open';
  if v_n <> cardinality(array(select distinct unnest(p_alert_ids))) then
    raise exception '[AML_CONFLICT] every alert must be an open alert of this tenant' using errcode = 'P0409';
  end if;
  insert into public.cases (tenant_id, title, opened_by, assigned_to)
  values (p_tenant_id, p_title, p_actor_id, p_actor_id)
  returning id into v_case;
  insert into public.case_alerts (case_id, alert_id)
  select v_case, a from (select distinct unnest(p_alert_ids) as a) s;
  update public.alerts set status = 'in_case' where id = any (p_alert_ids) and tenant_id = p_tenant_id;
  perform public.aml_append_case_event(p_tenant_id, v_case, p_actor_id, v_role, 'case_opened',
    jsonb_build_object('alert_ids', to_jsonb(p_alert_ids), 'title', p_title));
  return v_case;
end;
$$;

create or replace function public.aml_lock_case(p_tenant_id uuid, p_case_id uuid, p_expected_revision integer)
returns public.cases
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_case public.cases%rowtype;
begin
  select * into v_case from public.cases where id = p_case_id and tenant_id = p_tenant_id for update;
  if not found then
    raise exception '[AML_NOT_FOUND] case not found' using errcode = 'P0404';
  end if;
  if p_expected_revision is null or v_case.revision <> p_expected_revision then
    raise exception '[AML_CONFLICT] case revision is % (expected %)', v_case.revision, p_expected_revision
      using errcode = 'P0409';
  end if;
  return v_case;
end;
$$;

create or replace function public.aml_case_assign(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_assignee uuid, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
begin
  if v_case.status = 'closed' then
    raise exception '[AML_CONFLICT] a closed case cannot be reassigned' using errcode = 'P0409';
  end if;
  if public.aml_member_role(p_tenant_id, p_assignee) is null then
    raise exception '[AML_VALIDATION] assignee is not a member of this tenant' using errcode = '22023';
  end if;
  update public.cases set assigned_to = p_assignee, revision = revision + 1 where id = p_case_id;
  perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'case_assigned',
    jsonb_build_object('assignee', p_assignee));
  return v_case.revision + 1;
end;
$$;

create or replace function public.aml_case_note(p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_note text)
returns void
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
begin
  if p_note is null or length(btrim(p_note)) = 0 or length(p_note) > 4000 then
    raise exception '[AML_VALIDATION] a note holds 1 to 4000 characters' using errcode = '22023';
  end if;
  if not exists (select 1 from public.cases where id = p_case_id and tenant_id = p_tenant_id) then
    raise exception '[AML_NOT_FOUND] case not found' using errcode = 'P0404';
  end if;
  perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'note',
    jsonb_build_object('note', p_note));
end;
$$;

create or replace function public.aml_case_propose(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_decision text, p_reason text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['analyst', 'reviewer', 'admin']);
  v_case public.cases%rowtype := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
begin
  if v_case.status <> 'open' then
    raise exception '[AML_CONFLICT] only an open case can be proposed for review' using errcode = 'P0409';
  end if;
  if p_decision not in ('str_filed', 'no_action') then
    raise exception '[AML_VALIDATION] decision must be str_filed or no_action' using errcode = '22023';
  end if;
  if p_reason is null or length(btrim(p_reason)) < 10 then
    raise exception '[AML_VALIDATION] a proposal needs a reason (at least 10 characters)' using errcode = '22023';
  end if;
  update public.cases
  set status = 'under_review', proposed_decision = p_decision, proposed_by = p_actor_id,
      proposal_reason = p_reason, revision = revision + 1
  where id = p_case_id;
  perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'decision_proposed',
    jsonb_build_object('decision', p_decision, 'reason', p_reason));
  return v_case.revision + 1;
end;
$$;

create or replace function public.aml_case_review(
  p_tenant_id uuid, p_actor_id uuid, p_case_id uuid, p_action text, p_reason text, p_expected_revision integer
)
returns integer
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_role text := public.aml_require_role(p_tenant_id, p_actor_id, array['reviewer', 'admin']);
  v_case public.cases%rowtype := public.aml_lock_case(p_tenant_id, p_case_id, p_expected_revision);
begin
  if v_case.status <> 'under_review' then
    raise exception '[AML_CONFLICT] only a case under review can be reviewed' using errcode = 'P0409';
  end if;
  -- Four eyes: whoever proposed the decision can never approve or return it.
  if v_case.proposed_by = p_actor_id then
    raise exception '[AML_FORBIDDEN] the reviewer must differ from the analyst who proposed the decision'
      using errcode = '42501';
  end if;
  if p_reason is null or length(btrim(p_reason)) < 10 then
    raise exception '[AML_VALIDATION] a review needs a reason (at least 10 characters)' using errcode = '22023';
  end if;
  if p_action = 'approve' then
    update public.cases
    set status = 'closed', decision = v_case.proposed_decision, decided_by = p_actor_id,
        decision_reason = p_reason, closed_at = now(), revision = revision + 1
    where id = p_case_id;
    update public.alerts set status = 'closed'
    where id in (select alert_id from public.case_alerts where case_id = p_case_id);
    perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'case_closed',
      jsonb_build_object('decision', v_case.proposed_decision, 'reason', p_reason));
  elsif p_action = 'return' then
    update public.cases
    set status = 'open', proposed_decision = null, proposed_by = null, proposal_reason = null,
        revision = revision + 1
    where id = p_case_id;
    perform public.aml_append_case_event(p_tenant_id, p_case_id, p_actor_id, v_role, 'proposal_returned',
      jsonb_build_object('reason', p_reason));
  else
    raise exception '[AML_VALIDATION] action must be approve or return' using errcode = '22023';
  end if;
  return v_case.revision + 1;
end;
$$;

-- -----------------------------------------------------------------------------
-- 8. Reads (keyset paging)
-- -----------------------------------------------------------------------------
create or replace function public.aml_read_alerts(
  p_tenant_id uuid, p_status text, p_limit integer, p_before_created_at timestamptz, p_before_id uuid
)
returns setof public.alerts
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select a.* from public.alerts a
  where a.tenant_id = p_tenant_id
    and (p_status is null or a.status = p_status)
    and (p_before_created_at is null or (a.created_at, a.id) < (p_before_created_at, p_before_id))
  order by a.created_at desc, a.id desc
  limit least(greatest(coalesce(p_limit, 50), 1), 200);
$$;

create or replace function public.aml_read_case(p_tenant_id uuid, p_case_id uuid)
returns jsonb
language sql
stable
security definer
set search_path = pg_catalog, public
as $$
  select jsonb_build_object(
    'case', to_jsonb(c),
    'alerts', coalesce((select jsonb_agg(to_jsonb(a) order by a.created_at)
                        from public.case_alerts ca join public.alerts a on a.id = ca.alert_id
                        where ca.case_id = c.id), '[]'::jsonb),
    'events', coalesce((select jsonb_agg(to_jsonb(e) order by e.id)
                        from public.case_events e where e.case_id = c.id), '[]'::jsonb)
  )
  from public.cases c
  where c.id = p_case_id and c.tenant_id = p_tenant_id;
$$;

-- -----------------------------------------------------------------------------
-- 9. Ownership, RLS and grants
-- -----------------------------------------------------------------------------
alter table public.tenants                  owner to aml_owner;
alter table public.tenant_members           owner to aml_owner;
alter table public.api_keys                 owner to aml_owner;
alter table public.ingest_batches           owner to aml_owner;
alter table public.transactions             owner to aml_owner;
alter table public.alerts                   owner to aml_owner;
alter table public.cases                    owner to aml_owner;
alter table public.case_alerts              owner to aml_owner;
alter table public.case_events              owner to aml_owner;
alter table public.sanctions_list_versions  owner to aml_owner;

alter table public.tenants                  enable row level security;
alter table public.tenant_members           enable row level security;
alter table public.api_keys                 enable row level security;
alter table public.ingest_batches           enable row level security;
alter table public.transactions             enable row level security;
alter table public.alerts                   enable row level security;
alter table public.cases                    enable row level security;
alter table public.case_alerts              enable row level security;
alter table public.case_events              enable row level security;
alter table public.sanctions_list_versions  enable row level security;

revoke all on table
  public.tenants, public.tenant_members, public.api_keys, public.ingest_batches, public.transactions,
  public.alerts, public.cases, public.case_alerts, public.case_events, public.sanctions_list_versions
from public, anon, authenticated, service_role;

alter function public.aml_reject_mutation() owner to aml_owner;
alter function public.aml_member_role(uuid, uuid) owner to aml_owner;
alter function public.aml_require_role(uuid, uuid, text[]) owner to aml_owner;
alter function public.aml_append_case_event(uuid, uuid, uuid, text, text, jsonb) owner to aml_owner;
alter function public.aml_resolve_api_key(text) owner to aml_owner;
alter function public.aml_ingest_batch(uuid, uuid, text, text, jsonb) owner to aml_owner;
alter function public.aml_upsert_alerts(uuid, jsonb) owner to aml_owner;
alter function public.aml_case_open(uuid, uuid, uuid[], text) owner to aml_owner;
alter function public.aml_lock_case(uuid, uuid, integer) owner to aml_owner;
alter function public.aml_case_assign(uuid, uuid, uuid, uuid, integer) owner to aml_owner;
alter function public.aml_case_note(uuid, uuid, uuid, text) owner to aml_owner;
alter function public.aml_case_propose(uuid, uuid, uuid, text, text, integer) owner to aml_owner;
alter function public.aml_case_review(uuid, uuid, uuid, text, text, integer) owner to aml_owner;
alter function public.aml_read_alerts(uuid, text, integer, timestamptz, uuid) owner to aml_owner;
alter function public.aml_read_case(uuid, uuid) owner to aml_owner;

-- No caller executes the internal helpers; only the API's service role executes the entry points.
revoke all on function
  public.aml_reject_mutation(),
  public.aml_member_role(uuid, uuid),
  public.aml_require_role(uuid, uuid, text[]),
  public.aml_append_case_event(uuid, uuid, uuid, text, text, jsonb),
  public.aml_lock_case(uuid, uuid, integer),
  public.aml_resolve_api_key(text),
  public.aml_ingest_batch(uuid, uuid, text, text, jsonb),
  public.aml_upsert_alerts(uuid, jsonb),
  public.aml_case_open(uuid, uuid, uuid[], text),
  public.aml_case_assign(uuid, uuid, uuid, uuid, integer),
  public.aml_case_note(uuid, uuid, uuid, text),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer),
  public.aml_read_alerts(uuid, text, integer, timestamptz, uuid),
  public.aml_read_case(uuid, uuid)
from public, anon, authenticated, service_role;

grant execute on function
  public.aml_resolve_api_key(text),
  public.aml_ingest_batch(uuid, uuid, text, text, jsonb),
  public.aml_upsert_alerts(uuid, jsonb),
  public.aml_case_open(uuid, uuid, uuid[], text),
  public.aml_case_assign(uuid, uuid, uuid, uuid, integer),
  public.aml_case_note(uuid, uuid, uuid, text),
  public.aml_case_propose(uuid, uuid, uuid, text, text, integer),
  public.aml_case_review(uuid, uuid, uuid, text, text, integer),
  public.aml_read_alerts(uuid, text, integer, timestamptz, uuid),
  public.aml_read_case(uuid, uuid)
to service_role;
